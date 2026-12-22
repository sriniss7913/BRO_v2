#!/usr/bin/env python3
"""PA Mode — Conflict detector (Phase 3, part 2).

Detects:
  1. overlap      — two open plans within OVERLAP_MIN of each other
  2. travel_late  — plan A's leave-by time (travel ETA + buffer) lands
                    before plan B ends, so you'd be late / can't make both
  3. leave_passed — leave-by time already gone while event is still ahead

Writes the conflicting plan_id into plans.conflict_with and logs each
detection in pa_conflicts (deduped per day).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pa_travel_weather

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = Path("/home/tony/bro-pi/bro_state.db")

OVERLAP_MIN = 30          # back-to-back gap under this = too tight
DEFAULT_DURATION_MIN = 60  # assumed meeting length when unknown
USER_SOURCES = ("user", "bro", "manual")

SCHEMA = """
CREATE TABLE IF NOT EXISTS pa_conflicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    other_plan_id TEXT,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    detail TEXT,
    detected_epoch INTEGER NOT NULL,
    UNIQUE(day, plan_id, other_plan_id, kind)
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _parse(raw: str) -> datetime | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _fmt(dt: datetime) -> str:
    return dt.strftime("%d %b %I:%M %p").replace(" 0", " ")


def _details(row: sqlite3.Row) -> dict:
    try:
        d = json.loads(row["details_json"] or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _duration_min(row: sqlite3.Row) -> int:
    det = _details(row)
    for k in ("duration_min", "duration", "duration_minutes"):
        v = det.get(k)
        if isinstance(v, (int, float)) and 0 < v <= 720:
            return int(v)
    return DEFAULT_DURATION_MIN


def _leave_by(conn: sqlite3.Connection, row: sqlite3.Row, ev: datetime, now_ist: datetime) -> datetime | None:
    """Leave-by time from travel cache (best-effort)."""
    try:
        p = pa_travel_weather.compute_travel(
            conn, row["plan_id"], row["title"], _details(row), ev, now_ist
        )
    except Exception:
        p = None
    if p and p.get("leave_by_ist"):
        try:
            return datetime.strptime(p["leave_by_ist"], "%Y-%m-%d %H:%M").replace(tzinfo=IST)
        except Exception:
            pass
    return ev - timedelta(minutes=pa_travel_weather.LOCAL_BUFFER_MIN)


def detect(conn: sqlite3.Connection, now_ist: datetime | None = None) -> list[dict]:
    """Scan open user plans and return all conflicts found."""
    now_ist = (now_ist or datetime.now(IST)).astimezone(IST)
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT * FROM plans WHERE status='open' AND source IN ('user','bro','manual') ORDER BY event_time"
    ).fetchall()

    items = []
    for r in rows:
        ev = _parse(r["event_time"])
        if not ev:
            continue
        # ignore stale plans that ended long ago
        if ev < now_ist - timedelta(hours=6):
            continue
        items.append({
            "row": r,
            "ev": ev,
            "end": ev + timedelta(minutes=_duration_min(r)),
            "leave_by": _leave_by(conn, r, ev, now_ist),
        })

    found: list[dict] = []
    seen: set[tuple] = set()

    def add(plan_id, other_id, kind, severity, detail):
        key = (plan_id, other_id, kind)
        if key in seen:
            return
        seen.add(key)
        found.append({
            "plan_id": plan_id, "other_plan_id": other_id,
            "kind": kind, "severity": severity, "detail": detail,
        })

    for i, a in enumerate(items):
        # leave-by already passed while event still ahead
        if a["leave_by"] and a["leave_by"] <= now_ist < a["ev"]:
            mins = int((a["ev"] - now_ist).total_seconds() // 60)
            add(a["row"]["plan_id"], None, "leave_passed", "high",
                f"{a['row']['title'][:50]} — கிளம்ப வேண்டிய நேரம் {_fmt(a['leave_by'])} கடந்துட்டது, இன்னும் {mins} min தான் இருக்கு.")

        for b in items[i + 1:]:
            gap = abs((b["ev"] - a["ev"]).total_seconds()) / 60.0
            if a["end"] > b["ev"] or gap <= OVERLAP_MIN:
                add(a["row"]["plan_id"], b["row"]["plan_id"], "overlap", "high",
                    f"{_fmt(a['ev'])} {a['row']['title'][:40]} ↔ {_fmt(b['ev'])} {b['row']['title'][:40]} (gap {int(gap)} min)")
                add(b["row"]["plan_id"], a["row"]["plan_id"], "overlap", "high",
                    f"{_fmt(b['ev'])} {b['row']['title'][:40]} ↔ {_fmt(a['ev'])} {a['row']['title'][:40]} (gap {int(gap)} min)")
            # travel conflict: same day, B needs to leave before A ends
            if (a["ev"].date() == b["ev"].date() and b["leave_by"]
                    and b["leave_by"] < a["end"] and a["ev"] <= b["ev"]):
                late_min = int((a["end"] - b["leave_by"]).total_seconds() // 60)
                add(a["row"]["plan_id"], b["row"]["plan_id"], "travel_late", "medium",
                    f"{a['row']['title'][:40]} முடிய {_fmt(a['end'])} ஆகும், ஆனா {b['row']['title'][:40]}-க்கு {_fmt(b['leave_by'])} கிளம்பணும் ({late_min} min குறைவு).")
    return found


def persist(conn: sqlite3.Connection, found: list[dict], now_ist: datetime) -> int:
    """Log conflicts (deduped per day) and set plans.conflict_with."""
    ensure_schema(conn)
    day = now_ist.strftime("%Y-%m-%d")
    new = 0
    for c in found:
        cur = conn.execute(
            "INSERT OR IGNORE INTO pa_conflicts(day, plan_id, other_plan_id, kind, severity, detail, detected_epoch) VALUES (?,?,?,?,?,?,?)",
            (day, c["plan_id"], c["other_plan_id"], c["kind"], c["severity"], c["detail"], int(now_ist.timestamp())),
        )
        new += cur.rowcount
        if c["other_plan_id"]:
            conn.execute(
                "UPDATE plans SET conflict_with=? WHERE plan_id=? AND (conflict_with IS NULL OR conflict_with='')",
                (c["other_plan_id"], c["plan_id"]),
            )
    conn.commit()
    return new


def conflict_lines(conn: sqlite3.Connection, plan_id: str, ev: datetime, now_ist: datetime) -> list[str]:
    """Human lines for a single plan's conflicts (used in playbook messages)."""
    found = [c for c in detect(conn, now_ist) if c["plan_id"] == plan_id]
    if not found:
        return ["Conflict இல்ல ✅"]
    icon = {"high": "⚠️", "medium": "🟡"}
    return [f"{icon.get(c['severity'], '•')} {c['detail']}" for c in found[:3]]


def enrich(stage: str, message: str, plan_id: str, title: str, det: dict, ev: datetime,
           conn: sqlite3.Connection, now_ist: datetime) -> str:
    """Append conflict lines to conflict_check / prep_brief messages."""
    if stage not in ("conflict_check", "prep_brief"):
        return message
    try:
        lines = conflict_lines(conn, plan_id, ev, now_ist)
    except Exception:
        return message
    if not lines or lines == ["Conflict இல்ல ✅"]:
        return message
    return message + "\n" + "\n".join(lines)


if __name__ == "__main__":
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    now = datetime.now(IST)
    res = detect(conn, now)
    n = persist(conn, res, now)
    print(json.dumps({"found": len(res), "new_logged": n, "conflicts": res}, ensure_ascii=False, indent=2))
    conn.close()
