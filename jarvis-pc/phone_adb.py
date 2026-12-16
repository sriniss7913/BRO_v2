"""Wireless ADB tools for controlling and searching the Galaxy S24 from PC."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any


class PhoneADBTools:
    """Executes ADB commands over USB or wireless ADB (Tailscale/LAN) against the user's phone."""

    def __init__(self, target: str | None = None, shared_dir: Path | None = None) -> None:
        self.default_target = (target or os.getenv("PHONE_ADB_TARGET", "100.78.190.60:5555")).strip()
        self.shared_dir = shared_dir or (Path(__file__).resolve().parent.parent / "shared_files")
        self.adb_bin = self._find_adb()

    @staticmethod
    def _find_adb() -> str:
        found = shutil.which("adb")
        if found:
            return found
        win_default = Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "Sdk" / "platform-tools" / "adb.exe"
        if win_default.exists():
            return str(win_default)
        srini_default = Path(r"C:\Users\srini\AppData\Local\Android\Sdk\platform-tools\adb.exe")
        if srini_default.exists():
            return str(srini_default)
        return "adb"

    def _run(self, args: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.adb_bin, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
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

    def pull_file(self, phone_path: str, show_on_monitor: bool = False) -> dict[str, Any]:
        serial = self._ensure_device()
        if not serial:
            return {"ok": False, "error": f"Phone not reachable via ADB (tried {self.default_target})."}
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        dest = self.shared_dir / (Path(phone_path).name or "pulled_file")
        proc = self._run(["-s", serial, "pull", phone_path, str(dest)], timeout=45)
        ok = proc.returncode == 0 and dest.exists()
        shown = False
        if ok and show_on_monitor and hasattr(os, "startfile"):
            try:
                os.startfile(str(dest))  # type: ignore[attr-defined]
                shown = True
            except Exception:
                pass
        return {
            "ok": ok,
            "serial": serial,
            "local_path": str(dest) if ok else "",
            "shown": shown,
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

    def install_apk(self, apk_path: str) -> dict[str, Any]:
        serial = self._ensure_device()
        if not serial:
            return {"ok": False, "error": f"Phone not reachable via ADB (tried {self.default_target})."}
        proc = self._run(["-s", serial, "install", "-r", apk_path], timeout=90)
        return {
            "ok": proc.returncode == 0 and "Success" in proc.stdout,
            "serial": serial,
            "output": (proc.stdout or proc.stderr).strip(),
        }
