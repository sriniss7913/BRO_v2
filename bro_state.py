"""Unified SQLite (WAL + FK) state store (`bro_state.db`) & 3-tier MemoryManager."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import struct
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from brain_store import BrainStore


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- Agenda vs reminder/notification classification (plans table) ---
AGENDA_SOURCES = {"user", "manual", "bro_agenda", "agenda", "calendar"}
AGENDA_SOURCE_KEYWORDS = ("calendar", "outlook", "teams", "meeting", "event")
NON_AGENDA_SOURCES = {"com.example.bro", "bro_reminder", "bro_watch", "watch_job"}
NON_AGENDA_STATUSES = {"closed", "reminded", "reminder_scheduled", "cancelled", "canceled", "done", "expired"}


def is_agenda_item(item: dict[str, Any]) -> bool:
    """True only for real agenda/calendar items — excludes BRO reminders, watch jobs and app notification ads."""
    src = str(item.get("source") or "").strip().lower()
    title = str(item.get("title") or "").strip().lower()
    status = str(item.get("status") or "").strip().lower()
    if status in NON_AGENDA_STATUSES:
        return False
    if src in NON_AGENDA_SOURCES:
        return False
    if src in AGENDA_SOURCES:
        return True
    if any(k in src for k in AGENDA_SOURCE_KEYWORDS):
        return True
    if "reminder" in title or "b.r.o." in title:
        return False
    return False


def _cosine_sim(a: bytes | None, b: list[float] | None) -> float:
    if not a or not b or len(a) != len(b) * 4:
        return 0.0
    vec_a = struct.unpack(f"<{len(b)}f", a)
    dot = sum(x * y for x, y in zip(vec_a, b))
    na = math.sqrt(sum(x * x for x in vec_a))
    nb = math.sqrt(sum(y * y for y in b))
    return (dot / (na * nb)) if (na > 0 and nb > 0) else 0.0


class BroStateDB:
    """Manages `bro_state.db` in WAL mode with foreign keys enabled."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    rolling_summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    turn_id TEXT UNIQUE,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    source_agent TEXT NOT NULL DEFAULT 'phone_s24',
                    target_agent TEXT NOT NULL DEFAULT 'pi_bro',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    citations_json TEXT NOT NULL DEFAULT '[]',
                    images_json TEXT NOT NULL DEFAULT '[]',
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bro_messages_session ON messages(session_id, id);

                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT NOT NULL UNIQUE,
                    value TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'fact',
                    source_agent TEXT NOT NULL DEFAULT '',
                    embedding_blob BLOB,
                    updated_at TEXT NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    key,
                    value,
                    category
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL DEFAULT 'default',
                    target_device TEXT NOT NULL DEFAULT 'pc',
                    command TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bro_jobs_status ON jobs(status, created_at);

                CREATE TABLE IF NOT EXISTS files (
                    file_id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    storage_path TEXT NOT NULL,
                    source_device TEXT NOT NULL DEFAULT 'phone',
                    sha256 TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS skills (
                    name TEXT PRIMARY KEY,
                    description TEXT NOT NULL DEFAULT '',
                    command TEXT NOT NULL DEFAULT '',
                    device TEXT NOT NULL DEFAULT 'pi',
                    triggers_json TEXT NOT NULL DEFAULT '[]',
                    brain_path TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS plans (
                    plan_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    event_time TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'notification',
                    status TEXT NOT NULL DEFAULT 'pending',
                    conflict_with TEXT NOT NULL DEFAULT '',
                    details_json TEXT NOT NULL DEFAULT '{}',
                    reminded INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bro_plans_time ON plans(event_time, status);

                CREATE TABLE IF NOT EXISTS agent_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    device TEXT NOT NULL,
                    session_id TEXT NOT NULL DEFAULT '',
                    job_id TEXT NOT NULL DEFAULT '',
                    level TEXT NOT NULL DEFAULT 'INFO',
                    component TEXT NOT NULL DEFAULT 'core',
                    message TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_bro_logs_ts ON agent_logs(timestamp, device, level);

                CREATE TABLE IF NOT EXISTS transactions (
                    tx_id TEXT PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    month_key TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    amount REAL NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'INR',
                    merchant TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'Other',
                    payment_method TEXT NOT NULL DEFAULT 'UPI',
                    upi_ref TEXT DEFAULT '',
                    account_last4 TEXT DEFAULT '',
                    source_app TEXT NOT NULL DEFAULT '',
                    raw_snippet TEXT NOT NULL DEFAULT '',
                    dedupe_hash TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_tx_dedupe ON transactions(dedupe_hash);
                CREATE INDEX IF NOT EXISTS idx_tx_month ON transactions(month_key, direction, timestamp);

                CREATE TABLE IF NOT EXISTS file_index (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device TEXT NOT NULL,
                    bucket TEXT NOT NULL DEFAULT 'other',
                    full_path TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    ext TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    modified_epoch REAL NOT NULL DEFAULT 0,
                    snippet TEXT NOT NULL DEFAULT '',
                    indexed_at_ist TEXT NOT NULL,
                    UNIQUE(device, full_path)
                );
                CREATE INDEX IF NOT EXISTS idx_file_index_dev_bkt_mod ON file_index(device, bucket, modified_epoch DESC);
                CREATE INDEX IF NOT EXISTS idx_file_index_name ON file_index(filename);

                CREATE TABLE IF NOT EXISTS chat_journal (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedupe_hash TEXT NOT NULL UNIQUE,
                    app TEXT NOT NULL DEFAULT 'whatsapp',
                    sender TEXT NOT NULL DEFAULT '',
                    conversation_title TEXT NOT NULL DEFAULT '',
                    is_group INTEGER NOT NULL DEFAULT 0,
                    message_preview TEXT NOT NULL DEFAULT '',
                    received_epoch REAL NOT NULL DEFAULT 0,
                    received_at_ist TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'notif_listener'
                );
                CREATE INDEX IF NOT EXISTS idx_chat_journal_sender_ts ON chat_journal(sender, received_epoch DESC);
                CREATE INDEX IF NOT EXISTS idx_chat_journal_ts ON chat_journal(received_epoch DESC);

                CREATE TABLE IF NOT EXISTS merchant_categories (
                    merchant_key TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recent_artifacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    artifact_id TEXT UNIQUE NOT NULL,
                    session_id TEXT NOT NULL DEFAULT 'default',
                    device TEXT NOT NULL,
                    full_path TEXT NOT NULL DEFAULT '',
                    local_pi_path TEXT NOT NULL DEFAULT '',
                    filename TEXT NOT NULL,
                    mime TEXT NOT NULL DEFAULT 'application/octet-stream',
                    file_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_recent_artifacts_ts ON recent_artifacts(created_at DESC);
                CREATE TABLE IF NOT EXISTS agy_jobs (
                    job_id TEXT PRIMARY KEY,
                    project_name TEXT NOT NULL,
                    repo_path TEXT NOT NULL,
                    session_id TEXT NOT NULL DEFAULT 'default',
                    prompt TEXT NOT NULL,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'running',
                    summary TEXT NOT NULL DEFAULT '',
                    diff_stat TEXT NOT NULL DEFAULT '',
                    log_tail TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS agy_project_sessions (
                    project_name TEXT PRIMARY KEY,
                    repo_path TEXT NOT NULL,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS health_daily (
                    day TEXT PRIMARY KEY,
                    steps INTEGER NOT NULL DEFAULT 0,
                    distance_m REAL NOT NULL DEFAULT 0,
                    active_calories REAL NOT NULL DEFAULT 0,
                    sleep_minutes INTEGER NOT NULL DEFAULT 0,
                    sleep_source TEXT NOT NULL DEFAULT '',
                    screen_time_min INTEGER NOT NULL DEFAULT 0,
                    inactive_minutes INTEGER NOT NULL DEFAULT 0,
                    heart_rate_avg REAL NOT NULL DEFAULT 0,
                    heart_rate_min REAL NOT NULL DEFAULT 0,
                    heart_rate_max REAL NOT NULL DEFAULT 0,
                    spo2_avg REAL NOT NULL DEFAULT 0,
                    weight_kg REAL NOT NULL DEFAULT 0,
                    watch_used INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'phone',
                    raw_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batch_jobs (
                    batch_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL DEFAULT 'default',
                    title TEXT NOT NULL,
                    goal TEXT NOT NULL DEFAULT '',
                    verify_cmd TEXT NOT NULL DEFAULT '',
                    workdir TEXT NOT NULL DEFAULT '',
                    device TEXT NOT NULL DEFAULT 'pi',
                    status TEXT NOT NULL DEFAULT 'running',
                    total_items INTEGER NOT NULL DEFAULT 0,
                    done_items INTEGER NOT NULL DEFAULT 0,
                    failed_items INTEGER NOT NULL DEFAULT 0,
                    pid INTEGER NOT NULL DEFAULT 0,
                    log_path TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batch_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    command TEXT NOT NULL,
                    verify_cmd TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    output_tail TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_batch_items_batch_seq ON batch_items(batch_id, seq);
                CREATE TABLE IF NOT EXISTS pending_phone_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            for col_sql in (
                "ALTER TABLE jobs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE jobs ADD COLUMN next_run_at TEXT NOT NULL DEFAULT ''",
            ):
                try:
                    self._conn.execute(col_sql)
                except sqlite3.OperationalError:
                    pass
            self._conn.commit()

    def record_recent_artifact(
        self,
        *,
        artifact_id: str,
        device: str,
        filename: str,
        full_path: str = "",
        local_pi_path: str = "",
        mime: str = "application/octet-stream",
        file_id: str = "",
        session_id: str = "default",
    ) -> dict[str, Any]:
        now = _utc_now()
        aid = (artifact_id or file_id or uuid.uuid4().hex[:12]).strip()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO recent_artifacts(artifact_id, session_id, device, full_path, local_pi_path, filename, mime, file_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(artifact_id) DO UPDATE SET
                    session_id=excluded.session_id,
                    device=excluded.device,
                    full_path=CASE WHEN excluded.full_path != '' THEN excluded.full_path ELSE recent_artifacts.full_path END,
                    local_pi_path=CASE WHEN excluded.local_pi_path != '' THEN excluded.local_pi_path ELSE recent_artifacts.local_pi_path END,
                    filename=excluded.filename,
                    mime=excluded.mime,
                    file_id=CASE WHEN excluded.file_id != '' THEN excluded.file_id ELSE recent_artifacts.file_id END,
                    created_at=excluded.created_at
                """,
                (aid, session_id or "default", device, full_path, local_pi_path, filename, mime, file_id, now),
            )
            self._conn.commit()
        return {"artifact_id": aid, "device": device, "filename": filename, "full_path": full_path, "local_pi_path": local_pi_path, "file_id": file_id, "created_at": now}

    def get_recent_artifacts(self, limit: int = 5, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if session_id:
                rows = self._conn.execute(
                    "SELECT artifact_id, session_id, device, full_path, local_pi_path, filename, mime, file_id, created_at FROM recent_artifacts WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
                    (session_id, limit),
                ).fetchall()
                if not rows:
                    rows = self._conn.execute(
                        "SELECT artifact_id, session_id, device, full_path, local_pi_path, filename, mime, file_id, created_at FROM recent_artifacts ORDER BY created_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT artifact_id, session_id, device, full_path, local_pi_path, filename, mime, file_id, created_at FROM recent_artifacts ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "artifact_id": r[0],
                "session_id": r[1],
                "device": r[2],
                "full_path": r[3],
                "local_pi_path": r[4],
                "filename": r[5],
                "mime": r[6],
                "file_id": r[7],
                "created_at": r[8],
            }
            for r in rows
        ]

    def ensure_session(self, session_id: str) -> None:
        sid = (session_id or "default").strip() or "default"
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO sessions(session_id, rolling_summary, created_at, updated_at) VALUES (?, '', ?, ?)",
                (sid, now, now),
            )
            self._conn.commit()

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        turn_id: str | None = None,
        source_agent: str = "phone_s24",
        target_agent: str = "pi_bro",
        citations: list[dict[str, Any]] | None = None,
        images: list[dict[str, Any]] | None = None,
        steps: list[dict[str, Any]] | None = None,
    ) -> None:
        sid = (session_id or "default").strip() or "default"
        self.ensure_session(sid)
        tid = (turn_id or str(uuid.uuid4())).strip()
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO messages(
                    turn_id, session_id, source_agent, target_agent, role, content,
                    citations_json, images_json, steps_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(turn_id) DO UPDATE SET
                    content = excluded.content,
                    citations_json = excluded.citations_json,
                    images_json = excluded.images_json,
                    steps_json = excluded.steps_json
                """,
                (
                    tid,
                    sid,
                    source_agent,
                    target_agent,
                    role,
                    content,
                    json.dumps(citations or [], ensure_ascii=False),
                    json.dumps(images or [], ensure_ascii=False),
                    json.dumps(steps or [], ensure_ascii=False),
                    now,
                ),
            )
            self._conn.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (now, sid))
            self._conn.commit()

    def get_session(self, session_id: str) -> dict[str, Any]:
        sid = (session_id or "default").strip() or "default"
        self.ensure_session(sid)
        with self._lock:
            row = self._conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
            return dict(row) if row else {"session_id": sid, "rolling_summary": ""}

    def update_rolling_summary(self, session_id: str, summary: str) -> None:
        sid = (session_id or "default").strip() or "default"
        self.ensure_session(sid)
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET rolling_summary = ?, updated_at = ? WHERE session_id = ?",
                (summary, _utc_now(), sid),
            )
            self._conn.commit()

    def list_sessions(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._lock:
            for col_sql in (
                "ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE sessions ADD COLUMN category TEXT NOT NULL DEFAULT ''",
            ):
                try:
                    self._conn.execute(col_sql)
                except Exception:
                    pass
            rows = self._conn.execute(
                """
                SELECT session_id,
                       COALESCE(
                           NULLIF(title, ''),
                           (SELECT substr(trim(replace(content, char(10), ' ')), 1, 46)
                            FROM messages m
                            WHERE m.session_id = sessions.session_id AND m.role = 'user' AND trim(m.content) != ''
                            ORDER BY m.id ASC LIMIT 1),
                           NULLIF(rolling_summary, ''),
                           session_id
                       ) AS title,
                       COALESCE(category, '') AS category,
                       rolling_summary,
                       updated_at
                FROM sessions
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 100)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def rename_session(self, session_id: str, title: str, category: str = "") -> dict[str, Any]:
        sid = (session_id or "").strip()
        clean_title = " ".join((title or "").split())[:80]
        clean_cat = " ".join((category or "").split())[:24]
        if not sid or not clean_title:
            return {"ok": False, "error": "session_id and title are required"}
        now = _utc_now()
        with self._lock:
            for col_sql in (
                "ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE sessions ADD COLUMN category TEXT NOT NULL DEFAULT ''",
            ):
                try:
                    self._conn.execute(col_sql)
                except Exception:
                    pass
            self._conn.execute(
                "INSERT OR IGNORE INTO sessions(session_id, rolling_summary, created_at, updated_at) VALUES (?, '', ?, ?)",
                (sid, now, now),
            )
            if clean_cat:
                self._conn.execute(
                    "UPDATE sessions SET title = ?, category = ?, updated_at = ? WHERE session_id = ?",
                    (clean_title, clean_cat, now, sid),
                )
            else:
                self._conn.execute(
                    "UPDATE sessions SET title = ?, updated_at = ? WHERE session_id = ?",
                    (clean_title, now, sid),
                )
            self._conn.commit()
        return {"ok": True, "session_id": sid, "title": clean_title, "category": clean_cat}

    def auto_title_session(self, session_id: str, user_msg: str, assistant_msg: str = "") -> None:
        """Auto-generate a `Category • Short Summary` title if session has no custom title yet."""
        sid = (session_id or "").strip()
        if not sid:
            return
        with self._lock:
            for col_sql in (
                "ALTER TABLE sessions ADD COLUMN title TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE sessions ADD COLUMN category TEXT NOT NULL DEFAULT ''",
            ):
                try:
                    self._conn.execute(col_sql)
                except Exception:
                    pass
            row = self._conn.execute("SELECT title FROM sessions WHERE session_id = ?", (sid,)).fetchone()
            if row and (row["title"] or "").strip():
                return
        blob = f"{user_msg} {assistant_msg[:400]}".lower()
        if any(k in blob for k in ("karishya", "batch", "tsc", "commit", "git", "branch", "orchestrator", "bug", "error", "api", "code", "deploy")):
            cat = "Dev"
        elif any(k in blob for k in ("spend", "expense", "upi", "bank", "rs", "inr", "salary", "payment", "budget")):
            cat = "Finance"
        elif any(k in blob for k in ("reminder", "agenda", "plan", "meeting", "schedule", "tomorrow", "calendar")):
            cat = "PA"
        elif any(k in blob for k in ("steps", "sleep", "health", "weight", "heart", "walk", "workout")):
            cat = "Health"
        elif any(k in blob for k in ("file", "pdf", "download", "folder", "photo", "gallery", "pan card", "screenshot")):
            cat = "Files"
        elif any(k in blob for k in ("whatsapp", "notification", "adb", "s24", "phone", "call")):
            cat = "Phone"
        elif any(k in blob for k in ("ups", "pc", "laptop", "stark", "srini")):
            cat = "PC"
        else:
            cat = "Chat"
        import re as _re
        clean_src = (assistant_msg if assistant_msg and len(assistant_msg) < 120 else user_msg) or user_msg
        clean_src = _re.sub(r"[*_`#\[\](){}<>]", " ", clean_src)
        stop = {"the", "a", "an", "is", "are", "was", "were", "in", "on", "at", "to", "for", "of", "and", "or", "can", "you", "me", "my", "please", "check", "tell", "give", "ok", "yes", "no", "i", "it", "this", "that"}
        words = [w for w in clean_src.split() if len(w) > 1 and w.lower() not in stop][:4]
        summary = " ".join(words).strip()[:42] or "General Chat"
        title = f"{cat} • {summary}"
        self.rename_session(sid, title, category=cat)

    def delete_session(self, session_id: str) -> dict[str, Any]:
        sid = (session_id or "").strip()
        if not sid:
            return {"ok": False, "deleted": 0}
        with self._lock:
            cur_m = self._conn.execute("DELETE FROM messages WHERE session_id = ?", (sid,))
            cur_s = self._conn.execute("DELETE FROM sessions WHERE session_id = ?", (sid,))
            self._conn.commit()
            return {"ok": True, "session_id": sid, "deleted_messages": cur_m.rowcount, "deleted_sessions": cur_s.rowcount}

    def get_session_messages(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        sid = (session_id or "default").strip() or "default"
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM (SELECT * FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                (sid, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_older_messages_to_compress(self, session_id: str, keep_last: int = 10) -> list[dict[str, Any]]:
        sid = (session_id or "default").strip() or "default"
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages WHERE session_id = ?
                AND id NOT IN (SELECT id FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?)
                ORDER BY id ASC
                """,
                (sid, sid, keep_last),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_memory(
        self,
        key: str,
        value: str,
        category: str = "fact",
        source_agent: str = "pi_bro",
        embedding: list[float] | None = None,
    ) -> None:
        now = _utc_now()
        blob = struct.pack(f"<{len(embedding)}f", *embedding) if embedding else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO memories(key, value, category, source_agent, embedding_blob, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    category = excluded.category,
                    source_agent = excluded.source_agent,
                    embedding_blob = COALESCE(excluded.embedding_blob, memories.embedding_blob),
                    updated_at = excluded.updated_at
                """,
                (key, value, category, source_agent, blob, now),
            )
            self._conn.execute("DELETE FROM memories_fts WHERE key = ?", (key,))
            self._conn.execute("INSERT INTO memories_fts(key, value, category) VALUES (?, ?, ?)", (key, value, category))
            self._conn.commit()

    def search_memories(self, query: str, limit: int = 5, query_embedding: list[float] | None = None) -> list[dict[str, Any]]:
        tokens = [t for t in re.findall(r"[A-Za-z0-9_]+", query or "") if len(t) >= 2]
        with self._lock:
            if tokens:
                match_expr = " OR ".join(f'"{t}"' for t in tokens[:8])
                try:
                    rows = self._conn.execute(
                        """
                        SELECT m.* FROM memories m
                        JOIN memories_fts f ON f.key = m.key
                        WHERE memories_fts MATCH ?
                        ORDER BY rank LIMIT ?
                        """,
                        (match_expr, limit * 2),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            else:
                rows = self._conn.execute("SELECT * FROM memories ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            if not rows:
                rows = self._conn.execute("SELECT * FROM memories ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            items = [dict(r) for r in rows]
        if query_embedding:
            items.sort(key=lambda x: _cosine_sim(x.get("embedding_blob"), query_embedding), reverse=True)
        for item in items:
            item.pop("embedding_blob", None)
        return items[:limit]

    # === Jobs ===
    def create_job(self, job_id: str, session_id: str, target_device: str, command: str, status: str = "queued") -> dict[str, Any]:
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs(job_id, session_id, target_device, command, status, result_json, error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, '{}', '', ?, ?)
                """,
                (job_id, session_id or "default", target_device, command, status, now, now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else {"job_id": job_id, "status": status}

    def update_job(self, job_id: str, status: str, result: dict[str, Any] | None = None, error: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET status = ?, result_json = ?, error = ?, updated_at = ? WHERE job_id = ?",
                (status, json.dumps(result or {}, ensure_ascii=False), error, _utc_now(), job_id),
            )
            self._conn.commit()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def list_jobs_by_status(self, statuses: tuple[str, ...], target_device: str = "pc") -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM jobs WHERE target_device = ? AND status IN ({placeholders}) ORDER BY created_at ASC",
                (target_device, *statuses),
            ).fetchall()
            return [dict(r) for r in rows]

    def schedule_retry_job(
        self,
        job_id: str,
        session_id: str,
        target_device: str,
        command: str,
        delay_sec: int = 60,
        max_retries: int = 3,
        error: str = "",
    ) -> dict[str, Any]:
        from datetime import timedelta

        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        next_at = (now_dt + timedelta(seconds=delay_sec)).isoformat()
        with self._lock:
            existing = self._conn.execute("SELECT retry_count FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            cur_retries = int(existing["retry_count"]) if existing else 0
            new_retries = cur_retries + 1
            if new_retries > max_retries:
                self._conn.execute(
                    """
                    INSERT INTO jobs(job_id, session_id, target_device, command, status, result_json, error, retry_count, next_run_at, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'failed', '{}', ?, ?, '', ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        status = 'failed', error = excluded.error, retry_count = excluded.retry_count, next_run_at = '', updated_at = excluded.updated_at
                    """,
                    (job_id, session_id or "default", target_device, command, error or "Max retries exceeded", new_retries, now, now),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO jobs(job_id, session_id, target_device, command, status, result_json, error, retry_count, next_run_at, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'retry_scheduled', '{}', ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        status = 'retry_scheduled', error = excluded.error, retry_count = excluded.retry_count, next_run_at = excluded.next_run_at, updated_at = excluded.updated_at
                    """,
                    (job_id, session_id or "default", target_device, command, error, new_retries, next_at, now, now),
                )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else {"job_id": job_id, "status": "retry_scheduled", "retry_count": new_retries, "next_run_at": next_at}

    def pop_due_retry_jobs(self, now_iso: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status = 'retry_scheduled' AND next_run_at != '' AND next_run_at <= ? ORDER BY next_run_at ASC",
                (now_iso,),
            ).fetchall()
            items = [dict(r) for r in rows]
            if items:
                ids = [(_utc_now(), r["job_id"]) for r in items]
                self._conn.executemany("UPDATE jobs SET status = 'running', updated_at = ? WHERE job_id = ?", ids)
                self._conn.commit()
            return items

    def list_recent_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    # === Files ===
    def register_file(
        self,
        file_id: str,
        filename: str,
        mime_type: str,
        size_bytes: int,
        storage_path: str,
        source_device: str = "phone",
        sha256: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO files(file_id, filename, mime_type, size_bytes, storage_path, source_device, sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (file_id, filename, mime_type, size_bytes, storage_path, source_device, sha256, now),
            )
            self._conn.commit()
        return {
            "file_id": file_id,
            "filename": filename,
            "mime_type": mime_type,
            "size_bytes": size_bytes,
            "storage_path": storage_path,
            "source_device": source_device,
            "sha256": sha256,
            "created_at": now,
        }

    def get_file(self, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()
            return dict(row) if row else None

    # === Skills ===
    def upsert_skill(self, name: str, description: str, command: str, device: str, triggers: list[str], brain_path: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO skills(name, description, command, device, triggers_json, brain_path, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (name, description, command, device, json.dumps(triggers, ensure_ascii=False), brain_path, _utc_now()),
            )
            self._conn.commit()

    # === Plans ===
    def add_plan(
        self,
        title: str,
        event_time: str,
        source: str = "notification",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pid = uuid.uuid4().hex[:12]
        now = _utc_now()
        with self._lock:
            conflict_row = self._conn.execute(
                "SELECT plan_id, title FROM plans WHERE event_time = ? AND status != 'cancelled' LIMIT 1",
                (event_time,),
            ).fetchone()
            conflict_with = f"{conflict_row['plan_id']}: {conflict_row['title']}" if conflict_row else ""
            status = "conflict" if conflict_with else "pending"
            self._conn.execute(
                """
                INSERT INTO plans(plan_id, title, event_time, source, status, conflict_with, details_json, reminded, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (pid, title, event_time, source, status, conflict_with, json.dumps(details or {}), now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM plans WHERE plan_id = ?", (pid,)).fetchone()
            return dict(row) if row else {"plan_id": pid, "status": status}

    def list_plans(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM plans ORDER BY event_time ASC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def update_plan_status(self, plan_id: str, status: str) -> bool:
        with self._lock:
            cur = self._conn.execute("UPDATE plans SET status = ? WHERE plan_id = ?", (status, plan_id))
            self._conn.commit()
            return cur.rowcount > 0

    def pop_due_plans(self, now_iso: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM plans WHERE reminded = 0 AND status IN ('pending', 'confirmed', 'conflict') AND event_time <= ?",
                (now_iso,),
            ).fetchall()
            items = [dict(r) for r in rows]
            if items:
                ids = [(r["plan_id"],) for r in items]
                self._conn.executemany("UPDATE plans SET reminded = 1 WHERE plan_id = ?", ids)
                self._conn.commit()
            return items

    # === Unified Logs ===
    def add_log(
        self,
        device: str,
        level: str,
        component: str,
        message: str,
        session_id: str = "",
        job_id: str = "",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO agent_logs(timestamp, device, session_id, job_id, level, component, message, details_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, device, session_id, job_id, level.upper(), component, message, json.dumps(details or {})),
            )
            self._conn.commit()
        return {"timestamp": ts, "device": device, "level": level.upper(), "component": component, "message": message}

    def query_logs(self, device: str = "", level: str = "", limit: int = 100) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if device.strip():
            clauses.append("device = ?")
            params.append(device.strip())
        if level.strip():
            clauses.append("level = ?")
            params.append(level.strip().upper())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(limit, 500)))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM agent_logs {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------------- HEALTH (Health Connect / screen-time sleep inference) ----------------
    _HEALTH_FIELDS = (
        "steps", "distance_m", "active_calories", "sleep_minutes", "sleep_source",
        "screen_time_min", "inactive_minutes", "heart_rate_avg", "heart_rate_min",
        "heart_rate_max", "spo2_avg", "weight_kg", "watch_used", "source", "raw_json",
    )

    @staticmethod
    def infer_sleep_minutes(screen_time_min: int, inactive_minutes: int, first_use: str = "", last_use: str = "") -> int:
        """Fallback sleep estimate when no watch sleep data exists.
        Uses the longest overnight inactivity window (screen off + no unlocks).
        Conservative: caps at 10h, requires >= 3h of inactivity to count."""
        try:
            inactive = int(inactive_minutes or 0)
        except Exception:
            inactive = 0
        if inactive < 180:
            return 0
        return min(inactive, 600)

    def upsert_health_daily(self, day: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Insert/merge one day of health data. Only non-empty fields overwrite existing values."""
        day = str(day or "").strip()[:10]
        if not day:
            raise ValueError("day (YYYY-MM-DD) is required")
        now = _utc_now()
        with self._lock:
            row = self._conn.execute("SELECT * FROM health_daily WHERE day = ?", (day,)).fetchone()
            cur = dict(row) if row else {f: (0 if f not in ("sleep_source", "source", "raw_json") else ("{}" if f == "raw_json" else "")) for f in self._HEALTH_FIELDS}
            for f in self._HEALTH_FIELDS:
                if f not in payload:
                    continue
                v = payload.get(f)
                if v is None or v == "":
                    continue
                if f == "raw_json":
                    cur[f] = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                elif f in ("sleep_source", "source"):
                    cur[f] = str(v)
                elif f == "watch_used":
                    cur[f] = 1 if v else 0
                else:
                    try:
                        cur[f] = float(v) if f in ("distance_m", "active_calories", "heart_rate_avg", "heart_rate_min", "heart_rate_max", "spo2_avg", "weight_kg") else int(float(v))
                    except Exception:
                        continue
            # Sleep fallback: no watch sleep -> infer from screen-off inactivity
            if not cur.get("sleep_minutes") and cur.get("inactive_minutes"):
                inferred = self.infer_sleep_minutes(cur.get("screen_time_min", 0), cur.get("inactive_minutes", 0))
                if inferred:
                    cur["sleep_minutes"] = inferred
                    cur["sleep_source"] = "inferred_inactivity"
            cols = ("day",) + self._HEALTH_FIELDS + ("updated_at",)
            vals = [day] + [cur.get(f) for f in self._HEALTH_FIELDS] + [now]
            self._conn.execute(
                f"INSERT INTO health_daily ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)}) "
                f"ON CONFLICT(day) DO UPDATE SET " + ",".join(f"{c}=excluded.{c}" for c in cols[1:]),
                vals,
            )
            self._conn.commit()
            return self.get_health_day(day) or {}

    def get_health_day(self, day: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM health_daily WHERE day = ?", (day,)).fetchone()
            return dict(row) if row else None

    def get_health_summary(self, days: int = 7) -> dict[str, Any]:
        days = max(1, min(int(days or 7), 90))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM health_daily ORDER BY day DESC LIMIT ?", (days,)
            ).fetchall()
        items = [dict(r) for r in rows]
        if not items:
            return {"status": "empty", "count": 0, "days": days, "items": []}
        def _avg(key: str) -> float:
            vals = [float(i.get(key) or 0) for i in items if float(i.get(key) or 0) > 0]
            return round(sum(vals) / len(vals), 1) if vals else 0
        return {
            "status": "ok",
            "count": len(items),
            "days": days,
            "latest": items[0],
            "avg_steps": round(_avg("steps")),
            "avg_sleep_minutes": round(_avg("sleep_minutes")),
            "avg_screen_time_min": round(_avg("screen_time_min")),
            "avg_heart_rate": _avg("heart_rate_avg"),
            "items": items,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()



    @staticmethod
    def _normalize_merchant_key(merchant: str) -> str:
        import re as _re
        return _re.sub(r"[^a-z0-9]+", " ", (merchant or "").lower()).strip()[:48]

    @staticmethod
    def _compute_tx_dedupe_hash(
        direction: str,
        amount: float,
        upi_ref: str = "",
        merchant: str = "",
        timestamp: str = "",
    ) -> str:
        import hashlib as _hashlib
        import re as _re
        from datetime import datetime as _dt, timezone as _tz

        d = (direction or "debit").strip().lower()
        amt_s = f"{float(amount):.2f}"
        ref_norm = _re.sub(r"[^a-z0-9]", "", (upi_ref or "").lower())
        if len(ref_norm) >= 6:
            key = f"utr|{d}|{amt_s}|{ref_norm}"
        else:
            m_norm = _re.sub(r"[^a-z0-9]", "", (merchant or "").lower())[:24]
            try:
                dt = _dt.fromisoformat((timestamp or "").replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_tz.utc)
                epoch = int(dt.timestamp())
            except Exception:
                epoch = int(_dt.now(_tz.utc).timestamp())
            bucket = epoch // 120
            key = f"m2|{d}|{amt_s}|{m_norm}|{bucket}"
        return _hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]

    def classify_transaction(self, merchant: str, raw_snippet: str = "", direction: str = "debit") -> str:
        m_key = self._normalize_merchant_key(merchant)
        if m_key:
            with self._lock:
                row = self._conn.execute(
                    "SELECT category FROM merchant_categories WHERE merchant_key = ?",
                    (m_key,),
                ).fetchone()
            if row and row["category"]:
                return str(row["category"])

        hay = f"{merchant} {raw_snippet}".lower()
        if (direction or "").lower() == "credit":
            if any(k in hay for k in ("salary", "payroll", "stipend", "refund", "cashback", "interest", "dividend")):
                return "Salary & Income"
        rules = (
            ("Food & Dining", ("swiggy", "zomato", "restaurant", "cafe", "coffee", "tea", "bakery", "biryani", "pizza", "kfc", "mcdonald", "dominos", "burger", "dining", "eatery", "hotel")),
            ("Groceries", ("blinkit", "zepto", "instamart", "bigbasket", "dmart", "supermarket", "grocery", "groceries", "kirana", "vegetables", "fruits", "milk", "dairy")),
            ("Transport & Fuel", ("uber", "ola", "rapido", "metro", "irctc", "rail", "fuel", "petrol", "diesel", "shell", "hpcl", "bpcl", "iocl", "fastag", "toll", "parking", "redbus", "indigo", "air india")),
            ("Bills & Utilities", ("airtel", "jio", "vodafone", "vi ", "bescom", "tneb", "electricity", "water", "gas", "broadband", "act ", "wifi", "recharge", "dth", "rent", "maintenance", "eb bill")),
            ("Shopping", ("amazon", "flipkart", "myntra", "ajio", "meesho", "nykaa", "decathlon", "croma", "reliance digital", "mall", "store")),
            ("Entertainment", ("netflix", "spotify", "prime video", "hotstar", "bookmyshow", "pvr", "inox", "cinema", "youtube", "steam", "playstation")),
            ("Health", ("apollo", "pharmeasy", "1mg", "medplus", "pharmacy", "medical", "hospital", "clinic", "doctor", "dental", "diagnostic", "lab")),
        )
        for cat, kws in rules:
            if any(k in hay for k in kws):
                return cat
        if any(k in hay for k in ("upi", "transfer", "p2p", "sent to", "paid to", "received from")):
            return "Transfers / P2P"
        return "Other"

    def record_transaction(
        self,
        *,
        direction: str,
        amount: float,
        merchant: str = "",
        category: str = "",
        payment_method: str = "UPI",
        upi_ref: str = "",
        account_last4: str = "",
        source_app: str = "",
        raw_snippet: str = "",
        timestamp: str = "",
        currency: str = "INR",
    ) -> tuple[dict, bool]:
        from datetime import datetime as _dt

        ts = (timestamp or "").strip() or _utc_now()
        try:
            dt = _dt.fromisoformat(ts.replace("Z", "+00:00"))
            month_key = dt.strftime("%Y-%m")
        except Exception:
            month_key = _dt.now().strftime("%Y-%m")
        d = "credit" if (direction or "").strip().lower() == "credit" else "debit"
        snip_l = f"{merchant} {raw_snippet}".lower()
        # Direction correction: UPI "paid you" / "received from" / "credited" phrasing is always a credit
        credit_kw = ("paid you", "sent you", "received from", "credited with", "credited by", "refund of")
        direction_corrected = False
        if d == "debit" and any(k in snip_l for k in credit_kw):
            d = "credit"
            direction_corrected = True
        # Promo / ad filter (applies to both directions)
        promo_kw = ("cashback", "pre-approved", "loan offer", "eligible for", "apply now", "win up to", "voucher", "reward points", "credit limit", "pts per", "apply & link", "still spending without rewards", "spend and get")
        if any(k in snip_l for k in promo_kw):
            return {"tx_id": "filtered-promo", "filtered": True, "reason": "promotional_or_loan_alert"}, False
        amt = round(float(amount), 2)
        if direction_corrected:
            # "paid you" app notification usually duplicates the bank SMS credit - skip if a matching credit exists within 15 min
            try:
                _ts_dt = _dt.fromisoformat(ts.replace("Z", "+00:00"))
                with self._lock:
                    _rows = self._conn.execute(
                        "SELECT * FROM transactions WHERE direction = 'credit' AND ABS(amount - ?) < 0.01",
                        (amt,),
                    ).fetchall()
                for _r in _rows:
                    try:
                        _r_dt = _dt.fromisoformat(str(_r["timestamp"]).replace("Z", "+00:00"))
                        if abs((_r_dt - _ts_dt).total_seconds()) <= 900:
                            return dict(_r), False
                    except Exception:
                        continue
            except Exception:
                pass
        merch = (merchant or "").strip()[:120]
        cat = (category or "").strip() or self.classify_transaction(merch, raw_snippet, d)
        dedupe = self._compute_tx_dedupe_hash(d, amt, upi_ref, merch, ts)
        tx_id = f"tx-{uuid.uuid4().hex[:12]}"

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM transactions WHERE dedupe_hash = ?",
                (dedupe,),
            ).fetchone()
            if existing:
                return dict(existing), False
            self._conn.execute(
                """
                INSERT INTO transactions(
                    tx_id, timestamp, month_key, direction, amount, currency,
                    merchant, category, payment_method, upi_ref, account_last4,
                    source_app, raw_snippet, dedupe_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tx_id, ts, month_key, d, amt, (currency or "INR").upper(),
                    merch, cat, (payment_method or "UPI"), (upi_ref or "").strip(),
                    (account_last4 or "").strip(), (source_app or "").strip(),
                    (raw_snippet or "").strip()[:500], dedupe,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM transactions WHERE tx_id = ?", (tx_id,)).fetchone()
        return (dict(row) if row else {"tx_id": tx_id, "dedupe_hash": dedupe}), True

    def list_transactions(
        self,
        month: str | None = None,
        direction: str | None = None,
        category: str | None = None,
        limit: int = 30,
    ) -> list[dict]:
        from datetime import datetime as _dt
        m = (month or "").strip() or _dt.now().strftime("%Y-%m")
        clauses = ["month_key = ?"]
        params = [m]
        if direction and direction.lower() in ("debit", "credit"):
            clauses.append("direction = ?")
            params.append(direction.lower())
        if category and category.lower() != "all":
            clauses.append("LOWER(category) = LOWER(?)")
            params.append(category.strip())
        params.append(max(1, min(int(limit), 200)))
        sql = f"SELECT * FROM transactions WHERE {' AND '.join(clauses)} ORDER BY timestamp DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_monthly_spend_summary(self, month: str | None = None) -> dict:
        from datetime import datetime as _dt
        m = (month or "").strip() or _dt.now().strftime("%Y-%m")
        with self._lock:
            totals = self._conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN direction='credit' THEN amount ELSE 0 END), 0.0) AS total_income,
                    COALESCE(SUM(CASE WHEN direction='debit' THEN amount ELSE 0 END), 0.0) AS total_spend,
                    COUNT(*) AS tx_count
                FROM transactions WHERE month_key = ?
                """,
                (m,),
            ).fetchone()
            by_cat = self._conn.execute(
                """
                SELECT category, ROUND(SUM(amount), 2) AS total, COUNT(*) AS count
                FROM transactions
                WHERE month_key = ? AND direction = 'debit'
                GROUP BY category
                ORDER BY total DESC
                """,
                (m,),
            ).fetchall()
            top_merch = self._conn.execute(
                """
                SELECT COALESCE(NULLIF(merchant, ''), 'Unknown') AS merchant,
                       category, ROUND(SUM(amount), 2) AS total, COUNT(*) AS count
                FROM transactions
                WHERE month_key = ? AND direction = 'debit'
                GROUP BY merchant, category
                ORDER BY total DESC
                LIMIT 8
                """,
                (m,),
            ).fetchall()
            recent = self._conn.execute(
                "SELECT * FROM transactions WHERE month_key = ? ORDER BY timestamp DESC LIMIT 15",
                (m,),
            ).fetchall()
        inc = round(float(totals["total_income"] if totals else 0.0), 2)
        spd = round(float(totals["total_spend"] if totals else 0.0), 2)
        return {
            "ok": True,
            "month": m,
            "total_income": inc,
            "total_spend": spd,
            "net_savings": round(inc - spd, 2),
            "transaction_count": int(totals["tx_count"] if totals else 0),
            "by_category": [dict(r) for r in by_cat],
            "top_merchants": [dict(r) for r in top_merch],
            "recent_transactions": [dict(r) for r in recent],
        }

    def recategorize_transaction(
        self,
        category: str,
        tx_id: str | None = None,
        merchant: str | None = None,
    ) -> dict:
        cat = (category or "").strip() or "Other"
        updated = 0
        saved_merchant = ""
        with self._lock:
            if tx_id:
                row = self._conn.execute("SELECT merchant FROM transactions WHERE tx_id = ?", (tx_id,)).fetchone()
                cur = self._conn.execute("UPDATE transactions SET category = ? WHERE tx_id = ?", (cat, tx_id))
                updated += cur.rowcount
                if not merchant and row and row["merchant"]:
                    merchant = row["merchant"]
            if merchant:
                cur2 = self._conn.execute(
                    "UPDATE transactions SET category = ? WHERE LOWER(merchant) = LOWER(?)",
                    (cat, merchant.strip()),
                )
                updated += cur2.rowcount
                m_key = self._normalize_merchant_key(merchant)
                if m_key:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO merchant_categories(merchant_key, category, updated_at) VALUES (?, ?, ?)",
                        (m_key, cat, _utc_now()),
                    )
                    saved_merchant = m_key
            self._conn.commit()
        return {"ok": True, "category": cat, "updated_rows": updated, "saved_merchant_rule": saved_merchant}



    def get_spend_summary(self, period: str = "month", month: str | None = None) -> dict:
        from datetime import datetime as _dt, timezone as _tz
        from zoneinfo import ZoneInfo as _ZI

        ist = _ZI("Asia/Kolkata")
        now_ist = _dt.now(ist)
        p = (period or "month").strip().lower()
        if p != "today":
            res = self.get_monthly_spend_summary(month=month)
            res["period"] = "month"
            return res

        target_date = now_ist.strftime("%Y-%m-%d")
        month_key = now_ist.strftime("%Y-%m")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM transactions WHERE month_key = ? ORDER BY timestamp DESC",
                (month_key,),
            ).fetchall()

        day_txs = []
        for r in rows:
            d_row = dict(r)
            ts_raw = (d_row.get("timestamp") or "").strip()
            try:
                dt = _dt.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_tz.utc)
                if dt.astimezone(ist).strftime("%Y-%m-%d") == target_date:
                    day_txs.append(d_row)
            except Exception:
                if ts_raw.startswith(target_date):
                    day_txs.append(d_row)

        total_inc = round(sum(float(x["amount"]) for x in day_txs if x["direction"] == "credit"), 2)
        total_spd = round(sum(float(x["amount"]) for x in day_txs if x["direction"] == "debit"), 2)
        cat_map: dict[str, dict] = {}
        merch_map: dict[tuple[str, str], dict] = {}
        for x in day_txs:
            if x["direction"] != "debit":
                continue
            c = x.get("category") or "Other"
            m = (x.get("merchant") or "Unknown").strip() or "Unknown"
            amt = float(x["amount"])
            ce = cat_map.setdefault(c, {"category": c, "total": 0.0, "count": 0})
            ce["total"] = round(ce["total"] + amt, 2)
            ce["count"] += 1
            me = merch_map.setdefault((m, c), {"merchant": m, "category": c, "total": 0.0, "count": 0})
            me["total"] = round(me["total"] + amt, 2)
            me["count"] += 1

        by_cat = sorted(cat_map.values(), key=lambda z: z["total"], reverse=True)
        top_merch = sorted(merch_map.values(), key=lambda z: z["total"], reverse=True)[:8]
        return {
            "ok": True,
            "period": "today",
            "date": target_date,
            "timezone": "Asia/Kolkata",
            "month": month_key,
            "total_income": total_inc,
            "total_spend": total_spd,
            "net_savings": round(total_inc - total_spd, 2),
            "transaction_count": len(day_txs),
            "by_category": by_cat,
            "top_merchants": top_merch,
            "recent_transactions": day_txs[:25],
            "transactions": day_txs,
        }

    def get_llm_provider(self) -> str:
        with self._lock:
            self._conn.execute("CREATE TABLE IF NOT EXISTS config_kv (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
            row = self._conn.execute("SELECT value FROM config_kv WHERE key = 'llm_provider'").fetchone()
            return (row["value"] if row else "gemini").strip().lower() or "gemini"

    def set_llm_provider(self, provider: str) -> str:
        norm = (provider or "gemini").strip().lower()
        if norm in ("nimotron", "nvidia_nim", "nemotron"):
            norm = "nvidia"
        if norm not in ("deepseek", "nvidia", "gemini", "on_device"):
            norm = "gemini"
        with self._lock:
            self._conn.execute("CREATE TABLE IF NOT EXISTS config_kv (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
            self._conn.execute(
                "INSERT INTO config_kv(key, value, updated_at) VALUES('llm_provider', ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (norm, _utc_now()),
            )
            self._conn.commit()
        return norm

    def get_nvidia_config(self) -> tuple[str, str]:
        with self._lock:
            self._conn.execute("CREATE TABLE IF NOT EXISTS config_kv (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
            r_key = self._conn.execute("SELECT value FROM config_kv WHERE key = 'nvidia_api_key'").fetchone()
            r_mod = self._conn.execute("SELECT value FROM config_kv WHERE key = 'nvidia_model'").fetchone()
            api_key = (r_key["value"] if r_key else "").strip() or os.getenv("NVIDIA_API_KEY", "").strip()
            model = (r_mod["value"] if r_mod else "").strip() or os.getenv("NVIDIA_MODEL", "meta/llama-3.3-70b-instruct").strip()
            return api_key, model

    def set_nvidia_config(self, api_key: str = "", model: str = "") -> None:
        now = _utc_now()
        with self._lock:
            self._conn.execute("CREATE TABLE IF NOT EXISTS config_kv (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
            if api_key.strip():
                self._conn.execute(
                    "INSERT INTO config_kv(key, value, updated_at) VALUES('nvidia_api_key', ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (api_key.strip(), now),
                )
            if model.strip():
                self._conn.execute(
                    "INSERT INTO config_kv(key, value, updated_at) VALUES('nvidia_model', ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (model.strip(), now),
                )
            self._conn.commit()

    def create_agy_job(
        self,
        job_id: str,
        project_name: str,
        repo_path: str,
        prompt: str,
        session_id: str = "default",
        conversation_id: str = "",
    ) -> dict:
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO agy_jobs(job_id, project_name, repo_path, session_id, prompt, conversation_id, status, started_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (job_id, project_name, repo_path, session_id or "default", prompt, conversation_id or "", now, now),
            )
            self._conn.commit()
        return self.get_agy_job(job_id) or {}

    def update_agy_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        conversation_id: str | None = None,
        summary: str | None = None,
        diff_stat: str | None = None,
        log_tail: str | None = None,
        error: str | None = None,
        completed: bool = False,
    ) -> dict | None:
        now = _utc_now()
        sets = ["updated_at = ?"]
        vals: list[object] = [now]
        if status is not None:
            sets.append("status = ?")
            vals.append(status)
        if conversation_id is not None:
            sets.append("conversation_id = ?")
            vals.append(conversation_id)
        if summary is not None:
            sets.append("summary = ?")
            vals.append(summary)
        if diff_stat is not None:
            sets.append("diff_stat = ?")
            vals.append(diff_stat)
        if log_tail is not None:
            sets.append("log_tail = ?")
            vals.append(log_tail)
        if error is not None:
            sets.append("error = ?")
            vals.append(error)
        if completed:
            sets.append("completed_at = ?")
            vals.append(now)
        vals.append(job_id)
        with self._lock:
            self._conn.execute(f"UPDATE agy_jobs SET {', '.join(sets)} WHERE job_id = ?", tuple(vals))
            self._conn.commit()
        return self.get_agy_job(job_id)

    def get_agy_job(self, job_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM agy_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def list_agy_jobs(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM agy_jobs ORDER BY started_at DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_running_agy_jobs(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM agy_jobs WHERE status = 'running' ORDER BY started_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_agy_project_conversation(self, project_name: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT conversation_id FROM agy_project_sessions WHERE project_name = ?",
                (project_name,),
            ).fetchone()
            return (row["conversation_id"] if row else "").strip()

    def set_agy_project_conversation(self, project_name: str, repo_path: str, conversation_id: str) -> None:
        if not conversation_id.strip():
            return
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO agy_project_sessions(project_name, repo_path, conversation_id, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(project_name) DO UPDATE SET
                    repo_path = excluded.repo_path,
                    conversation_id = excluded.conversation_id,
                    updated_at = excluded.updated_at
                """,
                (project_name, repo_path, conversation_id.strip(), now),
            )
            self._conn.commit()

    def get_agenda(self, day: str = "today", agenda_only: bool = True, include_overdue: bool = True) -> dict:
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        from zoneinfo import ZoneInfo as _ZI

        ist = _ZI("Asia/Kolkata")
        now_ist = _dt.now(ist)
        d_raw = (day or "today").strip().lower()
        if d_raw in ("today", ""):
            target_date = now_ist.date()
        elif d_raw == "tomorrow":
            target_date = (now_ist + _td(days=1)).date()
        else:
            try:
                target_date = _dt.strptime(d_raw[:10], "%Y-%m-%d").date()
            except Exception:
                target_date = now_ist.date()
        target_str = target_date.strftime("%Y-%m-%d")

        with self._lock:
            rows = self._conn.execute("SELECT * FROM plans ORDER BY event_time ASC").fetchall()

        matched = []
        overdue = []
        for r in rows:
            item = dict(r)
            ev_raw = (item.get("event_time") or "").strip()
            try:
                dt = _dt.fromisoformat(ev_raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    # plans.event_time is stored as naive IST (e.g. "2026-12-24 11:00")
                    dt = dt.replace(tzinfo=ist)
                dt_ist = dt.astimezone(ist)
            except Exception:
                continue
            if dt_ist.date() == target_date:
                if agenda_only and not is_agenda_item(item):
                    continue
                item["event_time_ist"] = dt_ist.strftime("%Y-%m-%d %H:%M IST")
                item["has_conflict"] = (item.get("status") == "conflict") or bool((item.get("conflict_with") or "").strip())
                matched.append((dt_ist.timestamp(), item))
            elif (
                include_overdue
                and target_date == now_ist.date()
                and dt_ist.date() < target_date
                and str(item.get("status") or "").strip().lower() in ("open", "pending")
                and str(item.get("source") or "").strip().lower() in AGENDA_SOURCES
                and is_agenda_item(item)
            ):
                item["event_time_ist"] = dt_ist.strftime("%Y-%m-%d %H:%M IST")
                item["has_conflict"] = (item.get("status") == "conflict") or bool((item.get("conflict_with") or "").strip())
                item["overdue"] = True
                item["overdue_days"] = (target_date - dt_ist.date()).days
                overdue.append((dt_ist.timestamp(), item))

        matched.sort(key=lambda pair: pair[0])
        overdue.sort(key=lambda pair: pair[0])
        items = [pair[1] for pair in overdue] + [pair[1] for pair in matched]
        conflicts = [it for it in items if it.get("has_conflict")]
        return {
            "ok": True,
            "status": "empty" if not items else "ok",
            "date": target_str,
            "date_ist": target_date.strftime("%Y-%m-%d (%A)"),
            "is_past_date": target_date < now_ist.date(),
            "timezone": "Asia/Kolkata",
            "source_table": "plans",
            "canonical_path": "/home/tony/bro-pi/bro_state.db",
            "as_of_ist": now_ist.isoformat(),
            "count": len(items),
            "overdue_count": len(overdue),
            "agenda_only": bool(agenda_only),
            "conflict_count": len(conflicts),
            "plans": items,
        }



    def schedule_watch_job(
        self,
        session_id: str,
        description: str,
        target_host: str = "",
        expect_state: str = "timer",
        delay_seconds: int = 20,
        poll_interval_seconds: int = 15,
        max_attempts: int = 12,
        followup_instruction: str = "",
    ) -> dict[str, Any]:
        from datetime import timedelta

        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        delay = max(1, int(delay_seconds))
        next_at = (now_dt + timedelta(seconds=delay)).isoformat()
        jid = f"watch-{uuid.uuid4().hex[:10]}"
        sid = (session_id or "default").strip() or "default"
        exp = (expect_state or "timer").strip().lower()
        if exp not in ("offline", "online", "timer"):
            exp = "timer"
        meta = {
            "watch": {
                "description": (description or "").strip()[:240],
                "target_host": (target_host or "").strip(),
                "expect_state": exp,
                "delay_seconds": delay,
                "poll_interval_seconds": max(5, int(poll_interval_seconds)),
                "max_attempts": max(1, int(max_attempts)),
                "attempts": 0,
                "followup_instruction": (followup_instruction or description or "").strip()[:500],
            }
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs(
                    job_id, session_id, target_device, command, status,
                    result_json, error, retry_count, next_run_at, created_at, updated_at
                ) VALUES (?, ?, 'pi', ?, 'watch_scheduled', ?, '', 0, ?, ?, ?)
                """,
                (
                    jid,
                    sid,
                    (description or followup_instruction or "watch job")[:300],
                    json.dumps(meta),
                    next_at,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone()
        return dict(row) if row else {"job_id": jid, "status": "watch_scheduled", "next_run_at": next_at}

    def pop_due_watch_jobs(self, now_iso: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM jobs
                WHERE status = 'watch_scheduled' AND next_run_at != '' AND next_run_at <= ?
                ORDER BY next_run_at ASC
                """,
                (now_iso,),
            ).fetchall()
            return [dict(r) for r in rows]

    def reschedule_watch_job(
        self,
        job_id: str,
        attempts: int,
        poll_interval_seconds: int,
        detail: str = "",
    ) -> dict[str, Any] | None:
        from datetime import timedelta

        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        next_at = (now_dt + timedelta(seconds=max(5, int(poll_interval_seconds)))).isoformat()
        with self._lock:
            row = self._conn.execute("SELECT result_json FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return None
            try:
                meta = json.loads(row["result_json"] or "{}")
            except Exception:
                meta = {}
            if isinstance(meta.get("watch"), dict):
                meta["watch"]["attempts"] = int(attempts)
            self._conn.execute(
                """
                UPDATE jobs
                SET retry_count = ?, next_run_at = ?, result_json = ?, error = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (int(attempts), next_at, json.dumps(meta), detail[:300], now, job_id),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return dict(updated) if updated else None



    def list_top_memories(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, key, value, category, source_agent, updated_at FROM memories ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 50)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def build_sync_bundle(self, brain_store: Any) -> dict[str, Any]:
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI

        manifest = brain_store.get_manifest()
        files_out: dict[str, dict[str, Any]] = {}
        for rel, meta in (manifest.get("files") or {}).items():
            content = brain_store.read_file(rel) or ""
            files_out[rel] = {
                "sha256": meta.get("sha256", ""),
                "updated_at": meta.get("updated_at", ""),
                "content": content,
            }
        now_ist_iso = _dt.now(_ZI("Asia/Kolkata")).isoformat()
        ag_today = self.get_agenda("today")
        ag_tmrw = self.get_agenda("tomorrow")
        all_plans = list(ag_today.get("plans") or []) + list(ag_tmrw.get("plans") or [])
        mems = self.list_top_memories(30)
        for m in mems:
            if "updated_at_ist" not in m:
                m["updated_at_ist"] = m.get("updated_at") or now_ist_iso
        snapshot = {
            "generated_at_ist": now_ist_iso,
            "synced_at_ist": now_ist_iso,
            "agenda_today": ag_today,
            "agenda_tomorrow": ag_tmrw,
            "plans": all_plans,
            "spend_today": self.get_spend_summary("today"),
            "spend_month": self.get_spend_summary("month"),
            "memories": mems,
            "file_index_summary": self.get_file_index_counts(),
        }
        return {
            "ok": True,
            "version": manifest.get("version", ""),
            "files": files_out,
            "state_snapshot": snapshot,
        }

    def merge_sync_delta(self, payload: dict[str, Any], brain_store: Any | None = None) -> dict[str, Any]:
        tx_added = 0
        tx_deduped = 0
        mem_added = 0
        notes_added = 0
        for tx in payload.get("transactions") or []:
            if not isinstance(tx, dict):
                continue
            try:
                amt = float(tx.get("amount") or 0.0)
            except Exception:
                amt = 0.0
            if amt <= 0:
                continue
            _, is_new = self.record_transaction(
                direction=str(tx.get("direction") or "debit"),
                amount=amt,
                merchant=str(tx.get("merchant") or ""),
                category=str(tx.get("category") or ""),
                payment_method=str(tx.get("payment_method") or "UPI"),
                upi_ref=str(tx.get("upi_ref") or ""),
                account_last4=str(tx.get("account_last4") or ""),
                source_app=str(tx.get("source_app") or ""),
                raw_snippet=str(tx.get("raw_snippet") or ""),
                timestamp=str(tx.get("timestamp") or ""),
                currency=str(tx.get("currency") or "INR"),
            )
            if is_new:
                tx_added += 1
            else:
                tx_deduped += 1

        for mem in payload.get("memories") or []:
            if isinstance(mem, dict) and str(mem.get("fact") or "").strip():
                k_m = str(mem.get("key") or f"delta_{abs(hash(mem['fact'])) % 1000000}").strip()
                self.upsert_memory(
                    key=k_m,
                    value=str(mem["fact"]).strip(),
                    category=str(mem.get("category") or "fact"),
                    source_agent=str(mem.get("source") or "offline_delta"),
                )
                mem_added += 1
            elif isinstance(mem, str) and mem.strip():
                self.upsert_memory(key=f"delta_{abs(hash(mem)) % 1000000}", value=mem.strip(), category="fact", source_agent="offline_delta")
                mem_added += 1

        if brain_store is not None:
            for note in payload.get("user_notes") or []:
                s = str(note or "").strip()
                if s:
                    brain_store.update_user_profile(s, append=True)
                    notes_added += 1

        return {
            "ok": True,
            "transactions_added": tx_added,
            "transactions_deduped": tx_deduped,
            "memories_added": mem_added,
            "user_notes_added": notes_added,
        }

    def create_reminder(
        self,
        title: str,
        trigger_time_ist: str = "",
        delay_seconds: int = 0,
        session_id: str = "default",
    ) -> dict[str, Any]:
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        from zoneinfo import ZoneInfo as _ZI

        ist = _ZI("Asia/Kolkata")
        now_ist = _dt.now(ist)
        if delay_seconds and int(delay_seconds) > 0:
            target_ist = now_ist + _td(seconds=int(delay_seconds))
        else:
            raw = (trigger_time_ist or "").strip()
            target_ist = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%H:%M:%S", "%H:%M"):
                try:
                    parsed = _dt.strptime(raw, fmt)
                    if fmt.startswith("%H"):
                        target_ist = now_ist.replace(hour=parsed.hour, minute=parsed.minute, second=parsed.second, microsecond=0)
                        if target_ist <= now_ist:
                            target_ist = target_ist + _td(days=1)
                    else:
                        target_ist = parsed.replace(tzinfo=ist)
                    break
                except Exception:
                    continue
            if target_ist is None and raw:
                try:
                    dt = _dt.fromisoformat(raw.replace("Z", "+00:00"))
                    target_ist = dt.replace(tzinfo=ist) if dt.tzinfo is None else dt.astimezone(ist)
                except Exception:
                    target_ist = None
            if target_ist is None:
                target_ist = now_ist + _td(minutes=5)

        trigger_utc = target_ist.astimezone(_tz.utc)
        trigger_epoch_ms = int(trigger_utc.timestamp() * 1000)
        rid = f"rem-{uuid.uuid4().hex[:10]}"
        now_utc = _utc_now()
        details = {
            "session_id": (session_id or "default").strip() or "default",
            "trigger_epoch_ms": trigger_epoch_ms,
            "trigger_time_ist": target_ist.isoformat(),
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO plans(plan_id, title, event_time, source, status, conflict_with, details_json, reminded, created_at)
                VALUES (?, ?, ?, 'bro_reminder', 'reminder_scheduled', '', ?, 0, ?)
                """,
                (rid, (title or "Reminder").strip()[:200], trigger_utc.isoformat(), json.dumps(details), now_utc),
            )
            self._conn.commit()
        return {
            "ok": True,
            "reminder_id": rid,
            "title": (title or "Reminder").strip()[:200],
            "event_time": trigger_utc.isoformat(),
            "trigger_time_ist": target_ist.isoformat(),
            "trigger_epoch_ms": trigger_epoch_ms,
            "session_id": details["session_id"],
            "status": "reminder_scheduled",
        }

    def pop_due_reminders(self, now_iso: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM plans WHERE reminded = 0 AND status = 'reminder_scheduled' AND event_time <= ?",
                (now_iso,),
            ).fetchall()
            items = [dict(r) for r in rows]
            if items:
                ids = [(r["plan_id"],) for r in items]
                self._conn.executemany(
                    "UPDATE plans SET reminded = 1, status = 'reminded' WHERE plan_id = ?",
                    ids,
                )
                self._conn.commit()
            return items



    def upsert_file_index(self, device: str, entries: list[dict[str, Any]], prune_bucket: str | None = None, full_prune: bool = False) -> dict[str, Any]:
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI

        now_ist = _dt.now(_ZI("Asia/Kolkata")).isoformat()
        dev = (device or "pi").strip().lower()
        seen_paths: set[str] = set()
        upserted = 0
        with self._lock:
            for e in entries:
                fp = str(e.get("full_path") or "").strip()
                if not fp:
                    continue
                seen_paths.add(fp)
                bkt = str(e.get("bucket") or "other").strip().lower()
                fname = str(e.get("filename") or fp.replace("\\", "/").split("/")[-1]).strip()
                ext = str(e.get("ext") or (fname.rsplit(".", 1)[-1].lower() if "." in fname else "")).strip().lower()
                sz = int(e.get("size_bytes") or 0)
                mod = float(e.get("modified_epoch") or 0.0)
                snip = str(e.get("snippet") or "")[:200]
                self._conn.execute(
                    """
                    INSERT INTO file_index(device, bucket, full_path, filename, ext, size_bytes, modified_epoch, snippet, indexed_at_ist)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device, full_path) DO UPDATE SET
                        bucket = excluded.bucket,
                        filename = excluded.filename,
                        ext = excluded.ext,
                        size_bytes = excluded.size_bytes,
                        modified_epoch = excluded.modified_epoch,
                        snippet = CASE WHEN excluded.snippet != '' THEN excluded.snippet ELSE file_index.snippet END,
                        indexed_at_ist = excluded.indexed_at_ist
                    """,
                    (dev, bkt, fp, fname, ext, sz, mod, snip, now_ist),
                )
                upserted += 1
            pruned = 0
            if full_prune and seen_paths:
                existing = self._conn.execute("SELECT full_path FROM file_index WHERE device = ?", (dev,)).fetchall()
                to_del = [(dev, r["full_path"]) for r in existing if r["full_path"] not in seen_paths]
                if to_del:
                    self._conn.executemany("DELETE FROM file_index WHERE device = ? AND full_path = ?", to_del)
                    pruned = len(to_del)
            elif prune_bucket and seen_paths:
                existing = self._conn.execute("SELECT full_path FROM file_index WHERE device = ? AND bucket = ?", (dev, prune_bucket)).fetchall()
                to_del = [(dev, r["full_path"]) for r in existing if r["full_path"] not in seen_paths]
                if to_del:
                    self._conn.executemany("DELETE FROM file_index WHERE device = ? AND full_path = ?", to_del)
                    pruned = len(to_del)
            self._conn.commit()
        return {"ok": True, "device": dev, "upserted": upserted, "pruned": pruned}

    def search_file_index(
        self,
        query: str = "",
        device: str | None = None,
        bucket: str | None = None,
        recent_only: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if device and device.strip().lower() not in ("", "all"):
            clauses.append("device = ?")
            params.append(device.strip().lower())
        if bucket and bucket.strip().lower() not in ("", "all"):
            clauses.append("bucket = ?")
            params.append(bucket.strip().lower())
        q = (query or "").strip()
        if q and not recent_only:
            clauses.append("(LOWER(filename) LIKE ? OR LOWER(full_path) LIKE ? OR LOWER(snippet) LIKE ?)")
            pat = f"%{q.lower()}%"
            params.extend([pat, pat, pat])
        params.append(max(1, min(int(limit), 50)))
        sql = f"SELECT device, bucket, full_path, filename, ext, size_bytes, modified_epoch, snippet, indexed_at_ist FROM file_index WHERE {' AND '.join(clauses)} ORDER BY modified_epoch DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_file_index_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT device, COUNT(*) AS cnt FROM file_index GROUP BY device").fetchall()
        return {str(r["device"]): int(r["cnt"]) for r in rows}

    def ingest_chat_notifications(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        import hashlib as _hl
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI

        ist = _ZI("Asia/Kolkata")
        added = 0
        deduped = 0
        with self._lock:
            for it in items:
                if not isinstance(it, dict):
                    continue
                app = str(it.get("app") or "whatsapp").strip().lower()
                sender = str(it.get("sender") or "").strip()[:120]
                conv = str(it.get("conversation_title") or "").strip()[:120]
                is_grp = 1 if (it.get("is_group") or (conv and conv != sender)) else 0
                preview = str(it.get("message_preview") or "").strip()[:600]
                if not preview:
                    continue
                epoch = float(it.get("received_epoch") or 0.0)
                if epoch <= 0:
                    epoch = _dt.now(ist).timestamp()
                elif epoch > 1e12:
                    epoch = epoch / 1000.0
                rec_ist = str(it.get("received_at_ist") or _dt.fromtimestamp(epoch, tz=ist).isoformat())
                dhash = str(it.get("dedupe_hash") or "").strip()
                if not dhash:
                    bucket_min = int(epoch // 60)
                    raw_k = f"{app}|{conv}|{sender}|{preview}|{bucket_min}"
                    dhash = _hl.sha256(raw_k.encode("utf-8")).hexdigest()[:32]
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO chat_journal(
                        dedupe_hash, app, sender, conversation_title, is_group,
                        message_preview, received_epoch, received_at_ist, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (dhash, app, sender, conv, is_grp, preview, epoch, rec_ist, str(it.get("source") or "notif_listener")),
                )
                if cur.rowcount > 0:
                    added += 1
                else:
                    deduped += 1
            self._conn.commit()
        return {"ok": True, "added": added, "deduped": deduped}

    def query_chat_journal(self, contact: str | None = None, query: str | None = None, limit: int = 15) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if contact and contact.strip():
            cpat = f"%{contact.strip().lower()}%"
            clauses.append("(LOWER(sender) LIKE ? OR LOWER(conversation_title) LIKE ?)")
            params.extend([cpat, cpat])
        if query and query.strip():
            qpat = f"%{query.strip().lower()}%"
            clauses.append("(LOWER(message_preview) LIKE ? OR LOWER(sender) LIKE ? OR LOWER(conversation_title) LIKE ?)")
            params.extend([qpat, qpat, qpat])
        params.append(max(1, min(int(limit), 50)))
        sql = f"SELECT id, app, sender, conversation_title, is_group, message_preview, received_epoch, received_at_ist, source FROM chat_journal WHERE {' AND '.join(clauses)} ORDER BY received_epoch DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def create_batch_job(
        self,
        batch_id: str,
        session_id: str,
        title: str,
        goal: str,
        items: list[dict[str, Any]],
        verify_cmd: str = "",
        workdir: str = "",
        device: str = "pi",
        log_path: str = "",
    ) -> dict[str, Any]:
        """Persist a multi-item batch job and its ordered items for background execution."""
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO batch_jobs (
                    batch_id, session_id, title, goal, verify_cmd, workdir, device,
                    status, total_items, done_items, failed_items, pid, log_path, summary,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, 0, 0, 0, ?, '', ?, ?)
                """,
                (
                    batch_id,
                    (session_id or "default").strip() or "default",
                    title[:300],
                    goal[:2000],
                    verify_cmd[:1000],
                    workdir[:500],
                    (device or "pi")[:40],
                    len(items),
                    log_path[:500],
                    now,
                    now,
                ),
            )
            for idx, item in enumerate(items, 1):
                it_title = str(item.get("title") or f"Item {idx}").strip()[:300]
                it_cmd = str(item.get("command") or "").strip()
                it_vcmd = str(item.get("verify_cmd") or "").strip()[:1000]
                self._conn.execute(
                    """
                    INSERT INTO batch_items (
                        batch_id, seq, title, command, verify_cmd, status, attempts, output_tail, error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', 0, '', '', ?)
                    """,
                    (batch_id, idx, it_title, it_cmd, it_vcmd, now),
                )
            self._conn.commit()
        return self.get_batch_job(batch_id) or {"batch_id": batch_id, "status": "running", "total_items": len(items)}

    def set_batch_job_pid(self, batch_id: str, pid: int) -> None:
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                "UPDATE batch_jobs SET pid = ?, updated_at = ? WHERE batch_id = ?",
                (int(pid), now, batch_id),
            )
            self._conn.commit()

    def update_batch_item(
        self,
        item_id: int,
        status: str,
        attempts: int,
        output_tail: str = "",
        error: str = "",
    ) -> None:
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                UPDATE batch_items
                SET status = ?, attempts = ?, output_tail = ?, error = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, int(attempts), (output_tail or "")[-4000:], (error or "")[:1000], now, int(item_id)),
            )
            self._conn.commit()

    def refresh_batch_job_counts(self, batch_id: str) -> dict[str, int]:
        now = _utc_now()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done_cnt,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS fail_cnt
                FROM batch_items WHERE batch_id = ?
                """,
                (batch_id,),
            ).fetchone()
            total = int((row["total"] if row else 0) or 0)
            done_cnt = int((row["done_cnt"] if row else 0) or 0)
            fail_cnt = int((row["fail_cnt"] if row else 0) or 0)
            self._conn.execute(
                """
                UPDATE batch_jobs
                SET total_items = ?, done_items = ?, failed_items = ?, updated_at = ?
                WHERE batch_id = ?
                """,
                (total, done_cnt, fail_cnt, now, batch_id),
            )
            self._conn.commit()
        return {"total": total, "done": done_cnt, "failed": fail_cnt}

    def finish_batch_job(self, batch_id: str, status: str, summary: str = "") -> None:
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                "UPDATE batch_jobs SET status = ?, summary = ?, updated_at = ? WHERE batch_id = ?",
                (status, (summary or "")[:4000], now, batch_id),
            )
            self._conn.commit()

    def stop_batch_job(self, batch_id: str) -> dict[str, Any] | None:
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                "UPDATE batch_jobs SET status = 'stopped', updated_at = ? WHERE batch_id = ? AND status = 'running'",
                (now, batch_id),
            )
            self._conn.commit()
        return self.get_batch_job(batch_id)

    def get_batch_job(self, batch_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._conn.execute("SELECT * FROM batch_jobs WHERE batch_id = ?", (batch_id,)).fetchone()
            if not job:
                return None
            items = self._conn.execute(
                "SELECT id, seq, title, command, verify_cmd, status, attempts, output_tail, error, updated_at FROM batch_items WHERE batch_id = ? ORDER BY seq ASC",
                (batch_id,),
            ).fetchall()
        out = dict(job)
        out["items"] = [dict(i) for i in items]
        return out

    def list_batch_jobs(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT batch_id, session_id, title, status, total_items, done_items, failed_items, pid, log_path, created_at, updated_at FROM batch_jobs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit), 30)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def enqueue_phone_alert(self, payload: dict[str, Any]) -> None:
        """Store a phone alert for delivery when /ws/phone reconnects."""
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO pending_phone_alerts (payload_json, created_at) VALUES (?, ?)",
                (json.dumps(payload, ensure_ascii=False), now),
            )
            self._conn.commit()

    def pop_pending_phone_alerts(self) -> list[dict[str, Any]]:
        """Atomically fetch and clear queued phone alerts."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, payload_json FROM pending_phone_alerts ORDER BY id ASC"
            ).fetchall()
            if not rows:
                return []
            self._conn.execute("DELETE FROM pending_phone_alerts")
            self._conn.commit()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                out.append(json.loads(r["payload_json"]))
            except Exception:
                continue
        return out


class MemoryManager:
    """3-Tier ChatGPT-style bounded context builder (`user.md` + rolling summary + last 10 turns + top 5 FTS5 facts)."""

    def __init__(self, db: BroStateDB, brain: BrainStore) -> None:
        self.db = db
        self.brain = brain

    def compress_old_turns_if_needed(self, session_id: str, keep_last: int = 10) -> str:
        sess = self.db.get_session(session_id)
        summary = str(sess.get("rolling_summary") or "").strip()
        older = self.db.get_older_messages_to_compress(session_id, keep_last=keep_last)
        if not older:
            return summary
        # Keep rolling summary bounded by folding only unseen tail snippets
        snippets = [
            f"{m['role']}: {str(m['content']).strip()[:160]}"
            for m in older[-12:]
            if str(m.get("content") or "").strip()
        ]
        folded = " | ".join(snippets)
        if folded and folded not in summary:
            merged = f"{summary}\n{folded}".strip() if summary else folded
            summary = merged[-2400:]
            self.db.update_rolling_summary(session_id, summary)
        return summary

    def build_context(self, session_id: str, query: str) -> dict[str, Any]:
        user_md = self.brain.get_user_profile().strip()
        summary = self.compress_old_turns_if_needed(session_id, keep_last=10)
        recent_turns = self.db.get_session_messages(session_id, limit=10)
        top_memories = self.db.search_memories(query, limit=5)

        memory_lines = [
            f"[MEMORY | {m.get('source_agent') or 'pi'} | {str(m.get('updated_at', ''))[:10]}] {m['key']}: {m['value']}"
            for m in top_memories
        ]
        recent_lines = [
            f"[{m.get('source_agent')} -> {m.get('target_agent')}] {m.get('role')}: {m.get('content')}"
            for m in recent_turns
        ]
        blocks = [
            f"## [USER_MD]\n{user_md}",
        ]
        if memory_lines:
            blocks.append("## Long-Term Facts\n" + "\n".join(memory_lines))
        if summary:
            blocks.append(f"## Rolling Session Summary\n{summary}")
        if recent_lines:
            blocks.append("## Last 10 Turns (Verbatim)\n" + "\n".join(recent_lines))

        return {
            "user_md": user_md,
            "rolling_summary": summary,
            "recent_turns": recent_turns,
            "memories": top_memories,
            "prompt_block": "\n\n".join(blocks),
        }
