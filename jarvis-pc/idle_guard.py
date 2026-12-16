"""Power-aware idle auto-sleep guard for Windows PC worker."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time
from pathlib import Path
from typing import Any

from ws_client import PiLogForwarder, PiWebSocketClient

logger = logging.getLogger(__name__)


class IdleAutoSleepGuard:
    """Tracks `active_jobs` and `last_activity_ts`; sleeps Windows after 15m idle unless `.keep_awake` exists."""

    def __init__(
        self,
        base_dir: Path,
        workspace_dir: Path,
        ws_client: PiWebSocketClient,
        log_forwarder: PiLogForwarder,
        idle_minutes: int = 15,
        enabled: bool = True,
    ) -> None:
        self.base_dir = base_dir
        self.workspace_dir = workspace_dir
        self.ws_client = ws_client
        self.log_forwarder = log_forwarder
        self.idle_seconds = max(60, idle_minutes * 60)
        self.enabled = enabled
        self.active_jobs: int = 0
        self.last_activity_ts: float = time.monotonic()
        self._task: asyncio.Task[None] | None = None

    def touch(self) -> None:
        self.last_activity_ts = time.monotonic()

    def begin_job(self) -> None:
        self.active_jobs += 1
        self.touch()

    def end_job(self) -> None:
        self.active_jobs = max(0, self.active_jobs - 1)
        self.touch()

    def has_keep_awake_lock(self) -> bool:
        return (self.base_dir / ".keep_awake").exists() or (self.workspace_dir / ".keep_awake").exists()

    def status(self) -> dict[str, Any]:
        idle_for = round(time.monotonic() - self.last_activity_ts, 1)
        return {
            "enabled": self.enabled,
            "active_jobs": self.active_jobs,
            "idle_seconds": idle_for,
            "timeout_seconds": self.idle_seconds,
            "keep_awake": self.has_keep_awake_lock(),
        }

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._monitor(), name="idle-auto-sleep-guard")

    def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    async def _monitor(self) -> None:
        while True:
            await asyncio.sleep(30)
            if not self.enabled or self.active_jobs > 0 or self.has_keep_awake_lock():
                continue
            elapsed = time.monotonic() - self.last_activity_ts
            if elapsed >= self.idle_seconds:
                logger.info("Idle for %.0fs with 0 active jobs; notifying tonypi and sleeping Windows.", elapsed)
                await self.log_forwarder.post_now("INFO", "idle_guard", f"PC sleeping after {int(elapsed)}s idle")
                await self.ws_client.send_json({"type": "pc_state", "status": "SLEEPING"})
                self.touch()
                try:
                    subprocess.Popen(
                        ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception as exc:
                    logger.warning("Failed to suspend Windows: %s", exc)
