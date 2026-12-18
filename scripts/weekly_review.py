#!/usr/bin/env python3
"""B.R.O. Weekly self-review builder (Sunday 19:00 IST).

Summarises the last 7 days: agenda completion, spend trend, tool failures
(from data/failure_skills.json), skills learned, and top improvement hints.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DB_PATH = Path("/home/tony/bro-pi/bro_state.db")
FAILURE_LEDGER = Path("/home/tony/bro-pi/data/failure_skills.json")
SKILLS_DIR = Path("/home/tony/bro-pi/brain/skills")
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


def _parse_ist_str(raw: str) -> datetime | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S IST", "%Y-%m-%d %H:%M IST", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=IST)
        except Exception:
            continue
    return _parse_ist(raw)


def _load_failures() -> list[dict]:
    try:
        data = json.loads(FAILURE_LEDGER.read_text(encoding="utf-8"))
    except Exception:
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    if isinstance(entries, dict):
        return list(entries.values())
    return entries if isinstance(entries, list) else []


def build_review(db_path: Path | str = DB_PATH, days: int = 7) -> dict:
    now = datetime.now(IST)
    start = now - timedelta(days=days)
    prev_start = start - timedelta(days=days)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        plans = conn.execute("SELECT * FROM plans ORDER BY event_time ASC").fetchall()
        txs = conn.execute("SELECT * FROM transactions ORDER BY timestamp DESC LIMIT 2000").fetchall()
    finally:
        conn.close()

    # --- agenda ---
    closed = open_items = overdue = 0
    overdue_titles: list[str] = []
    for r in plans:
        dt = _parse_ist(r["event_time"] or "")
        if dt is None or not (start <= dt <= now):
            continue
        status = (r["status"] or "").strip().lower()
        source = (r["source"] or "").strip().lower()
        if source == "bro_reminder":
            continue
        if status in ("closed", "done", "cancelled"):
            closed += 1
        else:
            open_items += 1
            if dt < now:
                overdue += 1
                overdue_titles.append(r["title"] or "Plan")

    # --- spend ---
    spend_now = spend_prev = 0.0
    cats: dict[str, float] = {}
    for r in txs:
        dt = _parse_ist(r["timestamp"] or "")
        if dt is None or (r["direction"] or "").lower() != "debit":
            continue
        amt = float(r["amount"] or 0)
        if start <= dt <= now:
            spend_now += amt
            cat = (r["category"] or "Other").strip() or "Other"
            cats[cat] = cats.get(cat, 0.0) + amt
        elif prev_start <= dt < start:
            spend_prev += amt
    top_cats = sorted(cats.items(), key=lambda kv: kv[1], reverse=True)[:3]

    # --- failures ---
    failures = _load_failures()
    recent_fail = []
    for e in failures:
        seen = _parse_ist_str(e.get("last_seen") or "")
        if seen is not None and seen >= start:
            recent_fail.append(e)
    unresolved = [e for e in recent_fail if not e.get("resolved")]
    fail_total = sum(int(e.get("count") or 1) for e in recent_fail)

    # --- skills ---
    skills = sorted(SKILLS_DIR.glob("*.md")) if SKILLS_DIR.exists() else []
    new_skills = []
    for p in skills:
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, IST)
        except Exception:
            continue
        if mt >= start:
            new_skills.append(p.stem)

    # --- improvement hints ---
    hints: list[str] = []
    if unresolved:
        top = sorted(unresolved, key=lambda e: int(e.get("count") or 1), reverse=True)[:2]
        for e in top:
            hints.append(f"Fix recurring failure: {e.get('tool')} / {e.get('error_code')} (x{e.get('count', 1)})")
    if overdue:
        hints.append(f"Close or reschedule {overdue} overdue plan(s): {', '.join(overdue_titles[:3])}")
    if top_cats:
        hints.append(f"Watch top spend category: {top_cats[0][0]} (Rs {top_cats[0][1]:.0f})")
    if not hints:
        hints.append("No blockers this week — keep going.")

    # --- text ---
    lines = [f"Weekly self-review — {start.strftime('%d %b')} to {now.strftime('%d %b %Y')}"]
    lines.append(f"Agenda: {closed} done, {open_items} open ({overdue} overdue)")
    trend = ""
    if spend_prev > 0:
        pct = (spend_now - spend_prev) / spend_prev * 100.0
        trend = f" ({pct:+.0f}% vs prev week)"
    lines.append(f"Spend: Rs {spend_now:.0f}{trend}")
    if top_cats:
        lines.append("  Top: " + ", ".join(f"{c} Rs {a:.0f}" for c, a in top_cats))
    lines.append(f"Tool failures: {len(recent_fail)} type(s), {fail_total} hit(s), {len(unresolved)} unresolved")
    lines.append(f"Skills: {len(skills)} total" + (f", new: {', '.join(new_skills[:4])}" if new_skills else ""))
    lines.append("Improvements:")
    for h in hints[:3]:
        lines.append(f"  • {h}")

    return {
        "ok": True,
        "as_of_ist": now.isoformat(),
        "window_days": days,
        "plans_closed": closed,
        "plans_open": open_items,
        "plans_overdue": overdue,
        "spend_window": round(spend_now, 2),
        "spend_prev_window": round(spend_prev, 2),
        "top_categories": [{"category": c, "amount": round(a, 2)} for c, a in top_cats],
        "failure_types": len(recent_fail),
        "failure_hits": fail_total,
        "failure_unresolved": len(unresolved),
        "skills_total": len(skills),
        "skills_new": new_skills,
        "hints": hints[:3],
        "text": "\n".join(lines),
    }


if __name__ == "__main__":
    print(json.dumps(build_review(), ensure_ascii=False, indent=2))
