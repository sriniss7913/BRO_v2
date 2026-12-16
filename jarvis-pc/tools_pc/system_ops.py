"""Safe PowerShell/CMD execution, app launcher, Docker/process status, and scoped file ops."""

from __future__ import annotations

import os
import re
import subprocess
import webbrowser
from pathlib import Path
from typing import Any

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore[assignment]

from config import JarvisConfig
from safety import SafetyGate


class SystemOpsTools:
    """Executes OS, process, Docker, and workspace-scoped file operations safely."""

    def __init__(self, config: JarvisConfig, safety: SafetyGate) -> None:
        self.config = config
        self.safety = safety

    @staticmethod
    def _guard_broad_scan(command: str) -> str:
        """Cap unbounded PowerShell -Recurse directory scans so they don't time out."""
        if re.search(r"\b(get-childitem|gci|dir|ls)\b", command, re.IGNORECASE) and re.search(
            r"-recurse\b", command, re.IGNORECASE
        ):
            guarded = command
            if not re.search(r"-depth\b", guarded, re.IGNORECASE):
                guarded = re.sub(r"(-recurse\b)", r"\1 -Depth 4", guarded, count=1, flags=re.IGNORECASE)
            if not re.search(r"-exclude\b", guarded, re.IGNORECASE):
                guarded = re.sub(
                    r"(-recurse\b)",
                    r"\1 -Exclude 'Windows','Program Files','Program Files (x86)','node_modules','.venv','.git'",
                    guarded,
                    count=1,
                    flags=re.IGNORECASE,
                )
            return guarded
        return command

    def run_shell(self, command: str, shell: str = "powershell", timeout_sec: int = 30) -> dict[str, Any]:
        """Execute a PowerShell or CMD command after passing the safety gate."""
        self.safety.assert_command_allowed(command)

        if shell.lower() == "cmd":
            args = ["cmd.exe", "/c", command]
        else:
            safe_cmd = self._guard_broad_scan(command)
            args = ["powershell.exe", "-NoProfile", "-Command", safe_cmd]

        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "returncode": -1,
                "stdout": "",
                "stderr": f"Command timed out after {timeout_sec}s. Narrow the directory or depth.",
            }
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }

    def launch_app(self, target: str) -> dict[str, Any]:
        """Launch a local application or file via os.startfile / Popen."""
        if os.name == "nt":
            os.startfile(target)  # type: ignore[attr-defined]
        else:
            subprocess.Popen([target])
        return {"ok": True, "launched": target}

    def open_url(self, url: str) -> dict[str, Any]:
        """Open a website, Google Maps link, or URL in the default browser."""
        cleaned = url.strip()
        if not cleaned:
            return {"ok": False, "error": "URL cannot be empty."}
        if not cleaned.startswith(("http://", "https://")):
            cleaned = f"https://{cleaned}"
        opened = webbrowser.open(cleaned)
        return {"ok": bool(opened), "url": cleaned}

    def get_system_status(self, top_n: int = 8) -> dict[str, Any]:
        """Return CPU/RAM usage, top processes, and Docker container status if available."""
        status: dict[str, Any] = {}
        if psutil is not None:
            status["cpu_percent"] = psutil.cpu_percent(interval=0.2)
            mem = psutil.virtual_memory()
            status["memory_percent"] = mem.percent
            procs = []
            for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"]):
                try:
                    procs.append(p.info)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            procs.sort(key=lambda x: x.get("memory_percent") or 0.0, reverse=True)
            status["top_processes"] = procs[:top_n]
        else:
            status["psutil"] = "not installed"

        try:
            docker_proc = subprocess.run(
                ["docker", "ps", "--format", "{{.Names}} ({{.Status}})"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if docker_proc.returncode == 0:
                containers = [line.strip() for line in docker_proc.stdout.splitlines() if line.strip()]
                status["docker_containers"] = containers
        except FileNotFoundError:
            status["docker_containers"] = []

        return status

    def read_file(self, path: str, max_chars: int = 12000) -> dict[str, Any]:
        """Read a file safely."""
        target = Path(path).expanduser().resolve()
        if not target.is_file():
            return {"ok": False, "error": f"File not found: {target}"}
        content = target.read_text(encoding="utf-8", errors="replace")
        truncated = len(content) > max_chars
        return {
            "ok": True,
            "path": str(target),
            "truncated": truncated,
            "content": content[:max_chars],
        }

    def write_file(self, path: str, content: str) -> dict[str, Any]:
        """Write a file, enforcing workspace scoping via SafetyGate."""
        target = Path(path).expanduser().resolve()
        self.safety.assert_write_allowed(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(target), "bytes_written": len(content.encode("utf-8"))}
