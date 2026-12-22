"""Wireless ADB tools for controlling and searching the Galaxy S24 from Raspberry Pi."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any


class PhoneADBTools:
    """Executes ADB commands over USB or wireless ADB (Tailscale/LAN) against the user's phone."""

    def __init__(self, target: str | None = None, shared_dir: Path | None = None) -> None:
        self.default_target = (target or os.getenv("PHONE_ADB_TARGET", "100.78.190.60:34695")).strip()
        self.shared_dir = shared_dir or (Path.home() / "shared")
        self.adb_bin = shutil.which("adb") or "adb"

    def _run(self, args: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.adb_bin, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _ensure_device(self, target: str | None = None) -> str | None:
        devs = self._run(["devices"], timeout=8).stdout
        lines = [ln.strip() for ln in devs.splitlines()[1:] if "\tdevice" in ln]
        if lines:
            return lines[0].split("\t")[0].strip()
        ep = (target or self.default_target).strip()
        if ep:
            self._run(["connect", ep], timeout=8)
            devs2 = self._run(["devices"], timeout=8).stdout
            lines2 = [ln.strip() for ln in devs2.splitlines()[1:] if "\tdevice" in ln]
            if lines2:
                return lines2[0].split("\t")[0].strip()
        return None

    def connect(self, target: str = "") -> dict[str, Any]:
        ep = (target or self.default_target).strip()
        proc = self._run(["connect", ep], timeout=10)
        serial = self._ensure_device(ep)
        return {
            "ok": serial is not None,
            "serial": serial or "",
            "output": (proc.stdout or proc.stderr).strip(),
        }

    def find_files(self, query: str, root: str = "/sdcard", limit: int = 25) -> dict[str, Any]:
        serial = self._ensure_device()
        if not serial:
            return {"ok": False, "error": f"Phone not reachable via ADB (tried {self.default_target})."}
        safe_q = query.replace("'", "").replace('"', "").strip()
        cmd = f"find {root} -maxdepth 5 -iname '*{safe_q}*' 2>/dev/null | head -n {max(1, min(limit, 60))}"
        proc = self._run(["-s", serial, "shell", cmd], timeout=25)
        files = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        return {"ok": True, "serial": serial, "count": len(files), "files": files}

    def pull_file(self, phone_path: str) -> dict[str, Any]:
        serial = self._ensure_device()
        if not serial:
            return {"ok": False, "error": f"Phone not reachable via ADB (tried {self.default_target})."}
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        dest = self.shared_dir / (Path(phone_path).name or "pulled_file")
        proc = self._run(["-s", serial, "pull", phone_path, str(dest)], timeout=45)
        ok = proc.returncode == 0 and dest.exists()
        return {
            "ok": ok,
            "serial": serial,
            "local_path": str(dest) if ok else "",
            "output": (proc.stdout or proc.stderr).strip(),
        }

    def shell(self, command: str) -> dict[str, Any]:
        serial = self._ensure_device()
        if not serial:
            return {"ok": False, "error": f"Phone not reachable via ADB (tried {self.default_target})."}
        proc = self._run(["-s", serial, "shell", command], timeout=25)
        return {
            "ok": proc.returncode == 0,
            "serial": serial,
            "stdout": proc.stdout[-3000:],
            "stderr": proc.stderr[-1500:],
        }

    def push_file_verified(self, local_path: str, filename: str = "") -> dict[str, Any]:
        src = Path(local_path)
        if not src.exists():
            return {"ok": False, "error_code": "local_file_missing", "error": f"Missing: {local_path}"}
        serial = self._ensure_device("100.78.190.60:34695")
        if not serial:
            return {"ok": False, "error_code": "adb_offline", "error": "Phone ADB unreachable (100.78.190.60:34695)"}
        fname = (filename or src.name).strip()
        remote_dir = "/sdcard/Download/BRO"
        remote_path = f"{remote_dir}/{fname}"
        self._run(["-s", serial, "shell", f"mkdir -p {remote_dir}"], timeout=10)
        push_p = self._run(["-s", serial, "push", str(src), remote_path], timeout=45)
        ls_p = self._run(["-s", serial, "shell", f"ls -l '{remote_path}'"], timeout=10)
        verified = push_p.returncode == 0 and ls_p.returncode == 0 and fname in (ls_p.stdout or "")
        if not verified:
            return {
                "ok": False,
                "error_code": "push_verification_failed",
                "error": (push_p.stderr or ls_p.stderr or "File missing after adb push").strip(),
            }
        return {"ok": True, "serial": serial, "remote_path": remote_path, "ls": ls_p.stdout.strip()}
