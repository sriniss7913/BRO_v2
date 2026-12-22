"""Persistent SQLite WAL state for Bro Pi (memories, usage_ledger, FTS5 docs, notifications, PC tasks)."""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

INDEXABLE_EXTS = {".txt", ".md", ".py", ".csv", ".json"}


class PiStateDB:
    """Manages pi_state.db with WAL mode."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL UNIQUE,
                value TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'fact',
                source_agent TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cross_device_turns (
                turn_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                source_agent TEXT NOT NULL,
                target_agent TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_turns_session_created
                ON cross_device_turns(session_id, created_at);

            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                key,
                value,
                category
            );

            CREATE TABLE IF NOT EXISTS usage_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date_key TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                audio_minutes REAL NOT NULL DEFAULT 0.0,
                estimated_inr REAL NOT NULL DEFAULT 0.0,
                source TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scheduled_jobs (
                name TEXT PRIMARY KEY,
                schedule_expr TEXT NOT NULL,
                goal TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pending_pc_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task TEXT NOT NULL,
                critical INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                dispatched_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS spoken_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message TEXT NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS local_docs_fts USING fts5(
                path UNINDEXED,
                filename,
                content
            );
            """
        )
        # Migrate older usage_ledger / memories columns if missing
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(usage_ledger)").fetchall()}
        if "audio_minutes" not in cols:
            self._conn.execute("ALTER TABLE usage_ledger ADD COLUMN audio_minutes REAL NOT NULL DEFAULT 0.0")
        if "cached_tokens" not in cols:
            self._conn.execute("ALTER TABLE usage_ledger ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0")
        if "provider" not in cols:
            self._conn.execute("ALTER TABLE usage_ledger ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
        mem_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(memories)").fetchall()}
        if "category" not in mem_cols:
            self._conn.execute("ALTER TABLE memories ADD COLUMN category TEXT NOT NULL DEFAULT 'fact'")
        if "source_agent" not in mem_cols:
            self._conn.execute("ALTER TABLE memories ADD COLUMN source_agent TEXT NOT NULL DEFAULT ''")
        self._conn.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    @staticmethod
    def _today_ist() -> str:
        return datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")

    # === Memories ===

    def upsert_memory(
        self,
        key: str,
        value: str,
        updated_at: str | None = None,
        category: str = "fact",
        source_agent: str = "",
    ) -> None:
        clean_key = key.strip()
        clean_cat = (category or "fact").strip().lower()
        clean_src = (source_agent or "").strip()
        ts = updated_at or self._now()
        self._conn.execute(
            """
            INSERT INTO memories (key, value, category, source_agent, updated_at) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = CASE WHEN excluded.updated_at >= memories.updated_at THEN excluded.value ELSE memories.value END,
                category = CASE WHEN excluded.updated_at >= memories.updated_at THEN excluded.category ELSE memories.category END,
                source_agent = CASE WHEN excluded.updated_at >= memories.updated_at THEN excluded.source_agent ELSE memories.source_agent END,
                updated_at = CASE WHEN excluded.updated_at >= memories.updated_at THEN excluded.updated_at ELSE memories.updated_at END
            """,
            (clean_key, value, clean_cat, clean_src, ts),
        )
        self._conn.execute("DELETE FROM memories_fts WHERE key = ?", (clean_key,))
        self._conn.execute(
            "INSERT INTO memories_fts (key, value, category) VALUES (?, ?, ?)",
            (clean_key, value, clean_cat),
        )
        self._conn.commit()

    # === Cross-Device Turns ===

    def upsert_turns(self, turns: list[dict[str, Any]]) -> int:
        inserted = 0
        for t in turns:
            turn_id = str(t.get("turn_id", "")).strip()
            if not turn_id:
                continue
            cur = self._conn.execute(
                """
                INSERT INTO cross_device_turns (turn_id, session_id, source_agent, target_agent, role, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(turn_id) DO NOTHING
                """,
                (
                    turn_id,
                    str(t.get("session_id", "default")).strip() or "default",
                    str(t.get("source_agent", "unknown")).strip() or "unknown",
                    str(t.get("target_agent", "pi_bro")).strip() or "pi_bro",
                    str(t.get("role", "user")).strip() or "user",
                    str(t.get("content", t.get("text", ""))),
                    str(t.get("created_at") or self._now()),
                ),
            )
            inserted += cur.rowcount
        self._conn.commit()
        return inserted

    def get_recent_turns(self, session_id: str | None = None, limit: int = 20) -> list[dict[str, str]]:
        lim = max(1, min(int(limit), 100))
        if session_id:
            rows = self._conn.execute(
                """
                SELECT turn_id, session_id, source_agent, target_agent, role, content, created_at
                FROM cross_device_turns
                WHERE session_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (session_id, lim),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT turn_id, session_id, source_agent, target_agent, role, content, created_at
                FROM cross_device_turns
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def format_recent_context(self, session_id: str | None = None, limit: int = 20) -> str:
        turns = self.get_recent_turns(session_id=session_id, limit=limit)
        if not turns:
            return ""
        lines = []
        for t in turns:
            content = str(t.get("content", "")).strip()
            if not content or content == "[voice utterance]":
                continue
            speaker = "User" if t.get("role") == "user" else "Bro"
            lines.append(f"{speaker}: {content[:400]}")
        return "\n".join(lines)

    def get_recent_content_turns(self, session_id: str | None = None, limit: int = 12) -> list[dict[str, str]]:
        """Return alternating user/model text turns (skipping orphaned or placeholder turns)."""
        turns = self.get_recent_turns(session_id=session_id, limit=limit)
        cleaned: list[dict[str, str]] = []
        for t in turns:
            content = str(t.get("content", "")).strip()
            if not content or content == "[voice utterance]":
                continue
            role = "user" if t.get("role") == "user" else "model"
            if not cleaned and role == "model":
                continue
            if cleaned and cleaned[-1]["role"] == role:
                continue
            cleaned.append({"role": role, "text": content[:500]})
        if cleaned and cleaned[-1]["role"] == "user":
            cleaned.pop()
        return cleaned

    def remember_fact(self, key: str, value: str, category: str = "fact") -> dict[str, Any]:
        self.upsert_memory(key, value, category=category)
        return {"ok": True, "key": key.strip(), "value": value, "category": (category or "fact").strip().lower()}

    def recall_memory(self, query: str = "", category: str = "", limit: int = 10) -> list[dict[str, str]]:
        q = query.strip()
        cat = category.strip().lower()
        if not q:
            if cat:
                rows = self._conn.execute(
                    "SELECT key, value, category, updated_at FROM memories WHERE category = ? ORDER BY updated_at DESC LIMIT ?",
                    (cat, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT key, value, category, updated_at FROM memories ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

        tokens = [t for t in re.findall(r"[A-Za-z0-9_]+", q) if t]
        if tokens:
            fts_q = " OR ".join(f'"{t}"*' for t in tokens[:6])
            try:
                if cat:
                    rows = self._conn.execute(
                        """
                        SELECT m.key, m.value, m.category, m.updated_at
                        FROM memories_fts f
                        JOIN memories m ON m.key = f.key
                        WHERE memories_fts MATCH ? AND m.category = ?
                        ORDER BY rank LIMIT ?
                        """,
                        (fts_q, cat, limit),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """
                        SELECT m.key, m.value, m.category, m.updated_at
                        FROM memories_fts f
                        JOIN memories m ON m.key = f.key
                        WHERE memories_fts MATCH ?
                        ORDER BY rank LIMIT ?
                        """,
                        (fts_q, limit),
                    ).fetchall()
                if rows:
                    return [dict(r) for r in rows]
            except sqlite3.OperationalError:
                pass

        like = f"%{q}%"
        if cat:
            rows = self._conn.execute(
                "SELECT key, value, category, updated_at FROM memories WHERE category = ? AND (key LIKE ? OR value LIKE ?) ORDER BY updated_at DESC LIMIT ?",
                (cat, like, like, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT key, value, category, updated_at FROM memories WHERE key LIKE ? OR value LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (like, like, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def forget_memory(self, key_or_query: str) -> dict[str, Any]:
        target = key_or_query.strip()
        if not target:
            return {"ok": False, "deleted": 0, "error": "Empty key_or_query"}
        cur = self._conn.execute("DELETE FROM memories WHERE key = ?", (target,))
        if cur.rowcount > 0:
            self._conn.execute("DELETE FROM memories_fts WHERE key = ?", (target,))
            self._conn.commit()
            return {"ok": True, "deleted": cur.rowcount}
        like = f"%{target}%"
        rows = self._conn.execute("SELECT key FROM memories WHERE key LIKE ? OR value LIKE ?", (like, like)).fetchall()
        keys = [r["key"] for r in rows]
        if keys:
            self._conn.execute("DELETE FROM memories WHERE key LIKE ? OR value LIKE ?", (like, like))
            for k in keys:
                self._conn.execute("DELETE FROM memories_fts WHERE key = ?", (k,))
            self._conn.commit()
        return {"ok": True, "deleted": len(keys)}

    def list_memories(self) -> list[dict[str, str]]:
        rows = self._conn.execute(
            "SELECT key, value, category, updated_at FROM memories ORDER BY updated_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    # === Usage Ledger & Daily Budget ===

    USD_INR_RATE = float(os.getenv("USD_INR_RATE", "92.78"))

    # USD per 1M tokens: (cache_hit_input, cache_miss_input, output)
    # Verda Inference (inference.verda.com) published rates, USD per 1M tokens:
    # (cache-hit input, cache-miss input, output). Flat pricing, no peak/off-peak.
    _DEEPSEEK_PRICING = {
        "flash": {"off_peak": (0.012, 0.30, 1.20), "peak": (0.012, 0.30, 1.20)},
        "pro": {"off_peak": (0.022, 0.66, 1.98), "peak": (0.044, 1.32, 3.96)},
    }

    @staticmethod
    def _is_deepseek_peak(ts_utc: datetime | None = None) -> bool:
        t = ts_utc or datetime.now(timezone.utc)
        if t.weekday() >= 5:
            return False
        return (1 <= t.hour < 4) or (6 <= t.hour < 10)

    def _estimate_cost_inr(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        audio_minutes: float = 0.0,
    ) -> float:
        lowered = (model or "").lower()
        if "deepseek" in lowered:
            tier = "pro" if "pro" in lowered else "flash"
            window = "peak" if self._is_deepseek_peak() else "off_peak"
            hit_rate, miss_rate, out_rate = self._DEEPSEEK_PRICING[tier][window]
            hit = max(0, min(int(cached_tokens), int(input_tokens)))
            miss = max(0, int(input_tokens) - hit)
            usd = (
                (hit / 1_000_000.0) * hit_rate
                + (miss / 1_000_000.0) * miss_rate
                + (max(0, int(output_tokens)) / 1_000_000.0) * out_rate
            )
            return usd * self.USD_INR_RATE
        if "live" in lowered:
            return max(0.0, audio_minutes) * 0.45 + (max(0, input_tokens) / 1_000_000.0) * 60.0 + (
                max(0, output_tokens) / 1_000_000.0
            ) * 250.0
        if "lite" in lowered:
            return (max(0, input_tokens) / 1_000_000.0) * 8.0 + (max(0, output_tokens) / 1_000_000.0) * 30.0
        return (max(0, input_tokens) / 1_000_000.0) * 25.0 + (max(0, output_tokens) / 1_000_000.0) * 100.0

    def record_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        source: str = "",
        audio_minutes: float = 0.0,
        cached_tokens: int = 0,
        provider: str = "",
    ) -> float:
        cost = self._estimate_cost_inr(model, input_tokens, output_tokens, cached_tokens, audio_minutes)
        if not provider:
            lowered = (model or "").lower()
            provider = "deepseek" if "deepseek" in lowered else ("gemini" if "gemini" in lowered else "")
        self._conn.execute(
            """
            INSERT INTO usage_ledger
                (date_key, model, input_tokens, output_tokens, audio_minutes, estimated_inr, source, created_at, cached_tokens, provider)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self._today_ist(),
                model,
                int(input_tokens),
                int(output_tokens),
                float(audio_minutes),
                cost,
                source,
                self._now(),
                int(cached_tokens),
                provider,
            ),
        )
        self._conn.commit()
        return cost

    def get_llm_cost_brief(self, period: str = "today") -> dict[str, Any]:
        """Compact LLM cost block for embedding into spend summaries."""
        s = self.get_llm_cost_summary(period=period)
        by_provider: dict[str, dict[str, Any]] = {}
        for row in s.get("by_model") or []:
            prov = (row.get("provider") or "unknown").strip() or "unknown"
            e = by_provider.setdefault(prov, {"provider": prov, "inr": 0.0, "calls": 0})
            e["inr"] = round(e["inr"] + float(row.get("inr") or 0.0), 4)
            e["calls"] += int(row.get("calls") or 0)
        return {
            "source_table": "usage_ledger",
            "period": s.get("period"),
            "as_of_ist": s.get("as_of_ist"),
            "total_inr": s.get("total_inr"),
            "total_usd": s.get("total_usd"),
            "calls": s.get("calls"),
            "input_tokens": s.get("input_tokens"),
            "output_tokens": s.get("output_tokens"),
            "cached_tokens": s.get("cached_tokens"),
            "by_provider": sorted(by_provider.values(), key=lambda z: z["inr"], reverse=True),
        }

    def get_llm_cost_summary(self, period: str = "today") -> dict[str, Any]:
        period = (period or "today").strip().lower()
        today_ist = self._today_ist()
        if period in ("today", "day"):
            where, args, label = "date_key = ?", (today_ist,), today_ist
        elif period in ("month", "this_month", "mtd"):
            where, args, label = "substr(date_key, 1, 7) = ?", (today_ist[:7],), today_ist[:7]
        elif period in ("week", "7d"):
            start = (datetime.now(timezone(timedelta(hours=5, minutes=30))) - timedelta(days=6)).strftime("%Y-%m-%d")
            where, args, label = "date_key >= ?", (start,), f"{start}..{today_ist}"
        else:
            where, args, label = "date_key = ?", (period,), period

        rows = self._conn.execute(
            f"""
            SELECT model, provider, source,
                   SUM(input_tokens) AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(cached_tokens) AS cached_tokens,
                   SUM(estimated_inr) AS inr,
                   COUNT(*) AS calls
            FROM usage_ledger WHERE {where}
            GROUP BY model, provider, source
            ORDER BY inr DESC
            """,
            args,
        ).fetchall()
        by_model = [dict(r) for r in rows]
        total_inr = sum(float(r["inr"] or 0.0) for r in by_model)
        total_in = sum(int(r["input_tokens"] or 0) for r in by_model)
        total_out = sum(int(r["output_tokens"] or 0) for r in by_model)
        total_cached = sum(int(r["cached_tokens"] or 0) for r in by_model)
        total_calls = sum(int(r["calls"] or 0) for r in by_model)

        by_day = []
        if period in ("month", "this_month", "mtd", "week", "7d"):
            day_rows = self._conn.execute(
                f"SELECT date_key, SUM(estimated_inr) AS inr, COUNT(*) AS calls FROM usage_ledger WHERE {where} GROUP BY date_key ORDER BY date_key DESC",
                args,
            ).fetchall()
            by_day = [dict(r) for r in day_rows]

        return {
            "source_table": "usage_ledger",
            "period": label,
            "as_of_ist": datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M"),
            "total_inr": round(total_inr, 4),
            "total_usd": round(total_inr / self.USD_INR_RATE, 6) if self.USD_INR_RATE else 0.0,
            "usd_inr_rate": self.USD_INR_RATE,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cached_tokens": total_cached,
            "calls": total_calls,
            "by_model": by_model,
            "by_day": by_day,
        }

    def record_live_minutes(self, model: str, minutes: float, source: str = "pi_live") -> float:
        return self.record_usage(model, 0, 0, source=source, audio_minutes=minutes)

    def get_daily_spend_inr(self) -> float:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(estimated_inr), 0.0) AS total FROM usage_ledger WHERE date_key = ?",
            (self._today_ist(),),
        ).fetchone()
        return float(row["total"]) if row else 0.0

    # === Spoken Notifications Queue ===

    def enqueue_notification(self, message: str) -> int:
        cur = self._conn.execute(
            "INSERT INTO spoken_notifications (message, delivered, created_at) VALUES (?, 0, ?)",
            (message.strip(), self._now()),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def pop_notifications(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT id, message FROM spoken_notifications WHERE delivered = 0 ORDER BY id ASC"
        ).fetchall()
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        self._conn.execute(
            f"UPDATE spoken_notifications SET delivered = 1 WHERE id IN ({placeholders})",
            ids,
        )
        self._conn.commit()
        return [str(r["message"]) for r in rows]

    # === Local Pi/USB FTS5 Search ===

    def index_roots(self, roots: list[Path]) -> int:
        count = 0
        for root in roots:
            if not root.is_dir():
                continue
            for p in root.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in INDEXABLE_EXTS:
                    continue
                try:
                    raw = p.read_bytes()
                    if b"\x00" in raw[:1024]:
                        continue
                    text = raw.decode("utf-8", errors="ignore")[:50000]
                except OSError:
                    continue
                resolved = str(p.resolve())
                self._conn.execute("DELETE FROM local_docs_fts WHERE path = ?", (resolved,))
                self._conn.execute(
                    "INSERT INTO local_docs_fts (path, filename, content) VALUES (?, ?, ?)",
                    (resolved, p.name, text),
                )
                count += 1
        self._conn.commit()
        return count

    def search_local_docs(self, query: str, limit: int = 8) -> list[dict[str, str]]:
        tokens = re.findall(r"[A-Za-z0-9_]+", query)
        if not tokens:
            return []
        fts_q = " ".join(f'"{t}"' for t in tokens)
        rows = self._conn.execute(
            """
            SELECT path, filename, snippet(local_docs_fts, 2, '[', ']', '...', 16) AS snippet
            FROM local_docs_fts
            WHERE local_docs_fts MATCH ?
            ORDER BY bm25(local_docs_fts)
            LIMIT ?
            """,
            (fts_q, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # === Pending PC Tasks Outbox ===

    def enqueue_pc_task(self, task: str, critical: bool = True) -> int:
        cur = self._conn.execute(
            "INSERT INTO pending_pc_tasks (task, critical, status, created_at) VALUES (?, ?, 'pending', ?)",
            (task, 1 if critical else 0, self._now()),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def pop_pending_pc_tasks(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, task, critical, created_at FROM pending_pc_tasks WHERE status = 'pending' ORDER BY id ASC"
        ).fetchall()
        tasks = [dict(r) for r in rows]
        if tasks:
            ids = [t["id"] for t in tasks]
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                f"UPDATE pending_pc_tasks SET status = 'dispatched', dispatched_at = ? WHERE id IN ({placeholders})",
                [self._now(), *ids],
            )
            self._conn.commit()
        return tasks

    # === Scheduled Jobs ===

    def save_scheduled_job(self, name: str, schedule_expr: str, goal: str) -> None:
        self._conn.execute(
            """
            INSERT INTO scheduled_jobs (name, schedule_expr, goal, enabled, created_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(name) DO UPDATE SET
                schedule_expr = excluded.schedule_expr,
                goal = excluded.goal,
                enabled = 1
            """,
            (name, schedule_expr, goal, self._now()),
        )
        self._conn.commit()

    def list_scheduled_jobs(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM scheduled_jobs ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]

    def remove_scheduled_job(self, name: str) -> None:
        self._conn.execute("DELETE FROM scheduled_jobs WHERE name = ?", (name,))
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()
