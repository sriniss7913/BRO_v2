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

# Reuse the canonical agenda filter so notification ads (Swiggy/redBus/Amazon/BRO reminders)
# never leak into the briefing, and overdue open agenda items are included.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    from bro_state import AGENDA_SOURCES, is_agenda_item
except Exception:  # pragma: no cover
    AGENDA_SOURCES = {"user", "manual", "bro_agenda", "agenda", "calendar"}

    def is_agenda_item(item: dict) -> bool:
        src = str(item.get("source") or "").strip().lower()
        status = str(item.get("status") or "").strip().lower()
        if status in {"closed", "reminded", "reminder_scheduled", "cancelled", "canceled", "done", "expired"}:
            return False
        if src in {"com.example.bro", "bro_reminder", "bro_watch", "watch_job"}:
            return False
        return src in AGENDA_SOURCES or any(k in src for k in ("calendar", "outlook", "teams", "meeting", "event"))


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


def _weather_line(lat: float | None = None, lon: float | None = None) -> str:
    try:
        loc = f"{lat:.4f},{lon:.4f}" if (lat is not None and lon is not None) else ""
        url = f"https://wttr.in/{loc}?format=%c+%t+(feels+%f)"
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            txt = r.read().decode("utf-8", "ignore").strip()
        return txt[:120] if txt else ""
    except Exception:
        return ""



def _location_line(db_path: Path | str = DB_PATH) -> str:
    """Latest known location from location_history (hourly tracker)."""
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            r = conn.execute(
                "SELECT ts_ist, address, lat, lon, source FROM location_history ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        if not r:
            return ""
        addr = (r["address"] or "").strip()
        # keep the short readable part: first 2 comma segments
        parts = [x.strip() for x in addr.split(",") if x.strip()]
        short = ", ".join(parts[:3]) if parts else f"{r['lat']:.4f},{r['lon']:.4f}"
        ts = (r["ts_ist"] or "")[-8:-3]  # HH:MM
        return f"{short} (as of {ts} IST)"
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

    agenda, reminders, overdue = [], [], []
    for r in rows:
        item = dict(r)
        dt = _parse_ist(item.get("event_time") or "")
        if dt is None:
            continue
        status = (item.get("status") or "").strip().lower()
        source = (item.get("source") or "").strip().lower()
        if source == "bro_reminder":
            if status == "reminder_scheduled" and dt.date() == today:
                reminders.append((dt, item.get("title") or "Reminder"))
            continue
        if dt.date() == today:
            if not is_agenda_item(item):
                continue
            agenda.append((dt, item.get("title") or "Plan"))
        elif dt.date() < today and status in ("open", "pending") and source in AGENDA_SOURCES and is_agenda_item(item):
            overdue.append((dt, item.get("title") or "Plan", (today - dt.date()).days))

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
    if overdue:
        lines.append(f"Overdue agenda ({len(overdue)}):")
        for dt, title, days in overdue:
            lines.append(f"  \u26a0\ufe0f Overdue ({days}d) {dt.strftime('%d %b %H:%M')} - {title}")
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

    # LLM API cost (usage_ledger lives in pi_state.db, next to bro_state.db)
    llm_y = 0.0
    llm_m = 0.0
    llm_calls = 0
    try:
        _pdb = Path(str(db_path)).with_name("pi_state.db")
        if _pdb.exists():
            _lc = sqlite3.connect(str(_pdb))
            _lc.row_factory = sqlite3.Row
            try:
                _r = _lc.execute(
                    "SELECT COALESCE(SUM(estimated_inr), 0.0) AS inr, COUNT(*) AS calls FROM usage_ledger WHERE date_key = ?",
                    (yesterday.strftime("%Y-%m-%d"),),
                ).fetchone()
                llm_y = float(_r["inr"] or 0.0)
                llm_calls = int(_r["calls"] or 0)
                _r2 = _lc.execute(
                    "SELECT COALESCE(SUM(estimated_inr), 0.0) AS inr FROM usage_ledger WHERE substr(date_key, 1, 7) = ?",
                    (today.strftime("%Y-%m"),),
                ).fetchone()
                llm_m = float(_r2["inr"] or 0.0)
            finally:
                _lc.close()
    except Exception:
        pass
    lines.append(f"LLM cost: yesterday Rs {llm_y:.2f} ({llm_calls} calls) | this month Rs {llm_m:.2f}")
    try:
        _hc = sqlite3.connect(str(db_path))
        _hc.row_factory = sqlite3.Row
        try:
            _r = _hc.execute("SELECT * FROM health_daily WHERE day=?", (yesterday.strftime("%Y-%m-%d"),)).fetchone()
        finally:
            _hc.close()
        hrow = dict(_r) if _r else {}
        hparts = []
        if hrow.get("steps"):
            hparts.append(f"{hrow['steps']} steps")
        if hrow.get("sleep_minutes"):
            hparts.append(f"{hrow['sleep_minutes']/60:.1f}h sleep")
        if hrow.get("screen_time_min"):
            hparts.append(f"{hrow['screen_time_min']}m screen")
        if hparts:
            lines.append("Health (yesterday): " + ", ".join(hparts))
    except Exception:
        pass
    loc = _location_line(db_path)
    if loc:
        lines.append(f"Location: {loc}")
    _wlat = _wlon = None
    try:
        _wc = sqlite3.connect(str(db_path))
        _wr = _wc.execute("SELECT lat, lon FROM location_history ORDER BY id DESC LIMIT 1").fetchone()
        _wc.close()
        if _wr:
            _wlat, _wlon = _wr[0], _wr[1]
    except Exception:
        pass
    w = _weather_line(_wlat, _wlon)
    if w:
        lines.append(f"Weather: {w}")

    return {
        "ok": True,
        "date": today.strftime("%Y-%m-%d"),
        "as_of_ist": now.isoformat(),
        "agenda_count": len(agenda),
        "overdue_count": len(overdue),
        "reminder_count": len(reminders),
        "yesterday_spend": round(y_spend, 2),
        "llm_cost_yesterday": round(llm_y, 4),
        "llm_cost_month": round(llm_m, 4),
        "llm_calls_yesterday": llm_calls,
        "text": "\n".join(lines),
    }


if __name__ == "__main__":
    print(json.dumps(build_briefing(), ensure_ascii=False, indent=2))
