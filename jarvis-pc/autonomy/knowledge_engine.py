"""Procedural skills library (skills table) and local workspace FTS5 document search."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import JarvisConfig
from memory_engine import MemoryEngine
from safety import SafetyError

INDEXABLE_EXTENSIONS = {".txt", ".md", ".py", ".csv", ".json"}
SKIP_DIRS = {".venv", "node_modules", ".git", "__pycache__", ".pytest_cache", "logs", "backups"}
MAX_DOC_CHARS = 50_000


class KnowledgeEngine:
    """Manages reusable procedural skills and local workspace FTS5 document search."""

    def __init__(self, config: JarvisConfig, memory: MemoryEngine) -> None:
        self.config = config
        self.memory = memory

    # === Procedural Skills Library (state.db skills table) ===

    def save_skill(
        self,
        name: str,
        trigger_description: str,
        steps_json: str,
    ) -> dict[str, Any]:
        """Save or update a reusable procedural skill in state.db."""
        clean_name = name.strip()
        if not clean_name:
            return {"ok": False, "error": "Skill name cannot be empty."}
        # Validate JSON if string
        try:
            parsed = json.loads(steps_json)
            normalized_steps = json.dumps(parsed, ensure_ascii=False)
        except json.JSONDecodeError:
            normalized_steps = json.dumps([steps_json], ensure_ascii=False)

        now = datetime.now(timezone.utc).isoformat()
        self.memory._conn.execute(
            """
            INSERT INTO skills (name, trigger_description, steps_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                trigger_description = excluded.trigger_description,
                steps_json = excluded.steps_json,
                updated_at = excluded.updated_at
            """,
            (clean_name, trigger_description.strip(), normalized_steps, now, now),
        )
        self.memory._conn.commit()
        return {"ok": True, "name": clean_name, "trigger_description": trigger_description.strip()}

    def find_skill(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Find matching procedural skills by name or trigger description."""
        like = f"%{query.strip().lower()}%"
        rows = self.memory._conn.execute(
            """
            SELECT name, trigger_description, steps_json, updated_at
            FROM skills
            WHERE LOWER(name) LIKE ? OR LOWER(trigger_description) LIKE ?
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (like, like, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_skills(self, limit: int = 25) -> list[dict[str, Any]]:
        """List saved procedural skills."""
        rows = self.memory._conn.execute(
            "SELECT name, trigger_description, steps_json, updated_at FROM skills ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # === Local Document Search (SQLite FTS5 local_docs_fts) ===

    def index_workspace(self, path: str | Path | None = None) -> dict[str, Any]:
        """Index .txt, .md, .py, .csv, .json files inside ALLOWED_WORKSPACES into local_docs_fts."""
        roots = [Path(path).expanduser().resolve()] if path else list(self.config.allowed_workspaces)
        for r in roots:
            if not self.config.is_path_in_workspace(r):
                raise SafetyError(f"Index path outside ALLOWED_WORKSPACES: {r}")

        indexed = 0
        for root in roots:
            if not root.is_dir():
                continue
            for file_path in root.rglob("*"):
                if any(part in SKIP_DIRS for part in file_path.relative_to(root).parts):
                    continue
                if not file_path.is_file() or file_path.suffix.lower() not in INDEXABLE_EXTENSIONS:
                    continue
                try:
                    raw_bytes = file_path.read_bytes()
                    if b"\x00" in raw_bytes[:1024]:
                        continue  # skip binary files
                    text = raw_bytes.decode("utf-8", errors="ignore")[:MAX_DOC_CHARS]
                except OSError:
                    continue

                resolved_str = str(file_path.resolve())
                self.memory._conn.execute(
                    "DELETE FROM local_docs_fts WHERE path = ?",
                    (resolved_str,),
                )
                self.memory._conn.execute(
                    "INSERT INTO local_docs_fts (path, filename, content) VALUES (?, ?, ?)",
                    (resolved_str, file_path.name, text),
                )
                indexed += 1

        self.memory._conn.commit()
        return {"ok": True, "indexed_files": indexed}

    def search_local_docs(self, query: str, limit: int = 8) -> list[dict[str, str]]:
        """Search indexed local workspace documents via FTS5."""
        tokens = re.findall(r"[A-Za-z0-9_]+", query)
        if not tokens:
            return []
        fts_query = " ".join(f'"{t}"' for t in tokens)
        rows = self.memory._conn.execute(
            """
            SELECT path, filename, snippet(local_docs_fts, 2, '[', ']', '...', 16) AS snippet
            FROM local_docs_fts
            WHERE local_docs_fts MATCH ?
            ORDER BY bm25(local_docs_fts)
            LIMIT ?
            """,
            (fts_query, limit),
        ).fetchall()
        return [
            {
                "path": r["path"],
                "filename": r["filename"],
                "snippet": r["snippet"],
            }
            for r in rows
        ]
