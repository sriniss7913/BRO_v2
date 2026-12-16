"""Proactive APScheduler background jobs and watchdog folder watcher."""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from autonomy.router_and_guard import AuditLogger, BudgetAndCircuitBreaker
from config import JarvisConfig
from memory_engine import MemoryEngine
from safety import SafetyError

logger = logging.getLogger(__name__)

GoalRunner = Callable[[str], Coroutine[Any, Any, dict[str, Any]]]


class _PatternWatchHandler(FileSystemEventHandler):
    """Forwards matching file creation/modification events to the asyncio loop."""

    def __init__(
        self,
        pattern: str,
        goal_template: str,
        loop: asyncio.AbstractEventLoop | None,
        on_trigger: Callable[[str, str], None],
    ) -> None:
        self.pattern = pattern
        self.goal_template = goal_template
        self.loop = loop
        self.on_trigger = on_trigger

    def _handle(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        src = Path(str(event.src_path))
        if fnmatch.fnmatch(src.name.lower(), self.pattern.lower()):
            goal = f"{self.goal_template} (file: {src})"
            if self.loop is not None and self.loop.is_running():
                self.loop.call_soon_threadsafe(self.on_trigger, str(src), goal)
            else:
                self.on_trigger(str(src), goal)

    def on_created(self, event: FileSystemEvent) -> None:
        self._handle(event)

    def on_modified(self, event: FileSystemEvent) -> None:
        self._handle(event)


class ProactiveDaemon:
    """Manages persistent APScheduler jobs (stored in state.db) and watchdog folder watchers."""

    def __init__(
        self,
        config: JarvisConfig,
        memory: MemoryEngine,
        budget: BudgetAndCircuitBreaker,
        audit: AuditLogger,
        goal_runner: GoalRunner | None = None,
    ) -> None:
        self.config = config
        self.memory = memory
        self.budget = budget
        self.audit = audit
        self.goal_runner = goal_runner

        self.scheduler = AsyncIOScheduler()
        self._observer: Observer | None = None
        self._watches: dict[str, Any] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False

    def set_goal_runner(self, runner: GoalRunner) -> None:
        self.goal_runner = runner

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Start APScheduler and watchdog Observer, reloading enabled jobs from state.db."""
        if not self.config.proactive_daemon_enabled or self._running:
            return
        self._loop = loop or asyncio.get_event_loop()
        if not self.scheduler.running:
            self.scheduler.start()
        if self._observer is None:
            self._observer = Observer()
            self._observer.start()

        # Reload persistent jobs from state.db
        for job in self.list_scheduled_tasks():
            if job.get("enabled"):
                try:
                    self._add_apscheduler_job(job["name"], job["schedule_expr"], job["goal"])
                except Exception as exc:
                    logger.warning("Failed to reload scheduled job %r: %s", job["name"], exc)

        self._running = True
        logger.info("ProactiveDaemon started")

    def shutdown(self) -> None:
        """Stop APScheduler and watchdog Observer cleanly without leaving orphan threads."""
        self._running = False
        if self.scheduler.running:
            try:
                self.scheduler.shutdown(wait=False)
            except Exception:
                pass
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=2.0)
            except Exception:
                pass
            self._observer = None
        self._watches.clear()
        logger.info("ProactiveDaemon stopped")

    @staticmethod
    def _parse_schedule_trigger(schedule_expr: str) -> Any:
        expr = schedule_expr.strip()
        m = re.fullmatch(r"every\s+(\d+)\s*([smhd])", expr, re.IGNORECASE)
        if m:
            val = int(m.group(1))
            unit = m.group(2).lower()
            kwargs = {
                "s": {"seconds": val},
                "m": {"minutes": val},
                "h": {"hours": val},
                "d": {"days": val},
            }[unit]
            return IntervalTrigger(**kwargs)

        if len(expr.split()) == 5:
            return CronTrigger.from_crontab(expr)

        # Fallback: ISO timestamp one-off
        dt = datetime.fromisoformat(expr.replace("once ", "").strip())
        return DateTrigger(run_date=dt)

    async def _execute_job(self, name: str, goal: str) -> None:
        if self.budget.is_budget_exceeded():
            logger.warning("Daily budget exceeded; skipping scheduled job %r", name)
            self.audit.log_event("scheduled_job_skipped_budget", {"job_name": name})
            return

        self.audit.log_event("scheduled_job_triggered", {"job_name": name, "goal": goal})
        success = True
        try:
            if self.goal_runner is not None:
                res = await self.goal_runner(goal)
                success = bool(res.get("ok", True))
        except Exception as exc:
            logger.exception("Scheduled job %r failed: %s", name, exc)
            success = False

        status = self.budget.record_job_result(name, success)
        if status.get("paused"):
            try:
                self.scheduler.remove_job(name)
            except Exception:
                pass

    def _add_apscheduler_job(self, name: str, schedule_expr: str, goal: str) -> None:
        trigger = self._parse_schedule_trigger(schedule_expr)
        self.scheduler.add_job(
            self._execute_job,
            trigger=trigger,
            args=[name, goal],
            id=name,
            replace_existing=True,
        )

    def schedule_task(self, name: str, schedule_expr: str, goal: str) -> dict[str, Any]:
        """Persist a scheduled task in state.db and register it with APScheduler."""
        clean_name = name.strip()
        if not clean_name:
            return {"ok": False, "error": "Task name cannot be empty."}
        # Validate schedule expression upfront
        self._parse_schedule_trigger(schedule_expr)

        now = datetime.now(timezone.utc).isoformat()
        self.memory._conn.execute(
            """
            INSERT INTO scheduled_jobs (name, schedule_expr, goal, enabled, consecutive_errors, created_at)
            VALUES (?, ?, ?, 1, 0, ?)
            ON CONFLICT(name) DO UPDATE SET
                schedule_expr = excluded.schedule_expr,
                goal = excluded.goal,
                enabled = 1,
                consecutive_errors = 0
            """,
            (clean_name, schedule_expr.strip(), goal.strip(), now),
        )
        self.memory._conn.commit()
        if self.scheduler.running:
            self._add_apscheduler_job(clean_name, schedule_expr, goal)
        self.audit.log_event("schedule_task", {"name": clean_name, "schedule": schedule_expr})
        return {"ok": True, "name": clean_name, "schedule_expr": schedule_expr.strip(), "goal": goal.strip()}

    def list_scheduled_tasks(self) -> list[dict[str, Any]]:
        """List all scheduled tasks stored in state.db."""
        rows = self.memory._conn.execute(
            "SELECT name, schedule_expr, goal, enabled, consecutive_errors, created_at FROM scheduled_jobs ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def remove_scheduled_task(self, name: str) -> dict[str, Any]:
        """Remove a scheduled task from state.db and APScheduler."""
        self.memory._conn.execute("DELETE FROM scheduled_jobs WHERE name = ?", (name.strip(),))
        self.memory._conn.commit()
        try:
            self.scheduler.remove_job(name.strip())
        except Exception:
            pass
        return {"ok": True, "removed": name.strip()}

    # === Watchdog Folder Watcher ===

    def _on_folder_event(self, file_path: str, goal: str) -> None:
        self.audit.log_event("folder_watch_triggered", {"file": file_path, "goal": goal})
        if self.budget.is_budget_exceeded():
            logger.warning("Daily budget exceeded; skipping folder watch trigger for %s", file_path)
            return
        if self.goal_runner is not None and self._loop is not None and self._loop.is_running():
            asyncio.create_task(self.goal_runner(goal))

    def watch_folder(self, path: str, pattern: str, goal: str) -> dict[str, Any]:
        """Watch a folder inside ALLOWED_WORKSPACES for new/modified files matching pattern."""
        target = Path(path).expanduser().resolve()
        if not self.config.is_path_in_workspace(target):
            raise SafetyError(f"Watch path outside ALLOWED_WORKSPACES: {target}")
        if not target.is_dir():
            return {"ok": False, "error": f"Directory does not exist: {target}"}

        if self._observer is None:
            self._observer = Observer()
            self._observer.start()

        key = str(target)
        if key in self._watches:
            self.unwatch_folder(key)

        handler = _PatternWatchHandler(pattern, goal, self._loop, self._on_folder_event)
        watch = self._observer.schedule(handler, str(target), recursive=False)
        self._watches[key] = watch
        self.audit.log_event("watch_folder", {"path": key, "pattern": pattern, "goal": goal})
        return {"ok": True, "path": key, "pattern": pattern, "goal": goal}

    def unwatch_folder(self, path: str) -> dict[str, Any]:
        """Stop watching a previously watched folder."""
        key = str(Path(path).expanduser().resolve())
        watch = self._watches.pop(key, None)
        if watch is not None and self._observer is not None:
            self._observer.unschedule(watch)
        return {"ok": True, "unwatched": key}
