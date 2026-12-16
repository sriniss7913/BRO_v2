"""Passwordless SSH control & self-healing for the Windows PC agent from Raspberry Pi."""

from __future__ import annotations

import re
import subprocess
from typing import Any
from urllib.parse import urlparse

from config import PiConfig

_DESTRUCTIVE_SSH_RE = re.compile(
    r"\b(remove-item|rm\s+-rf|del\s+/|format|stop-computer|restart-computer|shutdown|taskkill\s+/f\s+/im\s+explorer)\b",
    re.IGNORECASE,
)


class PCSSHTools:
    """Inspects, heals, and manages the Windows PC agent over passwordless SSH."""

    def __init__(self, config: PiConfig) -> None:
        self.config = config

    def _target(self) -> str:
        host = self.config.pc_ssh_host
        if not host and self.config.pc_agent_url:
            host = urlparse(self.config.pc_agent_url).hostname or ""
        if not host:
            host = "100.79.188.19"
        return f"{self.config.pc_ssh_user}@{host}"

    def _run_ssh(self, remote_cmd: str, timeout: int = 15) -> dict[str, Any]:
        target = self._target()
        try:
            proc = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=8",
                    "-o",
                    "StrictHostKeyChecking=no",
                    target,
                    remote_cmd,
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": (proc.stdout or "").strip(),
                "stderr": (proc.stderr or "").strip(),
                "target": target,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc), "target": target}

    def pc_ssh_status(self) -> dict[str, Any]:
        """Check SSH reachability, port 8766 listener, and recent jarvis.log lines on the Windows PC."""
        ps = (
            'powershell -NoProfile -Command "'
            '$p = (netstat -ano | Select-String \':8766 .*LISTENING\'); '
            'Write-Output (\'PORT_8766=\' + [bool]$p); '
            'Get-Service Tailscale, sshd | ForEach-Object { Write-Output ($_.Name + \'=\' + $_.Status) }; '
            '$log = Join-Path \'' + self.config.pc_agent_dir + '\' \'data\\logs\\jarvis.log\'; '
            'if (Test-Path $log) { Write-Output \'---LOG---\'; Get-Content $log -Tail 10 }'
            '"'
        )
        res = self._run_ssh(ps, timeout=12)
        out = res.get("stdout", "")
        return {
            "ok": res.get("ok", False),
            "ssh_reachable": res.get("ok", False),
            "port_8766_listening": "PORT_8766=True" in out,
            "details": out or res.get("stderr") or res.get("error", ""),
        }

    def pc_ssh_logs(self, lines: int = 30) -> dict[str, Any]:
        """Fetch the tail of jarvis.log from the Windows PC over SSH."""
        n = max(5, min(int(lines), 120))
        ps = (
            'powershell -NoProfile -Command "'
            '$log = Join-Path \'' + self.config.pc_agent_dir + '\' \'data\\logs\\jarvis.log\'; '
            'if (Test-Path $log) { Get-Content $log -Tail ' + str(n) + ' } else { Write-Output \'No jarvis.log found\' }'
            '"'
        )
        res = self._run_ssh(ps, timeout=12)
        return {
            "ok": res.get("ok", False),
            "logs": res.get("stdout", "") or res.get("stderr", "") or res.get("error", ""),
        }

    def pc_ssh_ensure_agent(self, restart: bool = False) -> dict[str, Any]:
        """Start or restart local_pc_agent.py (--text, port 8766) on the Windows PC via SSH."""
        pc_dir = self.config.pc_agent_dir
        kill_cmd = (
            'netstat -ano | Select-String \':8766 .*LISTENING\' | ForEach-Object { '
            '$pidVal = ($_ -split \'\\s+\')[-1]; if ($pidVal -match \'^\\d+$\') { Stop-Process -Id $pidVal -Force -ErrorAction SilentlyContinue } }; '
            if restart
            else ""
        )
        ps = (
            'powershell -NoProfile -Command "'
            '$listening = netstat -ano | Select-String \':8766 .*LISTENING\'; '
            + kill_cmd
            + ('if ($true) { ' if restart else 'if (-not $listening) { ')
            + '$t = schtasks /Run /TN JarvisPCAgent 2>&1; '
            + 'if ($LASTEXITCODE -ne 0) { '
            + 'Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine=\'\""'
            + pc_dir
            + '\\.venv\\Scripts\\python.exe\"" local_pc_agent.py --daemon\'; CurrentDirectory=\''
            + pc_dir
            + '\'} | Out-Null }; '
            + 'Start-Sleep -Seconds 4; '
            + 'Write-Output \'STARTED_PC_AGENT\' '
            + '} else { Write-Output \'ALREADY_RUNNING\' }'
            '"'
        )
        res = self._run_ssh(ps, timeout=20)
        out = res.get("stdout", "")
        return {
            "ok": res.get("ok", False),
            "action": "started" if "STARTED_PC_AGENT" in out else ("already_running" if "ALREADY_RUNNING" in out else "failed"),
            "output": out or res.get("stderr") or res.get("error", ""),
        }

    def pc_ssh_run(self, command: str, confirmed: bool = False) -> dict[str, Any]:
        """Run a PowerShell command on the Windows PC over SSH (Tier-3 confirmation for destructive commands)."""
        cmd = command.strip()
        if not cmd:
            return {"ok": False, "error": "Empty command"}
        if _DESTRUCTIVE_SSH_RE.search(cmd) and not confirmed:
            return {
                "ok": False,
                "requires_confirmation": True,
                "message": "Tier-3 confirmation required before running destructive PC command.",
            }
        escaped = cmd.replace('"', '\\"')
        return self._run_ssh(f'powershell -NoProfile -Command "{escaped}"', timeout=25)
