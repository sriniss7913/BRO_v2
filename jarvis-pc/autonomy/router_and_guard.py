"""Model routing, daily INR budget cap, consecutive-error circuit breaker, and JSONL audit trail."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from config import JarvisConfig
from memory_engine import MemoryEngine

logger = logging.getLogger(__name__)

TaskComplexity = Literal["fast", "reasoning", "live"]


class AuditLogger:
    """Writes structured JSONL audit events to data/logs/autonomy_audit.jsonl."""

    def __init__(self, audit_file: Path) -> None:
        self.audit_file = audit_file
        self.audit_file.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def log_event(self, event_type: str, details: dict[str, Any]) -> None:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": event_type,
            **details,
        }
        line = json.dumps(entry, ensure_ascii=False, default=str)
        with self._lock:
            with self.audit_file.open("a", encoding="utf-8") as f:
                f.write(line + "\n")


class ModelRouter:
    """Routes tasks between GEMINI_FAST_MODEL and GEMINI_REASONING_MODEL."""

    def __init__(self, config: JarvisConfig) -> None:
        self.config = config

    def select_model(
        self,
        complexity: TaskComplexity = "fast",
        failed_previously: bool = False,
        budget_exceeded: bool = False,
    ) -> str:
        """Select the appropriate Gemini model ID."""
        if budget_exceeded:
            return self.config.gemini_fast_model
        if failed_previously or complexity == "reasoning":
            return self.config.gemini_reasoning_model
        if complexity == "live":
            return self.config.gemini_live_model
        return self.config.gemini_fast_model


class BudgetAndCircuitBreaker:
    """Persistent daily INR spend tracker and job consecutive-error circuit breaker."""

    # Approximate blended INR rates per 1M tokens
    _RATES_INR_PER_1M: dict[str, tuple[float, float]] = {
        "fast": (8.0, 30.0),
        "reasoning": (25.0, 100.0),
        "live": (60.0, 250.0),
    }

    def __init__(self, config: JarvisConfig, memory: MemoryEngine, audit: AuditLogger) -> None:
        self.config = config
        self.memory = memory
        self.audit = audit

    @staticmethod
    def _today_key() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def estimate_cost_inr(self, model: str, input_tokens: int, output_tokens: int) -> float:
        lowered = model.lower()
        if "live" in lowered:
            in_rate, out_rate = self._RATES_INR_PER_1M["live"]
        elif "lite" in lowered:
            in_rate, out_rate = self._RATES_INR_PER_1M["fast"]
        else:
            in_rate, out_rate = self._RATES_INR_PER_1M["reasoning"]
        return (max(0, input_tokens) / 1_000_000.0) * in_rate + (
            max(0, output_tokens) / 1_000_000.0
        ) * out_rate

    def record_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        source: str = "",
        cost_override_inr: float | None = None,
    ) -> float:
        """Persist token usage and estimated INR cost into usage_ledger."""
        cost = (
            float(cost_override_inr)
            if cost_override_inr is not None
            else self.estimate_cost_inr(model, input_tokens, output_tokens)
        )
        now = datetime.now(timezone.utc).isoformat()
        date_key = self._today_key()
        self.memory._conn.execute(
            """
            INSERT INTO usage_ledger (date_key, model, input_tokens, output_tokens, estimated_inr, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (date_key, model, int(input_tokens), int(output_tokens), cost, source, now),
        )
        self.memory._conn.commit()
        return cost

    def get_daily_spend_inr(self, date_key: str | None = None) -> float:
        key = date_key or self._today_key()
        row = self.memory._conn.execute(
            "SELECT COALESCE(SUM(estimated_inr), 0.0) AS total FROM usage_ledger WHERE date_key = ?",
            (key,),
        ).fetchone()
        return float(row["total"]) if row else 0.0

    def is_budget_exceeded(self) -> bool:
        return self.get_daily_spend_inr() >= self.config.daily_budget_inr

    def get_budget_status(self) -> dict[str, Any]:
        spend = self.get_daily_spend_inr()
        exceeded = spend >= self.config.daily_budget_inr
        return {
            "date": self._today_key(),
            "daily_spend_inr": round(spend, 4),
            "daily_budget_inr": self.config.daily_budget_inr,
            "exceeded": exceeded,
            "remaining_inr": round(max(0.0, self.config.daily_budget_inr - spend), 4),
        }

    def record_job_result(self, job_name: str, success: bool) -> dict[str, Any]:
        """Track consecutive job failures and auto-pause on MAX_CONSECUTIVE_ERRORS."""
        row = self.memory._conn.execute(
            "SELECT consecutive_errors, enabled FROM scheduled_jobs WHERE name = ?",
            (job_name,),
        ).fetchone()
        if row is None:
            return {"job_name": job_name, "paused": False, "consecutive_errors": 0}

        if success:
            self.memory._conn.execute(
                "UPDATE scheduled_jobs SET consecutive_errors = 0 WHERE name = ?",
                (job_name,),
            )
            self.memory._conn.commit()
            return {"job_name": job_name, "paused": False, "consecutive_errors": 0}

        errors = int(row["consecutive_errors"]) + 1
        paused = errors >= self.config.max_consecutive_errors
        new_enabled = 0 if paused else int(row["enabled"])
        self.memory._conn.execute(
            "UPDATE scheduled_jobs SET consecutive_errors = ?, enabled = ? WHERE name = ?",
            (errors, new_enabled, job_name),
        )
        self.memory._conn.commit()
        if paused:
            logger.error(
                "Circuit breaker auto-paused job %r after %d consecutive errors",
                job_name,
                errors,
            )
            self.audit.log_event(
                "circuit_breaker_pause",
                {"job_name": job_name, "consecutive_errors": errors},
            )
        return {"job_name": job_name, "paused": paused, "consecutive_errors": errors}
