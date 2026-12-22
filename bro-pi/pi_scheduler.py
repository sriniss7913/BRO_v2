"""Proactive APScheduler and watchdog folder watcher for Bro Pi."""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import re
from pathlib import Path
from typing import Any, Callable, Coroutine

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from config import PiConfig
from pi_files import PiSafetyError
from pi_state import PiStateDB

logger = logging.getLogger(__name__)
GoalCallback = Callable[[str], Coroutine[Any, Any, Any]]


class _PiWatchHandler(FileSystemEventHandler):
    def __init__(
        self,
        pattern: str,
        goal: str,
        loop: asyncio.AbstractEventLoop | None,
        on_event: Callable[[str], None],
    ) -> None:
        self.pattern = pattern
        self.goal = goal
        self.loop = loop
        self.on_event = on_event

    def _dispatch(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        p = Path(str(event.src_path))
        if fnmatch.fnmatch(p.name.lower(), self.pattern.lower()):
            msg = f"{self.goal} (file: {p})"
            if self.loop is not None and self.loop.is_running():
                self.loop.call_soon_threadsafe(self.on_event, msg)
            else:
                self.on_event(msg)

    def on_created(self, event: FileSystemEvent) -> None:
        self._dispatch(event)

    def on_modified(self, event: FileSystemEvent) -> None:
        self._dispatch(event)


class PiScheduler:
    """Manages persistent APScheduler jobs and watchdog folder watchers on the Pi."""

    def __init__(
        self,
        config: PiConfig,
        state: PiStateDB,
        on_goal: GoalCallback | None = None,
        on_plan_check: Callable[[], Coroutine[Any, Any, Any]] | None = None,
        on_retry_check: Callable[[], Coroutine[Any, Any, Any]] | None = None,
        on_watch_check: Callable[[], Coroutine[Any, Any, Any]] | None = None,
        on_nightly_index: Callable[[], Coroutine[Any, Any, Any]] | None = None,
        on_morning_briefing: Callable[[], Coroutine[Any, Any, Any]] | None = None,
        on_whatsapp_digest: Callable[[], Coroutine[Any, Any, Any]] | None = None,
        on_weekly_review: Callable[[], Coroutine[Any, Any, Any]] | None = None,
        on_evening_wrap: Callable[[], Coroutine[Any, Any, Any]] | None = None,
    ) -> None:
        self.config = config
        self.state = state
        self.on_goal = on_goal
        self.on_plan_check = on_plan_check
        self.on_retry_check = on_retry_check
        self.on_watch_check = on_watch_check
        self.on_nightly_index = on_nightly_index
        self.on_morning_briefing = on_morning_briefing
        self.on_whatsapp_digest = on_whatsapp_digest
        self.on_weekly_review = on_weekly_review
        self.on_evening_wrap = on_evening_wrap
        self.scheduler = AsyncIOScheduler()
        self._observer: Observer | None = None
        self._watches: dict[str, Any] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._loop = loop or asyncio.get_event_loop()
        if not self.scheduler.running:
            self.scheduler.start()
        if self._observer is None:
            self._observer = Observer()
            self._observer.start()
        for job in self.state.list_scheduled_jobs():
            if job.get("enabled"):
                try:
                    self._register_job(job["name"], job["schedule_expr"], job["goal"])
                except Exception as exc:
                    logger.warning("Failed to reload job %r: %s", job["name"], exc)
        if self.on_plan_check is not None:
            self.scheduler.add_job(
                self._run_plan_check,
                trigger=IntervalTrigger(seconds=10),
                id="__bro_plans_check__",
                replace_existing=True,
            )
        if self.on_retry_check is not None:
            self.scheduler.add_job(
                self._run_retry_check,
                trigger=IntervalTrigger(seconds=15),
                id="__bro_retry_jobs__",
                replace_existing=True,
            )
        if self.on_watch_check is not None:
            self.scheduler.add_job(
                self._run_watch_check,
                trigger=IntervalTrigger(seconds=15),
                id="__bro_watch_jobs__",
                replace_existing=True,
            )
        if self.on_nightly_index is not None:
            self.scheduler.add_job(
                self._run_nightly_index,
                trigger=CronTrigger(hour=2, minute=30, timezone="Asia/Kolkata"),
                id="__bro_nightly_file_index__",
                replace_existing=True,
            )
        if self.on_morning_briefing is not None:
            self.scheduler.add_job(
                self._run_morning_briefing,
                trigger=CronTrigger(hour=9, minute=0, timezone="Asia/Kolkata"),
                id="__bro_morning_briefing__",
                replace_existing=True,
            )
        if self.on_whatsapp_digest is not None:
            self.scheduler.add_job(
                self._run_whatsapp_digest,
                trigger=CronTrigger(hour=19, minute=0, timezone="Asia/Kolkata"),
                id="__bro_whatsapp_digest__",
                replace_existing=True,
            )
        if self.on_weekly_review is not None:
            self.scheduler.add_job(
                self._run_weekly_review,
                trigger=CronTrigger(day_of_week="sun", hour=19, minute=0, timezone="Asia/Kolkata"),
                id="__bro_weekly_review__",
                replace_existing=True,
            )
        if self.on_evening_wrap is not None:
            self.scheduler.add_job(
                self._run_evening_wrap,
                trigger=CronTrigger(hour=20, minute=30, timezone="Asia/Kolkata"),
                id="__bro_evening_wrap__",
                replace_existing=True,
            )
        self.scheduler.add_job(
            self._run_google_sync,
            trigger=IntervalTrigger(minutes=15),
            id="__bro_google_sync__",
            replace_existing=True,
        )

    async def _run_plan_check(self) -> None:
        if self.on_plan_check is not None:
            try:
                await self.on_plan_check()
            except Exception as exc:
                logger.warning("Plan reminder check failed: %s", exc)

    async def _run_retry_check(self) -> None:
        if self.on_retry_check is not None:
            try:
                await self.on_retry_check()
            except Exception as exc:
                logger.warning("Retry job check failed: %s", exc)

    async def _run_watch_check(self) -> None:
        if self.on_watch_check is not None:
            try:
                await self.on_watch_check()
            except Exception as exc:
                logger.warning("Watch job check failed: %s", exc)

    async def _run_nightly_index(self) -> None:
        if self.on_nightly_index is not None:
            try:
                await self.on_nightly_index()
            except Exception as exc:
                logger.warning("Nightly file index failed: %s", exc)

    async def _run_morning_briefing(self) -> None:
        if self.on_morning_briefing is not None:
            try:
                await self.on_morning_briefing()
            except Exception as exc:
                logger.warning("Morning briefing failed: %s", exc)

    async def _run_whatsapp_digest(self) -> None:
        if self.on_whatsapp_digest is not None:
            try:
                await self.on_whatsapp_digest()
            except Exception as exc:
                logger.warning("WhatsApp digest failed: %s", exc)

    async def _run_weekly_review(self) -> None:
        if self.on_weekly_review is not None:
            try:
                await self.on_weekly_review()
            except Exception as exc:
                logger.warning("Weekly review failed: %s", exc)

    async def _run_evening_wrap(self) -> None:
        if self.on_evening_wrap is not None:
            try:
                await self.on_evening_wrap()
            except Exception as exc:
                logger.warning("Evening wrap failed: %s", exc)

    async def _run_google_sync(self) -> None:
        import asyncio as _aio
        import subprocess as _sp
        import sys as _sys
        from pathlib import Path as _P
        script = _P(__file__).resolve().parent / "scripts" / "google_sync.py"
        if not script.exists():
            return
        try:
            await _aio.to_thread(
                _sp.run,
                [_sys.executable, str(script)],
                cwd=str(script.parent.parent),
                capture_output=True,
                timeout=120,
            )
        except Exception as exc:
            logger.warning("Google sync failed: %s", exc)

    def shutdown(self) -> None:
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

    @staticmethod
    def _parse_trigger(expr: str) -> Any:
        cleaned = expr.strip()
        m = re.fullmatch(r"every\s+(\d+)\s*([smhd])", cleaned, re.IGNORECASE)
        if m:
            val = int(m.group(1))
            unit = m.group(2).lower()
            kwargs = {"s": {"seconds": val}, "m": {"minutes": val}, "h": {"hours": val}, "d": {"days": val}}[unit]
            return IntervalTrigger(**kwargs)
        if len(cleaned.split()) == 5:
            return CronTrigger.from_crontab(cleaned)
        raise ValueError(f"Unsupported schedule expression: {expr}")

    async def _run_goal(self, goal: str) -> None:
        if self.on_goal is not None:
            await self.on_goal(goal)

    def _register_job(self, name: str, schedule_expr: str, goal: str) -> None:
        trigger = self._parse_trigger(schedule_expr)
        self.scheduler.add_job(self._run_goal, trigger=trigger, args=[goal], id=name, replace_existing=True)

    def schedule_task(self, name: str, schedule_expr: str, goal: str) -> dict[str, Any]:
        self._parse_trigger(schedule_expr)
        self.state.save_scheduled_job(name, schedule_expr, goal)
        if self.scheduler.running:
            self._register_job(name, schedule_expr, goal)
        return {"ok": True, "name": name, "schedule_expr": schedule_expr, "goal": goal}

    def watch_folder(self, path: str, pattern: str, goal: str) -> dict[str, Any]:
        target = Path(path).expanduser().resolve()
        if not any(target == r.resolve() or r.resolve() in target.parents for r in self.config.allowed_roots):
            raise PiSafetyError(f"Watch path outside PI_ALLOWED_ROOTS: {target}")
        if not target.is_dir():
            return {"ok": False, "error": f"Directory not found: {target}"}
        if self._observer is None:
            self._observer = Observer()
            self._observer.start()

        def _trigger(msg: str) -> None:
            if self.on_goal is not None and self._loop is not None and self._loop.is_running():
                asyncio.create_task(self.on_goal(msg))

        handler = _PiWatchHandler(pattern, goal, self._loop, _trigger)
        watch = self._observer.schedule(handler, str(target), recursive=False)
        self._watches[str(target)] = watch
        return {"ok": True, "path": str(target), "pattern": pattern, "goal": goal}
