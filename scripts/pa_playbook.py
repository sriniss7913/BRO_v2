#!/usr/bin/env python3
"""PA Mode — Event Playbook lifecycle (Phase 1).

Every open user plan gets a lifecycle:
  T-24h  prep brief        (P2)
  T-2h   conflict check    (P1)
  T-1h   leave now         (P0)
  T+0    notes capture     (P1)
  T+1h   follow-up         (P2)
Plus a daily evening wrap at 20:30 IST (P3).

All pushes go through scripts/pa_nudges.py gate (quiet hours 23:00-08:00,
daily budget 4, dedupe, 30 min min-gap).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pa_conflicts
import pa_nudges
import pa_people
import pa_travel_weather

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = Path("/home/tony/bro-pi/bro_state.db")

# (stage, offset from event_time in minutes, priority, window_end offset minutes)
STAGES = [
    ("prep_brief", -24 * 60, "P2", -2 * 60),
    ("conflict_check", -2 * 60, "P1", -60),
    ("leave_now", -60, "P0", 0),
    ("notes_capture", 0, "P1", 60),
    ("follow_up", 60, "P2", 180),
]

PLAYBOOK_SOURCES = ("user", "bro", "manual")


def parse_event_time(raw: str) -> datetime | None:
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


def _fmt_ist(dt: datetime) -> str:
    return dt.strftime("%d %b %I:%M %p").replace(" 0", " ")


def _details(row: sqlite3.Row) -> dict:
    try:
        d = json.loads(row["details_json"] or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _conflict_line(conn: sqlite3.Connection, plan_id: str, ev: datetime) -> str:
    try:
        lines = pa_conflicts.conflict_lines(conn, plan_id, ev, datetime.now(IST))
    except Exception:
        lines = []
    if not lines:
        return "Conflict இல்ல ✅"
    return "\n".join(lines)


def _build_message(stage: str, row: sqlite3.Row, ev: datetime, conn: sqlite3.Connection) -> tuple[str, str]:
    """Playbook message + Phase 2 travel/weather enrichment (best-effort)."""
    t, m = _build_message_base(stage, row, ev, conn)
    try:
        m = pa_travel_weather.enrich(
            stage, m, row["plan_id"], row["title"], _details(row), ev, conn, datetime.now(IST)
        )
    except Exception:
        pass
    try:
        m = pa_people.enrich(
            stage, m, row["plan_id"], row["title"], _details(row), ev, conn, datetime.now(IST)
        )
    except Exception:
        pass
    try:
        m = pa_conflicts.enrich(
            stage, m, row["plan_id"], row["title"], _details(row), ev, conn, datetime.now(IST)
        )
    except Exception:
        pass
    return t, m


def _build_message_base(stage: str, row: sqlite3.Row, ev: datetime, conn: sqlite3.Connection) -> tuple[str, str]:
    title = row["title"]
    det = _details(row)
    when = _fmt_ist(ev)
    if stage == "prep_brief":
        parts = [f"நாளைக்கு {when} — {title}"]
        if det.get("location") or det.get("venue") or det.get("place"):
            parts.append(f"இடம்: {det.get('location') or det.get('venue') or det.get('place')}")
        if det.get("agenda"):
            parts.append(f"Agenda: {str(det['agenda'])[:120]}")
        parts.append("Docs / பணம் / travel time check பண்ணுங்க.")
        return ("Prep Brief", "\n".join(parts))
    if stage == "conflict_check":
        return ("Conflict Check", f"{when} — {title}\n{_conflict_line(conn, row['plan_id'], ev)}")
    if stage == "leave_now":
        return ("Leave Now", f"{when} — {title}\nஇப்போ கிளம்புங்க (travel + 15 min buffer).")
    if stage == "notes_capture":
        return (
            "Meeting Notes",
            f"{title} எப்படி போச்சு? 2 line சொல்லுங்க: 1) முடிவு என்ன 2) next action / follow-up date.",
        )
    if stage == "follow_up":
        return ("Follow-up", f"{title} — follow-up action / next date confirm பண்ணலாமா?")
    return (stage, title)


def tick(db_path: Path | str = DB_PATH, now: datetime | None = None) -> list[dict]:
    """Run one playbook pass. Returns list of nudges to push now."""
    now_ist = (now or datetime.now(IST)).astimezone(IST)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    out: list[dict] = []
    try:
        pa_nudges.ensure_schema(conn)
        try:
            pa_conflicts.persist(conn, pa_conflicts.detect(conn, now_ist), now_ist)
        except Exception:
            pass

        # 1) Re-attempt deferred nudges whose defer time has passed
        deferred = conn.execute(
            "SELECT * FROM pa_nudges WHERE status='deferred' AND due_epoch <= ? ORDER BY due_epoch ASC",
            (int(now_ist.timestamp()),),
        ).fetchall()
        for d in deferred:
            allowed, reason, defer_until = pa_nudges.gate(conn, d["plan_id"], d["stage"], d["priority"], now_ist)
            if allowed:
                pa_nudges.record(conn, d["plan_id"], d["stage"], d["priority"], d["title"], d["message"], now_ist, "sent")
                out.append({"plan_id": d["plan_id"], "stage": d["stage"], "priority": d["priority"], "title": d["title"], "message": d["message"]})
            elif reason == "quiet_hours":
                pa_nudges.record(conn, d["plan_id"], d["stage"], d["priority"], d["title"], d["message"], now_ist, "deferred", defer_until)
            elif reason == "budget_exhausted":
                pa_nudges.record(conn, d["plan_id"], d["stage"], d["priority"], d["title"], d["message"], now_ist, "dropped")
            elif reason == "min_gap":
                pa_nudges.record(conn, d["plan_id"], d["stage"], d["priority"], d["title"], d["message"], now_ist, "deferred", defer_until)

        # 2) Compute due stages for open user plans
        rows = conn.execute(
            "SELECT * FROM plans WHERE status='open' AND source IN ('user','bro','manual')"
        ).fetchall()
        candidates = []
        for row in rows:
            ev = parse_event_time(row["event_time"])
            if not ev:
                continue
            delta_min = (now_ist - ev).total_seconds() / 60.0
            for stage, start_off, prio, end_off in STAGES:
                if start_off <= delta_min < end_off:
                    candidates.append((pa_nudges.PRIORITY_RANK.get(prio, 9), row, ev, stage, prio))
        candidates.sort(key=lambda c: (c[0], c[2]))

        for _, row, ev, stage, prio in candidates:
            allowed, reason, defer_until = pa_nudges.gate(conn, row["plan_id"], stage, prio, now_ist)
            if not allowed:
                if reason == "quiet_hours":
                    t, m = _build_message(stage, row, ev, conn)
                    pa_nudges.record(conn, row["plan_id"], stage, prio, t, m, now_ist, "deferred", defer_until)
                elif reason == "min_gap":
                    t, m = _build_message(stage, row, ev, conn)
                    pa_nudges.record(conn, row["plan_id"], stage, prio, t, m, now_ist, "deferred", defer_until)
                elif reason == "budget_exhausted":
                    t, m = _build_message(stage, row, ev, conn)
                    pa_nudges.record(conn, row["plan_id"], stage, prio, t, m, now_ist, "dropped")
                continue
            t, m = _build_message(stage, row, ev, conn)
            pa_nudges.record(conn, row["plan_id"], stage, prio, t, m, now_ist, "sent")
            out.append({"plan_id": row["plan_id"], "stage": stage, "priority": prio, "title": t, "message": m})
    finally:
        conn.close()
    return out


def build_evening_wrap(db_path: Path | str = DB_PATH, now: datetime | None = None) -> dict:
    """20:30 IST wrap: today summary + tomorrow preview + tonight prep."""
    now_ist = (now or datetime.now(IST)).astimezone(IST)
    today = now_ist.date()
    tomorrow = today + timedelta(days=1)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM plans WHERE source IN ('user','bro','manual') AND status IN ('open','closed')"
        ).fetchall()
    finally:
        conn.close()

    today_items, tomorrow_items = [], []
    for r in rows:
        ev = parse_event_time(r["event_time"])
        if not ev:
            continue
        if ev.date() == today:
            today_items.append((ev, r["title"], r["status"]))
        elif ev.date() == tomorrow:
            tomorrow_items.append((ev, r["title"], r["status"]))
    today_items.sort()
    tomorrow_items.sort()

    lines = [f"Evening Wrap — {today.strftime('%d %b')}"]
    if today_items:
        lines.append("இன்னைக்கு:")
        for ev, t, st in today_items:
            lines.append(f"  • {ev.strftime('%I:%M %p').lstrip('0')} — {t[:70]} [{st}]")
    else:
        lines.append("இன்னைக்கு plan எதுவும் இல்ல.")
    if tomorrow_items:
        lines.append("நாளைக்கு:")
        for ev, t, st in tomorrow_items:
            lines.append(f"  • {ev.strftime('%I:%M %p').lstrip('0')} — {t[:70]}")
        lines.append("இன்னைக்கு ராத்திரி: docs / பணம் / travel time prep பண்ணுங்க.")
    else:
        lines.append("நாளைக்கு plan எதுவும் இல்ல.")
    return {"text": "\n".join(lines), "today": len(today_items), "tomorrow": len(tomorrow_items)}


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "wrap":
        print(build_evening_wrap()["text"])
    else:
        res = tick()
        print(json.dumps(res, ensure_ascii=False, indent=2))
