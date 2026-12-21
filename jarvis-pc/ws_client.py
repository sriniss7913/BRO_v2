"""Persistent WebSocket client and structured log forwarder to `tonypi`."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx
import websockets

logger = logging.getLogger(__name__)


def _derive_http_base(pi_agent_url: str) -> str:
    base = pi_agent_url.strip().rstrip("/")
    return base or "http://100.79.87.60:8768"


def _derive_ws_url(pi_agent_url: str, explicit_ws_url: str = "") -> str:
    if explicit_ws_url.strip():
        return explicit_ws_url.strip().rstrip("/")
    base = pi_agent_url.strip().rstrip("/")
    if not base:
        base = "http://100.79.87.60:8768"
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://") :]
    else:
        ws_base = "ws://" + base
    # Prefer port 8768 phone_bridge/unified WS if 8765 was configured, though both serve /ws/pc
    return f"{ws_base}/ws/pc"


class PiLogForwarder(logging.Handler):
    """Forwards INFO/WARN/ERROR worker logs asynchronously to `tonypi` (`POST /logs`)."""

    def __init__(self, pi_url: str, token: str, min_level: int = logging.INFO) -> None:
        super().__init__(level=min_level)
        self.pi_url = pi_url.rstrip("/")
        self.token = token
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._queue = asyncio.Queue(maxsize=200)
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._drain(), name="pi-log-forwarder")

    def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    def emit(self, record: logging.LogRecord) -> None:
        if self._queue is None or self._loop is None or not self._loop.is_running():
            return
        if record.name.startswith("httpx") or record.name.startswith("websockets"):
            return
        lvl = "WARN" if record.levelno == logging.WARNING else record.levelname
        payload = {
            "device": "pc",
            "level": lvl,
            "component": record.name[:60],
            "message": self.format(record)[:1000],
            "details": {"lineno": record.lineno},
        }
        try:
            self._loop.call_soon_threadsafe(self._enqueue_nowait, payload)
        except Exception:
            pass

    def _enqueue_nowait(self, payload: dict[str, Any]) -> None:
        if self._queue is None:
            return
        if self._queue.full():
            try:
                self._queue.get_nowait()
            except Exception:
                pass
        try:
            self._queue.put_nowait(payload)
        except Exception:
            pass

    async def post_now(
        self,
        level: str,
        component: str,
        message: str,
        session_id: str = "",
        job_id: str = "",
        details: dict[str, Any] | None = None,
    ) -> bool:
        if not self.pi_url or not self.token:
            return False
        payload = {
            "device": "pc",
            "session_id": session_id,
            "job_id": job_id,
            "level": level.upper(),
            "component": component,
            "message": message[:1000],
            "details": details or {},
        }
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                r = await client.post(
                    f"{self.pi_url}/logs",
                    headers={"Authorization": f"Bearer {self.token}"},
                    json=payload,
                )
            return r.status_code == 200
        except Exception:
            return False

    async def _drain(self) -> None:
        assert self._queue is not None
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with httpx.AsyncClient(timeout=3.0) as client:
            while True:
                item = await self._queue.get()
                if not self.pi_url or not self.token:
                    continue
                try:
                    await client.post(f"{self.pi_url}/logs", headers=headers, json=item)
                except Exception:
                    pass


class PiWebSocketClient:
    """Persistent WebSocket client to `tonypi` `/ws/pc` with exponential backoff and live `step_event` streaming."""

    def __init__(
        self,
        pi_agent_url: str,
        token: str,
        explicit_ws_url: str = "",
        on_command: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        on_config_sync: Callable[[dict[str, Any]], None] | None = None,
        brain_dir: Any = None,
    ) -> None:
        from pathlib import Path

        self.pi_http_url = _derive_http_base(pi_agent_url)
        self.ws_url = _derive_ws_url(pi_agent_url, explicit_ws_url)
        self.token = token
        self.on_command = on_command
        self.on_config_sync = on_config_sync
        self.brain_dir = Path(brain_dir) if brain_dir is not None else (Path(__file__).resolve().parent / "brain")
        self.connected = False
        self._ws: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._sync_task: asyncio.Task[None] | None = None
        self._stop = False

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._stop = False
        self._loop = loop
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._run_loop(), name="pc-pi-ws-client")
        if self._sync_task is None or self._sync_task.done():
            self._sync_task = loop.create_task(self._brain_sync_loop(), name="pc-brain-sync-loop")

    def stop(self) -> None:
        self._stop = True
        if self._task and not self._task.done():
            self._task.cancel()
        if self._sync_task and not self._sync_task.done():
            self._sync_task.cancel()

    async def sync_brain_bundle(self) -> bool:
        if not self.token or not self.pi_http_url:
            return False
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(
                    f"{self.pi_http_url}/brain/sync-bundle",
                    headers={"Authorization": f"Bearer {self.token}"},
                )
            if r.status_code != 200:
                return False
            data = r.json()
            if not data.get("ok"):
                return False
            self.brain_dir.mkdir(parents=True, exist_ok=True)
            for rel, meta in (data.get("files") or {}).items():
                if not isinstance(meta, dict):
                    continue
                target = (self.brain_dir / rel).resolve()
                if self.brain_dir.resolve() not in target.parents and target != self.brain_dir.resolve():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(meta.get("content") or ""), encoding="utf-8")
            snap = data.get("state_snapshot") or {}
            (self.brain_dir / "state_snapshot.json").write_text(
                json.dumps(snap, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            logger.info("Synced brain/sync-bundle from %s into %s", self.pi_http_url, self.brain_dir)
            return True
        except Exception as exc:
            logger.debug("Brain sync-bundle skipped (%s)", exc)
            return False

    async def _brain_sync_loop(self) -> None:
        await self.sync_brain_bundle()
        while not self._stop:
            await asyncio.sleep(900)
            await self.sync_brain_bundle()

    async def send_json(self, payload: dict[str, Any]) -> bool:
        if not self.connected or self._ws is None:
            return False
        try:
            await self._ws.send(json.dumps(payload, ensure_ascii=False))
            return True
        except Exception:
            return False

    async def emit_step(
        self,
        session_id: str,
        job_id: str,
        status: str,
        title: str,
        detail: str = "",
        elapsed_ms: int = 0,
    ) -> bool:
        return await self.send_json(
            {
                "type": "step_event",
                "device": "pc",
                "session_id": session_id,
                "job_id": job_id,
                "status": status,
                "title": title,
                "detail": detail,
                "elapsed_ms": elapsed_ms,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    async def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stop:
            if not self.token:
                await asyncio.sleep(5.0)
                continue
            url = f"{self.ws_url}?token={self.token}"
            try:
                async with websockets.connect(url, open_timeout=8, ping_interval=20, ping_timeout=10) as ws:
                    self._ws = ws
                    self.connected = True
                    backoff = 1.0
                    logger.info("Connected to tonypi WebSocket hub: %s", self.ws_url)
                    try:
                        from app_discovery import build_pc_device_manifest, discover_apps_and_projects, get_windows_session_info
                        sess_type, sess_id = get_windows_session_info()
                        disc = discover_apps_and_projects()
                        await self.send_json({
                            "type": "pc_capabilities",
                            "session_type": sess_type,
                            "session_id": sess_id,
                            "apps": sorted(list(disc["apps"].keys()))[:80],
                            "projects": disc["projects"],
                            "device_manifest": build_pc_device_manifest(sess_type),
                        })
                    except Exception as cap_exc:
                        logger.debug("PC capability handshake failed: %s", cap_exc)
                    while not self._stop:
                        raw = await ws.recv()
                        try:
                            frame = json.loads(raw)
                        except Exception:
                            continue
                        ftype = str(frame.get("type") or "").lower()
                        if ftype == "ping":
                            await ws.send(json.dumps({"type": "pong"}))
                            continue
                        if ftype == "sync_bundle_updated":
                            asyncio.create_task(self.sync_brain_bundle())
                            continue
                        if ftype == "config_sync" and self.on_config_sync is not None:
                            try:
                                self.on_config_sync(frame)
                            except Exception as exc:
                                logger.warning("config_sync handler failed: %s", exc)
                            continue
                        if ftype in ("command", "chat") and self.on_command is not None:
                            asyncio.create_task(self._handle_cmd(frame))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("tonypi WS disconnected (%s); reconnecting in %.1fs", exc, backoff)
            finally:
                self.connected = False
                self._ws = None
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 2.0)

    async def _handle_cmd(self, frame: dict[str, Any]) -> None:
        if self.on_command is None:
            return
        t0 = time.monotonic()
        try:
            res = await self.on_command(frame)
            await self.send_json(
                {
                    "type": "job_result",
                    "job_id": frame.get("job_id", ""),
                    "session_id": frame.get("session_id", "default"),
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    **res,
                }
            )
        except Exception as exc:
            await self.send_json(
                {
                    "type": "step_event",
                    "job_id": frame.get("job_id", ""),
                    "session_id": frame.get("session_id", "default"),
                    "status": "error",
                    "title": "PC command failed",
                    "detail": str(exc),
                }
            )
