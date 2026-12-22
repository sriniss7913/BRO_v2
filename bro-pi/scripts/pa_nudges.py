#!/usr/bin/env python3
"""PA Mode nudge gate (Phase 1 guardrail).

Anti-spam rules for proactive pushes:
- Quiet hours 23:00-08:00 IST: no proactive push (deferred to 08:00).
- Daily budget: max 4 proactive pushes per IST day.
- Priority: P0 leave-now/urgent, P1 conflict/notes, P2 prep brief/follow-up, P3 wrap.
- Dedupe: same (plan_id, stage) never pushed twice.
- Min gap: 30 min between two proactive pushes.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

QUIET_START_HOUR = 23
QUIET_END_HOUR = 8
DAILY_BUDGET = 4
MIN_GAP_SEC = 30 * 60

PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

SCHEMA = """
CREATE TABLE IF NOT EXISTS pa_nudges (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  plan_id TEXT NOT NULL DEFAULT '',
  stage TEXT NOT NULL,
  priority TEXT NOT NULL DEFAULT 'P2',
  title TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL DEFAULT '',
  due_epoch INTEGER NOT NULL DEFAULT 0,
  sent_epoch INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pa_nudges_dedupe ON pa_nudges(plan_id, stage);
CREATE INDEX IF NOT EXISTS idx_pa_nudges_status ON pa_nudges(status, due_epoch);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def in_quiet_hours(now_ist: datetime) -> bool:
    h = now_ist.hour
    return h >= QUIET_START_HOUR or h < QUIET_END_HOUR


def next_quiet_end(now_ist: datetime) -> datetime:
    """Return the next 08:00 IST after now."""
    end = now_ist.replace(hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0)
    if now_ist >= end:
        end = end + timedelta(days=1)
    return end


def _day_start_epoch(now_ist: datetime) -> int:
    d = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


def count_sent_today(conn: sqlite3.Connection, now_ist: datetime) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM pa_nudges WHERE status='sent' AND sent_epoch >= ?",
        (_day_start_epoch(now_ist),),
    ).fetchone()
    return int(row["c"] if row else 0)


def last_sent_epoch(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(sent_epoch) AS m FROM pa_nudges WHERE status='sent'").fetchone()
    return int((row["m"] if row and row["m"] else 0))


def gate(conn: sqlite3.Connection, plan_id: str, stage: str, priority: str, now_ist: datetime) -> tuple[bool, str, int]:
    """Return (allowed, reason, defer_until_epoch)."""
    ensure_schema(conn)
    now_epoch = int(now_ist.timestamp())

    row = conn.execute(
        "SELECT status FROM pa_nudges WHERE plan_id=? AND stage=?", (plan_id, stage)
    ).fetchone()
    if row and row["status"] == "sent":
        return False, "already_sent", 0

    if in_quiet_hours(now_ist):
        return False, "quiet_hours", int(next_quiet_end(now_ist).timestamp())

    if count_sent_today(conn, now_ist) >= DAILY_BUDGET:
        return False, "budget_exhausted", 0

    last = last_sent_epoch(conn)
    if last and now_epoch - last < MIN_GAP_SEC:
        return False, "min_gap", last + MIN_GAP_SEC

    return True, "ok", 0


def record(
    conn: sqlite3.Connection,
    plan_id: str,
    stage: str,
    priority: str,
    title: str,
    message: str,
    now_ist: datetime,
    status: str,
    due_epoch: int = 0,
) -> None:
    ensure_schema(conn)
    now_epoch = int(now_ist.timestamp())
    sent_epoch = now_epoch if status == "sent" else 0
    conn.execute(
        """
        INSERT INTO pa_nudges (plan_id, stage, priority, title, message, due_epoch, sent_epoch, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(plan_id, stage) DO UPDATE SET
          priority=excluded.priority,
          title=excluded.title,
          message=excluded.message,
          due_epoch=excluded.due_epoch,
          sent_epoch=excluded.sent_epoch,
          status=excluded.status
        """,
        (
            plan_id,
            stage,
            priority,
            title,
            message,
            due_epoch,
            sent_epoch,
            status,
            now_ist.isoformat(),
        ),
    )
    conn.commit()
