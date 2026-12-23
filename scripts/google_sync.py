"""Two-way Google Workspace sync into B.R.O.'s bro_state.db via mcp-google.

Syncs:
1. Google Calendar meetings (next 7 days) -> `plans` (source='google_calendar')
2. Google Tasks (pending) -> `plans` (source='google_tasks')
3. Recent Gmail threads (last 2 days) -> `chat_journal` (app='gmail', source='mcp_google')
4. Local B.R.O. reminders/plans -> pushes to Google Tasks (`create_task`, deduped via gtask_id)
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import mcp_host  # noqa: E402

DB_PATH = ROOT_DIR / "bro_state.db"
IST = ZoneInfo("Asia/Kolkata")


def _extract_json_text(res: dict[str, Any]) -> Any:
    if not res.get("ok"):
        return None
    content = (res.get("result") or {}).get("content") or []
    for c in content:
        if isinstance(c, dict) and c.get("type") == "text":
            txt = str(c.get("text") or "").strip()
            if not txt:
                continue
            try:
                return json.loads(txt)
            except Exception:
                return txt
    return None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _upsert_plan_by_ext(
    conn: sqlite3.Connection,
    ext_key: str,
    ext_id: str,
    title: str,
    event_time: str,
    source: str,
    details: dict[str, Any],
) -> bool:
    """Insert or update a plan row matched by ext_key/ext_id inside details_json."""
    if not ext_id or not title.strip():
        return False
    now = _utc_now()
    marker = f'"{ext_key}": "{ext_id}"'
    row = conn.execute(
        "SELECT plan_id FROM plans WHERE source = ? AND details_json LIKE ? LIMIT 1",
        (source, f"%{marker}%"),
    ).fetchone()
    payload = dict(details)
    payload[ext_key] = ext_id
    djson = json.dumps(payload, ensure_ascii=False)
    if row:
        conn.execute(
            "UPDATE plans SET title = ?, event_time = ?, details_json = ? WHERE plan_id = ?",
            (title.strip()[:260], event_time, djson, row[0]),
        )
        return False
    pid = f"g-{uuid.uuid4().hex[:10]}"
    conn.execute(
        """
        INSERT INTO plans (plan_id, title, event_time, source, status, conflict_with, details_json, reminded, created_at)
        VALUES (?, ?, ?, ?, 'confirmed', '', ?, 0, ?)
        """,
        (pid, title.strip()[:260], event_time, source, djson, now),
    )
    return True


def _is_holiday_calendar(ev: dict[str, Any]) -> bool:
    """Skip public-holiday calendar entries (e.g. Google 'Holidays in India')."""
    cal_id = str(ev.get("calendarId") or "").lower()
    cal_name = str(ev.get("calendar") or "").lower()
    if "holiday" in cal_id or "holiday" in cal_name:
        return True
    for tag in ev.get("alsoOn") or []:
        t = str(tag).lower()
        if "holiday" in t:
            return True
    return False


def sync_calendar(conn: sqlite3.Connection) -> dict[str, int]:
    data = _extract_json_text(mcp_host.call_tool("google", "agenda", {"days": 7}))
    events: list[dict[str, Any]] = []
    if isinstance(data, dict):
        for k in ("events", "items", "agenda"):
            if isinstance(data.get(k), list):
                events = [e for e in data[k] if isinstance(e, dict)]
                break
        if not events and isinstance(data.get("accounts"), list):
            for acc in data["accounts"]:
                if isinstance(acc, dict) and isinstance(acc.get("events"), list):
                    events.extend(e for e in acc["events"] if isinstance(e, dict))
    added = 0
    for ev in events:
        eid = str(ev.get("id") or ev.get("eventId") or ev.get("htmlLink") or "").strip()
        title = str(ev.get("summary") or ev.get("title") or "").strip()
        start = ev.get("start")
        if isinstance(start, dict):
            ev_time = str(start.get("dateTime") or start.get("date") or "")
        else:
            ev_time = str(start or ev.get("start_time") or "")
        if not eid or not title:
            continue
        if _is_holiday_calendar(ev):
            continue
        if _upsert_plan_by_ext(
            conn,
            "gcal_id",
            eid,
            title,
            ev_time,
            "google_calendar",
            {"location": ev.get("location", ""), "meet": ev.get("hangoutLink", "")},
        ):
            added += 1
    conn.commit()
    return {"seen": len(events), "added": added}


def sync_tasks_pull(conn: sqlite3.Connection) -> dict[str, int]:
    data = _extract_json_text(mcp_host.call_tool("google", "list_tasks", {"include_completed": False}))
    tasks: list[dict[str, Any]] = []
    if isinstance(data, dict):
        for k in ("tasks", "items"):
            if isinstance(data.get(k), list):
                tasks = [t for t in data[k] if isinstance(t, dict)]
                break
        if not tasks and isinstance(data.get("lists"), list):
            for lst in data["lists"]:
                if isinstance(lst, dict) and isinstance(lst.get("tasks"), list):
                    tasks.extend(t for t in lst["tasks"] if isinstance(t, dict))
        if not tasks and isinstance(data.get("accounts"), list):
            for acc in data["accounts"]:
                if isinstance(acc, dict):
                    for t in (acc.get("tasks") or []):
                        if isinstance(t, dict):
                            tasks.append(t)
                    for lst in (acc.get("lists") or []):
                        if isinstance(lst, dict):
                            tasks.extend(t for t in (lst.get("tasks") or []) if isinstance(t, dict))
    added = 0
    for t in tasks:
        tid = str(t.get("id") or t.get("taskId") or "").strip()
        title = str(t.get("title") or "").strip()
        due = str(t.get("due") or "").strip()
        if not tid or not title:
            continue
        if _upsert_plan_by_ext(
            conn,
            "gtask_id",
            tid,
            title,
            due,
            "google_tasks",
            {"notes": str(t.get("notes") or "")[:500], "list": str(t.get("taskListTitle") or "")},
        ):
            added += 1
    conn.commit()
    return {"seen": len(tasks), "added": added}


# --- Push filter (noise guard) -------------------------------------------
# Only real, user-facing B.R.O. agenda items are pushed to Google Tasks.
# Notification-sourced rows (com.swiggy.android, com.agoda..., com.google.android.gm,
# com.example.bro generic "B.R.O. Reminder", etc.) are NEVER pushed.
PUSH_ALLOWED_SOURCES = {
    "user",
    "bro_reminder",
    "manual",
    "voice",
    "agenda",
    "bro",
    "bro_plan",
}
PUSH_BLOCKED_TITLE_PREFIXES = (
    "b.r.o. reminder",
    "bro reminder",
    "mail delivery subsystem",
)
PUSH_BLOCKED_TITLE_SUBSTRINGS = (
    "order food with",
    "prices have increased",
    "weekly backup reminder",
    "dinecash",
)


def _is_pushable(title: str, source: str, ev_time: str) -> bool:
    """True only for genuine user agenda items (never notification noise)."""
    src = (source or "").strip().lower()
    t = (title or "").strip()
    tl = t.lower()
    if not t:
        return False
    # Android package sources (com.*, in.*, org.*, net.*) are notification noise.
    if src not in PUSH_ALLOWED_SOURCES:
        return False
    if tl.startswith(PUSH_BLOCKED_TITLE_PREFIXES):
        return False
    if any(bad in tl for bad in PUSH_BLOCKED_TITLE_SUBSTRINGS):
        return False
    # Skip stale items whose date is already in the past (IST).
    if ev_time and len(str(ev_time)) >= 10:
        day = str(ev_time)[:10]
        if len(day) == 10 and day[4] == "-" and day[7] == "-":
            today_ist = datetime.now(IST).strftime("%Y-%m-%d")
            if day < today_ist:
                return False
    return True


def sync_tasks_push(conn: sqlite3.Connection) -> dict[str, int]:
    """Push local B.R.O. agenda items (without gtask_id) to Google Tasks.

    Strictly filtered: only whitelisted sources (user / bro_reminder / manual /
    voice / agenda) and non-generic titles are pushed, so notification spam
    never lands in Google Tasks.
    """
    placeholders = ",".join("?" for _ in PUSH_ALLOWED_SOURCES)
    rows = conn.execute(
        f"""
        SELECT plan_id, title, event_time, source, details_json
        FROM plans
        WHERE source IN ({placeholders})
          AND status IN ('open', 'pending', 'confirmed', 'reminder_scheduled')
          AND details_json NOT LIKE '%gtask_id%'
          AND title != ''
        ORDER BY created_at DESC
        LIMIT 8
        """,
        tuple(sorted(PUSH_ALLOWED_SOURCES)),
    ).fetchall()
    # Dedupe: a bro_reminder that mirrors a user agenda item (same day, same
    # title prefix) must not create a second Google Task.
    user_keys: set[tuple[str, str]] = set()
    for _pid, _t, _et, _src, _dj in rows:
        if (_src or "").strip().lower() == "user":
            user_keys.add((str(_et or "")[:10], str(_t or "").strip().lower()[:25]))

    pushed = 0
    skipped = 0
    for pid, title, ev_time, source, djson in rows:
        if not _is_pushable(title, source, ev_time):
            skipped += 1
            continue
        if (source or "").strip().lower() == "bro_reminder":
            key = (str(ev_time or "")[:10], str(title or "").strip().lower()[:25])
            if any(k[0] == key[0] and (key[1].startswith(k[1]) or k[1].startswith(key[1])) for k in user_keys):
                skipped += 1
                continue
        args: dict[str, Any] = {
            "account": "personal",
            "task_list": "@default",
            "title": str(title)[:200],
            "notes": f"Synced from B.R.O. ({source}) | plan_id={pid}",
        }
        if ev_time and len(str(ev_time)) >= 10:
            due_day = str(ev_time)[:10]
            if len(due_day) == 10 and due_day[4] == "-" and due_day[7] == "-":
                args["due"] = due_day
        res = _extract_json_text(mcp_host.call_tool("google", "create_task", args))
        gtask_id = ""
        if isinstance(res, dict):
            created = res.get("created") if isinstance(res.get("created"), dict) else {}
            gtask_id = str(
                created.get("taskId")
                or created.get("id")
                or res.get("taskId")
                or res.get("id")
                or (res.get("task") or {}).get("id")
                or ""
            )
        if gtask_id:
            try:
                det = json.loads(djson or "{}")
            except Exception:
                det = {}
            det["gtask_id"] = gtask_id
            conn.execute("UPDATE plans SET details_json = ? WHERE plan_id = ?", (json.dumps(det, ensure_ascii=False), pid))
            conn.commit()
            pushed += 1
    return {"checked": len(rows), "pushed": pushed, "skipped": skipped}


def sync_gmail(conn: sqlite3.Connection) -> dict[str, int]:
    data = _extract_json_text(mcp_host.call_tool("google", "search_threads", {"query": "newer_than:2d", "max_results": 20}))
    threads: list[dict[str, Any]] = []
    if isinstance(data, dict):
        for k in ("threads", "messages", "items"):
            if isinstance(data.get(k), list):
                threads = [t for t in data[k] if isinstance(t, dict)]
                break
        if not threads and isinstance(data.get("accounts"), list):
            for acc in data["accounts"]:
                if isinstance(acc, dict):
                    for k in ("threads", "messages"):
                        if isinstance(acc.get(k), list):
                            threads.extend(t for t in acc[k] if isinstance(t, dict))
    added = 0
    now_epoch = int(datetime.now(timezone.utc).timestamp() * 1000)
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    for th in threads:
        tid = str(th.get("id") or th.get("threadId") or "").strip()
        subj = str(th.get("subject") or "").strip()
        sender = str(th.get("from") or th.get("sender") or "gmail").strip()[:120]
        snip = str(th.get("snippet") or th.get("preview") or "").strip()
        preview = f"{subj}: {snip}".strip(": ")[:500]
        if not preview:
            continue
        dedupe_key = hashlib.sha256(f"gmail:{tid or preview[:120]}".encode("utf-8")).hexdigest()[:32]
        exists = conn.execute("SELECT 1 FROM chat_journal WHERE dedupe_hash = ? LIMIT 1", (dedupe_key,)).fetchone()
        if exists:
            continue
        conn.execute(
            """
            INSERT INTO chat_journal (app, sender, conversation_title, is_group, message_preview, received_epoch, received_at_ist, source, dedupe_hash)
            VALUES ('gmail', ?, ?, 0, ?, ?, ?, 'mcp_google', ?)
            """,
            (sender, subj[:180] or sender, preview, now_epoch, now_ist, dedupe_key),
        )
        added += 1
    conn.commit()
    return {"seen": len(threads), "added": added}


def run_sync() -> dict[str, Any]:
    conn = sqlite3.connect(DB_PATH)
    try:
        out = {
            "calendar": sync_calendar(conn),
            "tasks_pull": sync_tasks_pull(conn),
            "tasks_push": sync_tasks_push(conn),
            "gmail": sync_gmail(conn),
        }
    finally:
        conn.close()
    linker = ROOT_DIR / "scripts" / "entity_linker.py"
    if linker.exists():
        try:
            subprocess.run([sys.executable, str(linker)], cwd=str(ROOT_DIR), capture_output=True, timeout=60)
            out["entity_linker"] = "ran"
        except Exception as exc:
            out["entity_linker"] = f"err:{exc}"
    return out


if __name__ == "__main__":
    print(json.dumps(run_sync(), indent=2, ensure_ascii=False))
