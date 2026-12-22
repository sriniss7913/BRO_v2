"""On-demand Windows PC escalation and offline outbox queue."""

from __future__ import annotations

import os
from typing import Any

import httpx

from config import PiConfig
from pc_ssh import PCSSHTools
from pi_state import PiStateDB


class PCBridge:
    """Checks Windows PC availability and delegates or queues tasks (with SSH auto-heal)."""

    def __init__(self, config: PiConfig, state: PiStateDB) -> None:
        self.config = config
        self.state = state
        self.ssh = PCSSHTools(config)

    def _candidate_pc_urls(self, device: str | None = None) -> list[str]:
        urls: list[str] = []
        primary = (self.config.pc_agent_url or "").strip().rstrip("/")
        fallbacks = list(getattr(self.config, "pc_agent_fallback_urls", []) or [])
        if not fallbacks:
            fallbacks = [
                u.strip().rstrip("/")
                for u in os.getenv("PC_AGENT_FALLBACK_URLS", "http://100.127.60.87:8766").split(",")
                if u.strip()
            ]
        dev = (device or "").strip().lower()
        if dev in ("laptop", "lap", "srini", "laptop_worker"):
            ordered = fallbacks + ([primary] if primary else [])
        else:
            ordered = ([primary] if primary else []) + fallbacks
        for u in ordered:
            if u and u not in urls:
                urls.append(u)
        return urls

    def resolve_pc_url(self, device: str | None = None, force: bool = False) -> str:
        """Return the first online PC/laptop agent URL (cached ~15s). device='laptop' prefers the laptop."""
        import time as _t

        now = _t.time()
        cache = getattr(self, "_url_cache", None)
        if not force and cache and (now - cache.get("ts", 0)) < 15 and cache.get("device") == (device or ""):
            return cache.get("url") or ""
        candidates = self._candidate_pc_urls(device)
        chosen = ""
        for url in candidates:
            try:
                with httpx.Client(timeout=self.config.pc_health_timeout_sec) as client:
                    resp = client.get(f"{url}/health")
                if resp.status_code == 200:
                    chosen = url
                    break
            except Exception:
                continue
        if not chosen and candidates:
            chosen = candidates[0]
        self._url_cache = {"ts": now, "url": chosen, "device": device or ""}
        if chosen:
            self._last_online_pc_url = chosen
        return chosen

    def _active_pc_url(self) -> str:
        return getattr(self, "_last_online_pc_url", "") or (self.config.pc_agent_url or "").rstrip("/")

    def check_pc_status(self) -> dict[str, Any]:
        """Fast 1.5s /health check against PC_AGENT_URL and fallback laptop agent(s)."""
        candidates = self._candidate_pc_urls()
        if not candidates:
            return {"online": False, "reason": "PC_AGENT_URL not configured"}
        last_err = ""
        for url in candidates:
            try:
                with httpx.Client(timeout=self.config.pc_health_timeout_sec) as client:
                    resp = client.get(f"{url}/health")
                if resp.status_code == 200:
                    self._last_online_pc_url = url
                    return {
                        "online": True,
                        "status_code": resp.status_code,
                        "url": url,
                    }
            except Exception as exc:
                last_err = str(exc)
        return {"online": False, "reason": last_err or "All PC/laptop agents offline", "url": candidates[0]}

    def delegate_to_pc(
        self,
        task: str,
        critical: bool = True,
        queue_if_offline: bool = False,
    ) -> dict[str, Any]:
        """Forward a task to the Windows PC if online, or queue/notify if offline."""
        status = self.check_pc_status()
        if not status.get("online"):
            # Auto-heal via passwordless SSH if PC is awake but local_pc_agent.py stopped
            heal = self.ssh.pc_ssh_ensure_agent(restart=False)
            if heal.get("ok"):
                status = self.check_pc_status()
        if status.get("online"):
            headers = {}
            if self.config.pc_agent_token:
                headers["Authorization"] = f"Bearer {self.config.pc_agent_token}"
            try:
                task_timeout = getattr(self.config, "pc_task_timeout_sec", 120.0)
                with httpx.Client(timeout=httpx.Timeout(task_timeout, connect=5.0)) as client:
                    resp = client.post(
                        f"{self._active_pc_url()}/run-task",
                        headers=headers,
                        json={"task": task, "critical": critical},
                    )
                if resp.status_code == 200:
                    return {"ok": True, "pc_online": True, "result": resp.json()}
                return {
                    "ok": False,
                    "pc_online": True,
                    "status_code": resp.status_code,
                    "error": resp.text,
                }
            except httpx.TimeoutException as exc:
                return {
                    "ok": False,
                    "pc_online": True,
                    "timed_out": True,
                    "error": f"PC task timed out while executing ({exc}). PC is still online.",
                }
            except Exception as exc:
                return {"ok": False, "pc_online": False, "error": str(exc)}

        if queue_if_offline:
            task_id = self.state.enqueue_pc_task(task, critical=critical)
            return {
                "ok": True,
                "pc_online": False,
                "queued": True,
                "task_id": task_id,
                "message": "Windows PC is currently powered off. Task queued for next PC boot.",
            }

        return {
            "ok": False,
            "pc_online": False,
            "queued": False,
            "message": "Windows PC is currently powered off.",
        }

    def _pc_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.config.pc_agent_token:
            headers["Authorization"] = f"Bearer {self.config.pc_agent_token}"
        return headers

    def _ensure_pc_online(self) -> dict[str, Any]:
        status = self.check_pc_status()
        if not status.get("online"):
            heal = self.ssh.pc_ssh_ensure_agent(restart=False)
            if heal.get("ok"):
                status = self.check_pc_status()
        return status

    def list_agy_projects(self) -> dict[str, Any]:
        status = self._ensure_pc_online()
        if not status.get("online"):
            return {"ok": False, "pc_online": False, "projects": [], "error": "Windows PC is offline."}
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(f"{self._active_pc_url()}/agy/projects", headers=self._pc_headers())
            return resp.json() if resp.status_code == 200 else {"ok": False, "error": resp.text}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def start_agy_job(self, repo_path: str, prompt: str, conversation_id: str | None = None) -> dict[str, Any]:
        status = self._ensure_pc_online()
        if not status.get("online"):
            return {"ok": False, "pc_online": False, "error": "Windows PC is offline."}
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(
                    f"{self._active_pc_url()}/agy/start",
                    headers=self._pc_headers(),
                    json={"repo_path": repo_path, "prompt": prompt, "conversation_id": conversation_id or ""},
                )
            return resp.json() if resp.status_code == 200 else {"ok": False, "error": resp.text}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_agy_job_status(self, job_id: str) -> dict[str, Any]:
        status = self.check_pc_status()
        if not status.get("online"):
            return {"ok": False, "pc_online": False, "error": "Windows PC is offline."}
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(f"{self._active_pc_url()}/agy/status/{job_id}", headers=self._pc_headers())
            return resp.json() if resp.status_code == 200 else {"ok": False, "error": resp.text}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def stop_agy_job(self, job_id: str) -> dict[str, Any]:
        status = self.check_pc_status()
        if not status.get("online"):
            return {"ok": False, "pc_online": False, "error": "Windows PC is offline."}
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(f"{self._active_pc_url()}/agy/stop/{job_id}", headers=self._pc_headers())
            return resp.json() if resp.status_code == 200 else {"ok": False, "error": resp.text}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
