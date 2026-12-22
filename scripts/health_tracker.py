#!/usr/bin/env python3
"""Daily health tracker via ADB -> bro_state.db health_daily.

Reads Android usagestats screen events (SCREEN_INTERACTIVE / SCREEN_NON_INTERACTIVE)
and derives per-day:
  - screen_time_min : total screen-on minutes
  - inactive_minutes: longest continuous screen-off gap (sleep proxy)
  - sleep_minutes   : inferred from the overnight off-gap (assigned to wake-up day)

Steps from Samsung Health are NOT readable via ADB (permission blocked); they are
left untouched so a future Health Connect helper app can fill them in.
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, "/home/tony/bro-pi")
IST = timezone(timedelta(hours=5, minutes=30))
DB = "/home/tony/bro-pi/bro_state.db"

EVENT_RE = re.compile(r'time="(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"\s+type=(SCREEN_INTERACTIVE|SCREEN_NON_INTERACTIVE)')


def _adb_target() -> str:
    try:
        from adb_ui_agent import ensure_adb_connected, get_adb_target
        ok, _ = ensure_adb_connected()
        return get_adb_target()
    except Exception:
        return os.getenv("PHONE_ADB_TARGET", "").strip() or "100.78.190.60:34695"


def fetch_events(target: str) -> list[tuple[datetime, str]]:
    out = subprocess.run(
        ["adb", "-s", target, "shell", "dumpsys usagestats"],
        capture_output=True, text=True, timeout=60,
    ).stdout
    events = []
    for m in EVENT_RE.finditer(out):
        ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
        events.append((ts, m.group(2)))
    events.sort(key=lambda x: x[0])
    return events


def compute_days(events: list[tuple[datetime, str]], now: datetime) -> dict[str, dict]:
    """Return {day: {screen_time_min, inactive_minutes, sleep_minutes}}."""
    if not events:
        return {}
    days: dict[str, dict] = {}

    def _d(ts: datetime) -> str:
        return ts.astimezone(IST).strftime("%Y-%m-%d")

    def _bucket(day: str) -> dict:
        return days.setdefault(day, {"screen_time_min": 0.0, "inactive_minutes": 0, "sleep_minutes": 0})

    # Build on/off intervals
    on_start = None
    off_start = None
    intervals_on = []   # (start, end)
    intervals_off = []  # (start, end)

    for ts, typ in events:
        if typ == "SCREEN_INTERACTIVE":
            if off_start is not None:
                intervals_off.append((off_start, ts))
                off_start = None
            if on_start is None:
                on_start = ts
        else:  # SCREEN_NON_INTERACTIVE
            if on_start is not None:
                intervals_on.append((on_start, ts))
                on_start = None
            if off_start is None:
                off_start = ts

    if on_start is not None:
        intervals_on.append((on_start, now))
    if off_start is not None:
        intervals_off.append((off_start, now))

    # Screen time: split across midnight
    for s, e in intervals_on:
        cur = s
        while cur < e:
            nxt_mid = (cur + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            seg_end = min(e, nxt_mid)
            mins = (seg_end - cur).total_seconds() / 60.0
            if mins > 0:
                _bucket(_d(cur))["screen_time_min"] += mins
            cur = seg_end

    # Off gaps: longest gap per day (assigned to the day the gap ENDS = wake-up day)
    for s, e in intervals_off:
        mins = int((e - s).total_seconds() // 60)
        if mins <= 0:
            continue
        day = _d(e)
        b = _bucket(day)
        if mins > b["inactive_minutes"]:
            b["inactive_minutes"] = mins
        # Overnight sleep: gap >= 180 min ending before noon -> sleep for that day
        if mins >= 180 and e.astimezone(IST).hour < 12:
            if mins > b["sleep_minutes"]:
                b["sleep_minutes"] = min(mins, 600)

    for day, b in days.items():
        b["screen_time_min"] = int(round(b["screen_time_min"]))
    return days


def main() -> int:
    target = _adb_target()
    now = datetime.now(IST)
    try:
        events = fetch_events(target)
    except Exception as exc:
        print(json.dumps({"status": "error", "error": f"adb fetch failed: {exc}"}))
        return 1
    if not events:
        print(json.dumps({"status": "error", "error": "no screen events found"}))
        return 1

    days = compute_days(events, now)
    from pathlib import Path
    from bro_state import BroStateDB
    db = BroStateDB(Path(DB))
    written = []
    for day, b in sorted(days.items()):
        payload = {
            "screen_time_min": b["screen_time_min"],
            "inactive_minutes": b["inactive_minutes"],
            "source": "adb_usagestats",
            "raw_json": json.dumps({"events": len(events), "computed_at": now.isoformat()}),
        }
        if b["sleep_minutes"]:
            payload["sleep_minutes"] = b["sleep_minutes"]
            payload["sleep_source"] = "inferred_screen_off"
        row = db.upsert_health_daily(day, payload)
        written.append({"day": day, "screen_time_min": row.get("screen_time_min"),
                        "inactive_minutes": row.get("inactive_minutes"),
                        "sleep_minutes": row.get("sleep_minutes"),
                        "sleep_source": row.get("sleep_source")})
    print(json.dumps({"status": "ok", "events": len(events), "days": written}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
