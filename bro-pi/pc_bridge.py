"""On-demand Windows PC escalation and offline outbox queue."""

from __future__ import annotations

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

    def check_pc_status(self) -> dict[str, Any]:
        """Fast 1.5s /health check against PC_AGENT_URL."""
        url = self.config.pc_agent_url
        if not url:
            return {"online": False, "reason": "PC_AGENT_URL not configured"}
        try:
            with httpx.Client(timeout=self.config.pc_health_timeout_sec) as client:
                resp = client.get(f"{url}/health")
            return {
                "online": resp.status_code == 200,
                "status_code": resp.status_code,
                "url": url,
            }
        except Exception as exc:
            return {"online": False, "reason": str(exc), "url": url}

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
                        f"{self.config.pc_agent_url}/run-task",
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
