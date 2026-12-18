#!/usr/bin/env python3
"""B.R.O. Morning Briefing builder (09:00 IST daily).

Collects: today's open agenda, today's pending reminders, yesterday's spend,
and a short weather line. Returns a compact text briefing.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DB_PATH = Path("/home/tony/bro-pi/bro_state.db")
IST = ZoneInfo("Asia/Kolkata")


def _parse_ist(raw: str) -> datetime | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST)
    except Exception:
        return None


def _weather_line() -> str:
    try:
        url = "https://wttr.in/?format=%l:+%c+%t+(feels+%f)"
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            txt = r.read().decode("utf-8", "ignore").strip()
        return txt[:120] if txt else ""
    except Exception:
        return ""


def build_briefing(db_path: Path | str = DB_PATH) -> dict:
    now = datetime.now(IST)
    today = now.date()
    yesterday = today - timedelta(days=1)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM plans ORDER BY event_time ASC").fetchall()
        tx_rows = conn.execute("SELECT * FROM transactions ORDER BY timestamp DESC LIMIT 500").fetchall()
    finally:
        conn.close()

    agenda, reminders = [], []
    for r in rows:
        item = dict(r)
        dt = _parse_ist(item.get("event_time") or "")
        if dt is None or dt.date() != today:
            continue
        status = (item.get("status") or "").strip().lower()
        source = (item.get("source") or "").strip().lower()
        if source == "bro_reminder":
            if status == "reminder_scheduled":
                reminders.append((dt, item.get("title") or "Reminder"))
            continue
        if status in ("closed", "cancelled", "done"):
            continue
        agenda.append((dt, item.get("title") or "Plan"))

    y_spend = 0.0
    y_cats: dict[str, float] = {}
    for r in tx_rows:
        t = dict(r)
        dt = _parse_ist(t.get("timestamp") or "")
        if dt is None or dt.date() != yesterday:
            continue
        if (t.get("direction") or "").lower() != "debit":
            continue
        amt = float(t.get("amount") or 0)
        y_spend += amt
        c = t.get("category") or "Other"
        y_cats[c] = y_cats.get(c, 0.0) + amt

    lines = [f"Good morning Srini! {today.strftime('%A, %d %b %Y')}"]
    if agenda:
        lines.append("Today's agenda:")
        for dt, title in agenda:
            lines.append(f"  {dt.strftime('%H:%M')} - {title}")
    else:
        lines.append("Today's agenda: empty")
    if reminders:
        lines.append("Reminders:")
        for dt, title in reminders:
            lines.append(f"  {dt.strftime('%H:%M')} - {title}")
    if y_spend > 0:
        top = max(y_cats.items(), key=lambda kv: kv[1])
        lines.append(f"Yesterday spend: Rs {y_spend:.0f} (top: {top[0]} Rs {top[1]:.0f})")
    else:
        lines.append("Yesterday spend: none recorded")
    w = _weather_line()
    if w:
        lines.append(f"Weather: {w}")

    return {
        "ok": True,
        "date": today.strftime("%Y-%m-%d"),
        "as_of_ist": now.isoformat(),
        "agenda_count": len(agenda),
        "reminder_count": len(reminders),
        "yesterday_spend": round(y_spend, 2),
        "text": "\n".join(lines),
    }


if __name__ == "__main__":
    print(json.dumps(build_briefing(), ensure_ascii=False, indent=2))
