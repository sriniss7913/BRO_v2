"""Bidirectional WebSocket Hub (`/ws/{device}`) with heartbeat and live step streaming."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class ConnectionManager:
    """Manages active WebSocket connections keyed by device (`phone`, `pc`, `pi`)."""

    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = {}
        self._lock = asyncio.Lock()

    async def connect(self, device: str, websocket: WebSocket) -> None:
        key = device.strip().lower() or "unknown"
        await websocket.accept()
        async with self._lock:
            self._connections.setdefault(key, set()).add(websocket)
        logger.info("[WS] Device connected: %s (total=%d)", key, len(self._connections.get(key, ())))

    async def disconnect(self, device: str, websocket: WebSocket) -> None:
        key = device.strip().lower() or "unknown"
        async with self._lock:
            conns = self._connections.get(key)
            if conns:
                conns.discard(websocket)
                if not conns:
                    self._connections.pop(key, None)
        logger.info("[WS] Device disconnected: %s", key)

    def connected_devices(self) -> dict[str, int]:
        return {k: len(v) for k, v in self._connections.items() if v}

    async def send_to(self, device: str, payload: dict[str, Any]) -> int:
        key = device.strip().lower()
        async with self._lock:
            targets = list(self._connections.get(key, ()))
        if not targets:
            return 0
        raw = json.dumps(payload, ensure_ascii=False)
        sent = 0
        dead: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_text(raw)
                sent += 1
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                conns = self._connections.get(key)
                if conns:
                    for ws in dead:
                        conns.discard(ws)
        return sent

    async def broadcast(self, payload: dict[str, Any], exclude: str | None = None) -> int:
        async with self._lock:
            items = [(dev, list(conns)) for dev, conns in self._connections.items() if dev != exclude]
        raw = json.dumps(payload, ensure_ascii=False)
        sent = 0
        for dev, targets in items:
            dead: list[WebSocket] = []
            for ws in targets:
                try:
                    await ws.send_text(raw)
                    sent += 1
                except Exception:
                    dead.append(ws)
            if dead:
                async with self._lock:
                    conns = self._connections.get(dev)
                    if conns:
                        for ws in dead:
                            conns.discard(ws)
        return sent

    async def emit_step(
        self,
        target_device: str,
        session_id: str,
        job_id: str,
        status: str,
        title: str,
        detail: str = "",
        elapsed_ms: int = 0,
    ) -> int:
        return await self.send_to(
            target_device,
            {
                "type": "step_event",
                "session_id": session_id,
                "job_id": job_id,
                "status": status,
                "title": title,
                "detail": detail,
                "elapsed_ms": elapsed_ms,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def broadcast_brain_updated(self, path: str, manifest: dict[str, Any]) -> int:
        return await self.broadcast(
            {
                "type": "brain_updated",
                "path": path,
                "version": manifest.get("version", ""),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    async def broadcast_agy_job_update(self, job: dict[str, Any]) -> int:
        return await self.broadcast(
            {
                "type": "agy_job_update",
                "job_id": job.get("job_id", ""),
                "project_name": job.get("project_name", ""),
                "status": job.get("status", ""),
                "summary": job.get("summary", ""),
                "diff_stat": job.get("diff_stat", ""),
                "log_tail": job.get("log_tail", "")[-600:],
                "error": job.get("error", ""),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
