"""Hermes-style bounded Markdown memory and SQLite WAL FTS5 session search."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from config import JarvisConfig


MemoryTarget = Literal["user", "memory"]


class MemoryEngine:
    """Manages bounded Markdown memories and full-text searchable session logs."""

    def __init__(self, config: JarvisConfig) -> None:
        self.config = config
        self.user_md_path = config.memories_dir / "USER.md"
        self.memory_md_path = config.memories_dir / "MEMORY.md"
        self.db_path = config.db_path
        self._ensure_markdown_files()
        self._conn = self._init_db()

    def _ensure_markdown_files(self) -> None:
        self.config.memories_dir.mkdir(parents=True, exist_ok=True)
        if not self.user_md_path.exists():
            self.user_md_path.write_text("# User Profile & Preferences\n\n", encoding="utf-8")
        if not self.memory_md_path.exists():
            self.memory_md_path.write_text("# Long-Term Memory\n\n", encoding="utf-8")

    def _init_db(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                content,
                session_id UNINDEXED,
                role UNINDEXED,
                content='messages',
                content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                INSERT INTO messages_fts(rowid, content, session_id, role)
                VALUES (new.id, new.content, new.session_id, new.role);
            END;

            CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, content, session_id, role)
                VALUES ('delete', old.id, old.content, old.session_id, old.role);
            END;

            CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, content, session_id, role)
                VALUES ('delete', old.id, old.content, old.session_id, old.role);
                INSERT INTO messages_fts(rowid, content, session_id, role)
                VALUES (new.id, new.content, new.session_id, new.role);
            END;

            CREATE TABLE IF NOT EXISTS file_artifacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                full_path TEXT NOT NULL UNIQUE,
                file_type TEXT NOT NULL,
                action TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                timestamp TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS task_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                goal TEXT NOT NULL,
                status TEXT NOT NULL,
                plan_json TEXT NOT NULL DEFAULT '[]',
                steps_json TEXT NOT NULL DEFAULT '[]',
                result_summary TEXT NOT NULL DEFAULT '',
                estimated_inr REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS skills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                trigger_description TEXT NOT NULL,
                steps_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS local_docs_fts USING fts5(
                path UNINDEXED,
                filename,
                content
            );

            CREATE TABLE IF NOT EXISTS usage_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date_key TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_inr REAL NOT NULL DEFAULT 0.0,
                source TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scheduled_jobs (
                name TEXT PRIMARY KEY,
                schedule_expr TEXT NOT NULL,
                goal TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                consecutive_errors INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            """
        )
        conn.commit()
        return conn

    def _target_info(self, target: MemoryTarget) -> tuple[Path, int]:
        if target == "user":
            return self.user_md_path, self.config.max_user_memory_chars
        return self.memory_md_path, self.config.max_memory_chars

    def read_user_memory(self) -> str:
        """Read bounded USER.md contents."""
        return self.user_md_path.read_text(encoding="utf-8")

    def read_long_term_memory(self) -> str:
        """Read bounded MEMORY.md contents."""
        return self.memory_md_path.read_text(encoding="utf-8")

    def get_memory_context(self) -> str:
        """Return combined bounded memory block, preferring synced tonypi brain/."""
        brain_dir = Path(__file__).resolve().parent / "brain"
        synced_user = brain_dir / "user.md"
        synced_snap = brain_dir / "state_snapshot.json"
        if synced_user.exists():
            parts = [synced_user.read_text(encoding="utf-8").strip()]
            if synced_snap.exists():
                try:
                    snap = json.loads(synced_snap.read_text(encoding="utf-8"))
                    mems = snap.get("memories") or []
                    if mems:
                        mem_lines = [f"- {m.get('content', '')}" for m in mems[:8] if m.get("content")]
                        if mem_lines:
                            parts.append("### Synced Long-Term Memories (tonypi)\n" + "\n".join(mem_lines))
                except Exception:
                    pass
            return "\n\n".join(p for p in parts if p).strip()

        user_txt = self.read_user_memory().strip()
        mem_txt = self.read_long_term_memory().strip()
        return f"{user_txt}\n\n{mem_txt}".strip()

    def _bound_content(self, content: str, max_chars: int) -> str:
        """Keep Markdown content within max_chars by dropping oldest bullet lines."""
        if len(content) <= max_chars:
            return content

        lines = content.splitlines()
        header_lines: list[str] = []
        body_lines: list[str] = []
        in_header = True
        for line in lines:
            if in_header and (line.startswith("#") or not line.strip()):
                header_lines.append(line)
            else:
                in_header = False
                body_lines.append(line)

        # Drop oldest body lines until total length fits
        while body_lines:
            candidate = "\n".join(header_lines + body_lines).rstrip() + "\n"
            if len(candidate) <= max_chars:
                return candidate
            body_lines.pop(0)

        # Fallback hard trim if header itself is huge
        return content[-max_chars:]

    def append_memory(self, target: MemoryTarget, entry: str) -> str:
        """Append a bullet entry to USER.md or MEMORY.md while enforcing bounds."""
        path, max_chars = self._target_info(target)
        clean = entry.strip()
        if not clean:
            return path.read_text(encoding="utf-8")
        if not clean.startswith("- "):
            clean = f"- {clean}"

        existing = path.read_text(encoding="utf-8").rstrip()
        updated = f"{existing}\n{clean}\n"
        bounded = self._bound_content(updated, max_chars)
        path.write_text(bounded, encoding="utf-8")
        return bounded

    def replace_memory(self, target: MemoryTarget, content: str) -> str:
        """Replace USER.md or MEMORY.md content while enforcing bounds."""
        path, max_chars = self._target_info(target)
        bounded = self._bound_content(content.rstrip() + "\n", max_chars)
        path.write_text(bounded, encoding="utf-8")
        return bounded

    # === SQLite WAL FTS5 Session Logging & Search ===

    def log_message(self, session_id: str, role: str, content: str) -> int:
        """Persist a conversation message and index it in FTS5."""
        now = datetime.now(timezone.utc).isoformat()
        cur = self._conn.execute(
            "INSERT INTO messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (session_id, role, content, now),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def get_recent_messages(self, session_id: str, limit: int = 20) -> list[dict[str, str]]:
        """Retrieve recent messages for a session in chronological order."""
        rows = self._conn.execute(
            """
            SELECT role, content, created_at
            FROM messages
            WHERE session_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (session_id, limit),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    @staticmethod
    def _sanitize_fts_query(query: str) -> str:
        tokens = re.findall(r"[A-Za-z0-9_]+", query)
        if not tokens:
            return ""
        return " ".join(f'"{tok}"' for tok in tokens)

    def search_sessions(self, query: str, limit: int = 5) -> list[dict[str, str]]:
        """Search past conversation messages using SQLite FTS5."""
        fts_query = self._sanitize_fts_query(query)
        if not fts_query:
            return []
        rows = self._conn.execute(
            """
            SELECT m.session_id, m.role, m.content, m.created_at,
                   bm25(messages_fts) AS rank
            FROM messages_fts
            JOIN messages m ON m.id = messages_fts.rowid
            WHERE messages_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_query, limit),
        ).fetchall()
        return [
            {
                "session_id": r["session_id"],
                "role": r["role"],
                "content": r["content"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # === Persistent File Artifact Registry ===

    def record_file_artifact(
        self,
        full_path: str | Path,
        action: str,
        summary: str = "",
    ) -> dict[str, str]:
        """Insert or update a file artifact record in state.db."""
        resolved = Path(full_path).expanduser().resolve()
        filename = resolved.name
        file_type = resolved.suffix.lstrip(".").lower()
        now = datetime.now(timezone.utc).isoformat()
        clean_summary = summary.strip()

        self._conn.execute(
            """
            INSERT INTO file_artifacts (filename, full_path, file_type, action, summary, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(full_path) DO UPDATE SET
                filename = excluded.filename,
                file_type = excluded.file_type,
                action = excluded.action,
                summary = CASE
                    WHEN excluded.summary != '' THEN excluded.summary
                    ELSE file_artifacts.summary
                END,
                timestamp = excluded.timestamp
            """,
            (filename, str(resolved), file_type, action.strip(), clean_summary, now),
        )
        self._conn.commit()
        return {
            "filename": filename,
            "full_path": str(resolved),
            "file_type": file_type,
            "action": action.strip(),
            "summary": clean_summary,
            "timestamp": now,
        }

    def get_recent_file_artifacts(self, limit: int = 15) -> list[dict[str, str]]:
        """Return the most recently created, modified, or opened file artifacts."""
        rows = self._conn.execute(
            """
            SELECT id, filename, full_path, file_type, action, summary, timestamp
            FROM file_artifacts
            ORDER BY timestamp DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "filename": r["filename"],
                "full_path": r["full_path"],
                "file_type": r["file_type"],
                "action": r["action"],
                "summary": r["summary"],
                "timestamp": r["timestamp"],
            }
            for r in rows
        ]

    def search_file_artifacts(self, query: str = "", limit: int = 15) -> list[dict[str, str]]:
        """Search file artifacts by filename, extension/type alias, path, or summary."""
        cleaned = query.strip().lower()
        if not cleaned:
            return self.get_recent_file_artifacts(limit=limit)

        alias_map: dict[str, tuple[str, ...]] = {
            "excel": ("xlsx", "xls", "xlsm", "csv"),
            "spreadsheet": ("xlsx", "xls", "xlsm", "csv"),
            "word": ("docx", "doc"),
            "powerpoint": ("pptx", "ppt"),
            "presentation": ("pptx", "ppt"),
            "python": ("py",),
        }
        terms: list[str] = [cleaned]
        for key, exts in alias_map.items():
            if key in cleaned:
                terms.extend(exts)

        clauses: list[str] = []
        params: list[object] = []
        for term in dict.fromkeys(terms):
            like = f"%{term}%"
            clauses.append(
                "(LOWER(filename) LIKE ? OR LOWER(file_type) LIKE ? "
                "OR LOWER(full_path) LIKE ? OR LOWER(summary) LIKE ?)"
            )
            params.extend([like, like, like, like])

        where_sql = " OR ".join(clauses)
        params.append(limit)
        rows = self._conn.execute(
            f"""
            SELECT id, filename, full_path, file_type, action, summary, timestamp
            FROM file_artifacts
            WHERE {where_sql}
            ORDER BY timestamp DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "filename": r["filename"],
                "full_path": r["full_path"],
                "file_type": r["file_type"],
                "action": r["action"],
                "summary": r["summary"],
                "timestamp": r["timestamp"],
            }
            for r in rows
        ]

    def get_recent_files_prompt(self, limit: int = 15) -> str:
        """Format recent file artifacts for injection into the startup system prompt."""
        recent = self.get_recent_file_artifacts(limit=limit)
        if not recent:
            return "No recent files recorded yet."
        lines = ["Recent Files Created/Opened by Jarvis:"]
        for item in recent:
            lines.append(
                f"- {item['filename']} ({item['action']}) -> `{item['full_path']}`"
            )
        return "\n".join(lines)

    def create_task_run(self, goal: str, plan_json: str = "[]") -> int:
        """Insert a new autonomous task run record and return its row id."""
        now = datetime.now(timezone.utc).isoformat()
        cur = self._conn.execute(
            """
            INSERT INTO task_runs (goal, status, plan_json, steps_json, result_summary, estimated_inr, created_at, updated_at)
            VALUES (?, 'running', ?, '[]', '', 0.0, ?, ?)
            """,
            (goal, plan_json, now, now),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def update_task_run(
        self,
        run_id: int,
        status: str,
        steps_json: str,
        result_summary: str,
        estimated_inr: float = 0.0,
        plan_json: str | None = None,
    ) -> None:
        """Update an existing autonomous task run record."""
        now = datetime.now(timezone.utc).isoformat()
        if plan_json is not None:
            self._conn.execute(
                """
                UPDATE task_runs
                SET status = ?, plan_json = ?, steps_json = ?, result_summary = ?, estimated_inr = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, plan_json, steps_json, result_summary, estimated_inr, now, run_id),
            )
        else:
            self._conn.execute(
                """
                UPDATE task_runs
                SET status = ?, steps_json = ?, result_summary = ?, estimated_inr = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, steps_json, result_summary, estimated_inr, now, run_id),
            )
        self._conn.commit()

    def get_recent_task_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return recent autonomous task runs."""
        rows = self._conn.execute(
            "SELECT * FROM task_runs ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        """Close the SQLite connection."""
        self._conn.close()
