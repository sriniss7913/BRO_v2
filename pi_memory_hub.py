"""Unified SSD-backed Memory & Multilingual Skill Hub for Pi, PC, and Phone."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


DEFAULT_UPS_SKILL: dict[str, Any] = {
    "name": "ups_control",
    "description": "Trigger the Raspberry Pi GPIO servo script (/home/tony/ups_on.py) to press/toggle the UPS button.",
    "command": "sudo -n python3 /home/tony/ups_on.py",
    "device": "pi",
    "triggers": [
        "turn on ups",
        "turn off ups",
        "ups on",
        "ups off",
        "switch on ups",
        "switch off ups",
        "ups podu",
        "ups on pannu",
        "ups off pannu",
        "ups_on.py",
        "ups button",
        "யுபிஎஸ் ஆன்",
        "யுபிஎஸ் ஆஃப்",
        "யுபிஎஸ் போடு",
        "யுபிஎஸ் பட்டன்",
        "யுபிஎஸ்",
    ],
}

_FACT_RE = re.compile(
    r"(?:remember(?:\s+that)?|my name is|i live in|i prefer|always use|என் பெயர்|நினைவு வெச்சுக்கோ|நினைவில் வை)\s+(.+)",
    re.IGNORECASE,
)


class PiMemoryHub:
    """
    Single source of truth for cross-device memory & procedural skills on Raspberry Pi SSD.

    Strictly accessed locally via SQLite WAL; Windows PC and Android Phone access it
    exclusively via authenticated HTTP endpoints (/memory/context, /memory/turn, /skills/*).
    """

    def __init__(self, memory_dir: Path, fallback_dir: Path | None = None) -> None:
        self.memory_dir = self._ensure_dir(memory_dir, fallback_dir)
        self.db_path = self.memory_dir / "shared_state.db"
        self.memory_md_path = self.memory_dir / "MEMORY.md"
        self.skills_json_path = self.memory_dir / "skills.json"
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_storage()

    @staticmethod
    def _ensure_dir(primary: Path, fallback: Path | None) -> Path:
        try:
            primary.mkdir(parents=True, exist_ok=True)
            probe = primary / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return primary
        except OSError:
            fb = fallback or (Path.cwd() / "bro-memory")
            fb.mkdir(parents=True, exist_ok=True)
            return fb

    def _init_storage(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS shared_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device TEXT NOT NULL,
                    user_text TEXT NOT NULL,
                    assistant_text TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_shared_turns_created
                    ON shared_turns(created_at DESC);

                CREATE TABLE IF NOT EXISTS shared_facts (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    source_device TEXT NOT NULL DEFAULT 'pi',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS shared_skills (
                    name TEXT PRIMARY KEY,
                    description TEXT NOT NULL,
                    command TEXT NOT NULL,
                    device TEXT NOT NULL DEFAULT 'pi',
                    triggers_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

        if not self.memory_md_path.exists():
            self.memory_md_path.write_text(
                "# Bro Unified Memory (Pi SSD)\n\n"
                "- Primary Pi UPS servo script: `/home/tony/ups_on.py` (run with `sudo -n python3 /home/tony/ups_on.py`).\n",
                encoding="utf-8",
            )
        self._seed_default_skills()

    def _seed_default_skills(self) -> None:
        self.save_skill(
            name=DEFAULT_UPS_SKILL["name"],
            description=DEFAULT_UPS_SKILL["description"],
            command=DEFAULT_UPS_SKILL["command"],
            device=DEFAULT_UPS_SKILL["device"],
            triggers=DEFAULT_UPS_SKILL["triggers"],
        )

    def save_skill(
        self,
        name: str,
        description: str,
        command: str,
        device: str = "pi",
        triggers: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name or not command.strip():
            return {"ok": False, "error": "Skill name and command are required."}
        trig_list = [str(t).strip() for t in (triggers or []) if str(t).strip()]
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO shared_skills(name, description, command, device, triggers_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    description = excluded.description,
                    command = excluded.command,
                    device = excluded.device,
                    triggers_json = excluded.triggers_json,
                    updated_at = excluded.updated_at
                """,
                (clean_name, description.strip(), command.strip(), device.strip() or "pi", json.dumps(trig_list, ensure_ascii=False), now),
            )
            self._conn.commit()
            rows = self._conn.execute(
                "SELECT name, description, command, device, triggers_json, updated_at FROM shared_skills ORDER BY name"
            ).fetchall()
        skills_dump = [
            {
                "name": r["name"],
                "description": r["description"],
                "command": r["command"],
                "device": r["device"],
                "triggers": json.loads(r["triggers_json"] or "[]"),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
        self.skills_json_path.write_text(json.dumps(skills_dump, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"ok": True, "skill": clean_name, "count": len(skills_dump)}

    def match_skills(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, description, command, device, triggers_json FROM shared_skills"
            ).fetchall()
        scored: list[tuple[int, dict[str, Any]]] = []
        q_tokens = {tok for tok in re.findall(r"[\w\u0B80-\u0BFF]+", q) if len(tok) >= 2}
        for r in rows:
            triggers = json.loads(r["triggers_json"] or "[]")
            score = 0
            for trig in triggers:
                t_low = str(trig).lower()
                if t_low and t_low in q:
                    score += 10 + len(t_low)
                else:
                    t_tokens = {tok for tok in re.findall(r"[\w\u0B80-\u0BFF]+", t_low) if len(tok) >= 2}
                    overlap = len(q_tokens & t_tokens)
                    if overlap:
                        score += overlap * 3
            if q and r["name"].lower() in q:
                score += 8
            if any(str(trig).strip().lower() in ("always", "always_on", "always-on") for trig in triggers):
                score = max(score, 1000)
            if score > 0 or not q:
                scored.append(
                    (
                        score,
                        {
                            "name": r["name"],
                            "description": r["description"],
                            "command": r["command"],
                            "device": r["device"],
                            "triggers": triggers,
                            "score": score,
                        },
                    )
                )
        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[: max(1, limit)]]

    def save_fact(self, key: str, value: str, source_device: str = "pi") -> None:
        clean_key = key.strip()
        clean_val = value.strip()
        if not clean_key or not clean_val:
            return
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO shared_facts(key, value, source_device, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    source_device = excluded.source_device,
                    updated_at = excluded.updated_at
                """,
                (clean_key, clean_val, source_device, now),
            )
            self._conn.commit()
        existing = self.memory_md_path.read_text(encoding="utf-8") if self.memory_md_path.exists() else ""
        line = f"- [{source_device}] {clean_key}: {clean_val}"
        if clean_val not in existing:
            with self.memory_md_path.open("a", encoding="utf-8") as f:
                f.write(("\n" if existing and not existing.endswith("\n") else "") + line + "\n")

    def record_turn(
        self,
        device: str,
        user_text: str,
        assistant_text: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        u = (user_text or "").strip()
        a = (assistant_text or "").strip()
        dev = (device or "pi").strip().lower()
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO shared_turns(device, user_text, assistant_text, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (dev, u, a, json.dumps(metadata or {}, ensure_ascii=False), now),
            )
            self._conn.commit()
            row_id = int(cur.lastrowid or 0)

        m = _FACT_RE.search(u)
        if m:
            fact_val = m.group(1).strip()[:240]
            if fact_val:
                self.save_fact(f"user_note_{row_id}", fact_val, source_device=dev)
        return {"ok": True, "id": row_id, "device": dev}

    def get_context(self, device: str = "pi", query: str = "", limit: int = 16) -> dict[str, Any]:
        memory_md = self.memory_md_path.read_text(encoding="utf-8") if self.memory_md_path.exists() else ""
        if len(memory_md) > 3500:
            memory_md = memory_md[-3500:]
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT device, user_text, assistant_text, created_at
                FROM shared_turns
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, min(limit, 50)),),
            ).fetchall()
        turns = [
            {
                "device": r["device"],
                "user_text": r["user_text"],
                "assistant_text": r["assistant_text"],
                "created_at": r["created_at"],
            }
            for r in reversed(rows)
        ]
        skills = self.match_skills(query, limit=5) if query.strip() else self.match_skills("", limit=5)
        return {
            "ok": True,
            "device": device,
            "memory_md": memory_md.strip(),
            "recent_turns": turns,
            "matched_skills": skills,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()
