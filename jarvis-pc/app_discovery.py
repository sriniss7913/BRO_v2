"""Windows Session 0/1 detection and installed desktop app / F:\\BRO project discovery."""

from __future__ import annotations

import ctypes
import os
import shutil
from pathlib import Path
from typing import Any

_CACHE: dict[str, Any] = {
    "apps": {},
    "projects": [],
    "scanned_at": 0.0,
}


def get_windows_session_info() -> tuple[str, int]:
    """Return ('interactive_session_1' | 'service_session_0', session_id)."""
    try:
        sid = ctypes.c_uint(0)
        ok = ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
        if ok:
            val = int(sid.value)
            return ("interactive_session_1" if val >= 1 else "service_session_0"), val
    except Exception:
        pass
    return ("interactive_session_1", 1)


def discover_apps_and_projects(force: bool = False) -> dict[str, Any]:
    import time

    if not force and _CACHE["apps"] and (time.time() - _CACHE["scanned_at"] < 600):
        return _CACHE

    apps: dict[str, str] = {}
    local_app = Path(os.getenv("LOCALAPPDATA", ""))
    prog_files = [
        Path(os.getenv("ProgramFiles", r"C:\Program Files")),
        Path(os.getenv("ProgramFiles(x86)", r"C:\Program Files (x86)")),
    ]
    if local_app.exists():
        progs = local_app / "Programs"
        if progs.exists():
            for exe in progs.glob("*/*.exe"):
                apps.setdefault(exe.stem.lower(), str(exe))
            for exe in progs.glob("*.exe"):
                apps.setdefault(exe.stem.lower(), str(exe))

    for pf in prog_files:
        if pf.exists():
            for exe in pf.glob("*/*.exe"):
                apps.setdefault(exe.stem.lower(), str(exe))

    start_menus = [
        Path(os.getenv("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.getenv("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    for sm in start_menus:
        if sm.exists():
            for lnk in sm.rglob("*.lnk"):
                apps.setdefault(lnk.stem.lower(), str(lnk))

    for cli in ("antigravity", "agy", "code", "python", "node", "git", "chrome", "msedge"):
        found = shutil.which(cli)
        if found:
            apps.setdefault(cli, found)

    projects: list[str] = []
    bro_root = Path(r"F:\BRO")
    if bro_root.exists():
        for child in sorted(bro_root.iterdir()):
            if child.is_dir():
                projects.append(str(child))

    _CACHE["apps"] = apps
    _CACHE["projects"] = projects
    _CACHE["scanned_at"] = time.time()
    return _CACHE


def resolve_app_path(query: str) -> str | None:
    q = (query or "").strip().lower()
    if not q:
        return None
    data = discover_apps_and_projects()
    apps: dict[str, str] = data["apps"]
    if q in apps:
        return apps[q]
    for k, v in apps.items():
        if q in k or k in q:
            return v
    return None


def build_pc_device_manifest(session_type: str | None = None, max_tool_steps: int = 12) -> dict[str, Any]:
    """Return live Windows PC device manifest for WS handshake and /health."""
    if not session_type:
        session_type, _ = get_windows_session_info()
    home = os.path.expanduser("~")
    return {
        "os": "windows",
        "session_type": session_type,
        "paths": {
            "home": home,
            "Downloads": str(Path(home) / "Downloads"),
            "Desktop": str(Path(home) / "Desktop"),
            "shared_files": r"F:\BRO\shared_files",
            "pc_worker_repo": r"F:\BRO\jarvis-pc",
        },
        "supported_file_actions": ["list_dir", "read_preview", "move", "rename", "copy"],
        "routes": ["/health", "/chat", "/files/manage", "/files/read_document", "/files/scan", "/files/upload"],
        "max_tool_steps": max_tool_steps,
    }
