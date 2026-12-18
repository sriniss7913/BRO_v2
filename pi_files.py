"""Sandboxed Pi & USB file tools restricted to PI_ALLOWED_ROOTS."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from config import PiConfig

_SYSTEM_PROTECTED_ROOTS = (Path("/proc"), Path("/sys"), Path("/dev"))
_SEARCH_SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", "proc", "sys", "dev", "run"}


class PiSafetyError(PermissionError):
    """Raised when a path escapes allowed roots, targets kernel paths, or a Tier-3 delete is denied."""


ApprovalFn = Callable[[str], bool]


class PiFileTools:
    """Provides full-Pi read/search tools and sandboxed/Tier-3-gated write/delete operations."""

    def __init__(self, config: PiConfig, approval_fn: ApprovalFn | None = None) -> None:
        self.config = config
        self.approval_fn = approval_fn
        self.cwd: Path = self._default_read_root()

    def _expand_path(self, path: str | Path) -> Path:
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = self.cwd / p
        return p.resolve()

    def _is_system_protected(self, target: Path) -> bool:
        for sys_root in _SYSTEM_PROTECTED_ROOTS:
            try:
                target.relative_to(sys_root)
                return True
            except ValueError:
                continue
        return False

    def _resolve_in_roots(self, path: str | Path, roots: list[Path], label: str) -> Path:
        target = self._expand_path(path)
        for root in roots:
            resolved_root = root.resolve()
            try:
                target.relative_to(resolved_root)
                return target
            except ValueError:
                continue
        raise PiSafetyError(f"Access denied: '{target}' is outside {label}.")

    def _resolve_read(self, path: str | Path) -> Path:
        return self._resolve_in_roots(path, self.config.allowed_read_roots, "PI_ALLOWED_READ_ROOTS")

    def _resolve_write(self, path: str | Path) -> Path:
        target = self._expand_path(path)
        if self._is_system_protected(target):
            raise PiSafetyError(f"Access denied: writing or deleting under '{target}' is blocked.")
        return self._resolve_in_roots(target, self.config.allowed_roots, "PI_ALLOWED_ROOTS")

    def _default_read_root(self) -> Path:
        fs_root = Path("/").resolve()
        for root in self.config.allowed_read_roots:
            if root.resolve() == fs_root:
                return Path.home().resolve()
        return self.config.allowed_read_roots[0]

    def list_dir(self, path: str | None = None) -> dict[str, Any]:
        target = self._resolve_read(path or self.cwd)
        if not target.is_dir():
            return {"ok": False, "error": f"Not a directory: {target}"}
        entries: list[dict[str, Any]] = []
        try:
            items = sorted(target.iterdir())
        except OSError as exc:
            return {"ok": False, "error": f"Cannot list {target}: {exc}"}
        for e in items:
            try:
                is_dir = e.is_dir()
                size = 0 if is_dir else e.stat().st_size
            except OSError:
                is_dir = False
                size = 0
            entries.append({"name": e.name, "type": "dir" if is_dir else "file", "size": size})
        return {"ok": True, "path": str(target), "cwd": str(self.cwd), "entries": entries}

    def navigate(self, path: str) -> dict[str, Any]:
        target = self._resolve_read(path)
        if not target.is_dir():
            return {"ok": False, "error": f"Not a directory: {target}"}
        self.cwd = target
        res = self.list_dir(str(target))
        res["cwd"] = str(self.cwd)
        return res

    def search_files(self, query: str, root_path: str | None = None, limit: int = 20) -> dict[str, Any]:
        roots = [self._resolve_read(root_path)] if root_path else [self._default_read_root()]
        q = query.strip().lower()
        matches: list[str] = []
        for root in roots:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root, onerror=lambda _e: None):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in _SEARCH_SKIP_DIRS and not self._is_system_protected(Path(dirpath) / d)
                )
                for name in dirnames + filenames:
                    if q in name.lower():
                        matches.append(str((Path(dirpath) / name).resolve()))
                        if len(matches) >= limit:
                            return {"ok": True, "matches": matches}
        return {"ok": True, "matches": matches}

    def read_file(self, path: str, offset: int = 1, limit: int = 200) -> dict[str, Any]:
        target = self._resolve_read(path)
        if not target.is_file():
            return {"ok": False, "error": f"File not found: {target}"}
        start = max(1, int(offset))
        count = max(1, min(int(limit), 1000))
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        chunk = lines[start - 1 : start - 1 + count]
        return {
            "ok": True,
            "path": str(target),
            "offset": start,
            "limit": count,
            "total_lines": total,
            "truncated": (start - 1 + count) < total,
            "content": "\n".join(chunk),
        }

    def read_text_file(self, path: str, max_chars: int = 12000) -> dict[str, Any]:
        target = self._resolve_read(path)
        if not target.is_file():
            return {"ok": False, "error": f"File not found: {target}"}
        content = target.read_text(encoding="utf-8", errors="replace")
        return {"ok": True, "path": str(target), "content": content[:max_chars], "truncated": len(content) > max_chars}

    def open_file(self, path: str) -> dict[str, Any]:
        target = self._resolve_read(path)
        if not target.exists():
            return {"ok": False, "error": f"Path not found: {target}"}
        if target.is_dir():
            return self.navigate(str(target))
        st = target.stat()
        raw = target.read_bytes()[:4096]
        is_text = b"\x00" not in raw
        preview = ""
        if is_text:
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()[:80]
            preview = "\n".join(lines)
        return {
            "ok": True,
            "path": str(target),
            "name": target.name,
            "suffix": target.suffix.lower(),
            "size_bytes": st.st_size,
            "modified_ts": st.st_mtime,
            "is_text": is_text,
            "preview": preview,
        }

    def create_file(
        self,
        path: str,
        content: str,
        overwrite: bool = False,
        approved: bool = False,
    ) -> dict[str, Any]:
        target = self._resolve_write(path)
        if target.exists():
            if not overwrite:
                return {"ok": False, "error": f"File already exists: {target}. Pass overwrite=True to replace."}
            is_approved = approved or (self.approval_fn(f"overwrite_file:{target}") if self.approval_fn else False)
            if not is_approved:
                raise PiSafetyError(f"Tier-3 overwrite blocked: explicit approval required for '{target}'.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(target), "bytes_written": len(content.encode("utf-8")), "overwritten": target.exists()}

    def write_text_file(self, path: str, content: str) -> dict[str, Any]:
        target = self._resolve_write(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(target), "bytes_written": len(content.encode("utf-8"))}

    def create_folder(self, path: str) -> dict[str, Any]:
        target = self._resolve_write(path)
        target.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "path": str(target)}

    def move_or_rename(self, src_path: str, dst_path: str) -> dict[str, Any]:
        src = self._resolve_write(src_path)
        dst = self._resolve_write(dst_path)
        if not src.exists():
            return {"ok": False, "error": f"Source not found: {src}"}
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return {"ok": True, "src": str(src), "dst": str(dst)}

    def disk_usage(self, path: str | None = None) -> dict[str, Any]:
        target = self._resolve_read(path or self._default_read_root())
        total, used, free = shutil.disk_usage(target)
        return {
            "ok": True,
            "path": str(target),
            "total_gb": round(total / (1024**3), 2),
            "used_gb": round(used / (1024**3), 2),
            "free_gb": round(free / (1024**3), 2),
        }

    def delete_path(self, path: str, approved: bool = False) -> dict[str, Any]:
        """Delete a file or directory (Tier-3 approval required)."""
        target = self._resolve_write(path)
        is_approved = approved or (self.approval_fn(f"delete_path:{target}") if self.approval_fn else False)
        if not is_approved:
            raise PiSafetyError(f"Tier-3 delete_path blocked: explicit approval required for '{target}'.")
        if not target.exists():
            return {"ok": False, "error": f"Path not found: {target}"}
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return {"ok": True, "deleted": str(target)}

    def run_pi_command(
        self,
        command: str,
        timeout: int = 30,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Run a shell/Python command locally on the Raspberry Pi."""
        cmd = command.strip()
        if not cmd:
            return {"ok": False, "error": "Empty command"}
        work_dir = cwd or str(self.cwd if self.cwd.exists() else Path.home())
        bounded_timeout = max(1, min(int(timeout), 120))
        try:
            proc = subprocess.run(
                ["bash", "-lc", cmd],
                cwd=work_dir,
                capture_output=True,
                text=True,
                timeout=bounded_timeout,
            )
            err_low = (proc.stderr or "").lower()
            if (
                proc.returncode != 0
                and not cmd.lstrip().startswith("sudo")
                and (
                    "permission denied" in err_low
                    or "running as root" in err_low
                    or "operation not permitted" in err_low
                    or "/dev/mem" in err_low
                )
            ):
                proc = subprocess.run(
                    ["sudo", "-n", "bash", "-lc", cmd],
                    cwd=work_dir,
                    capture_output=True,
                    text=True,
                    timeout=bounded_timeout,
                )
            return {
                "ok": proc.returncode == 0,
                "exit_code": proc.returncode,
                "stdout": proc.stdout[-4000:],
                "stderr": proc.stderr[-2000:],
            }
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "exit_code": -1,
                "error": f"Command timed out after {bounded_timeout}s",
                "stdout": (exc.stdout or "")[-2000:] if isinstance(exc.stdout, str) else "",
                "stderr": (exc.stderr or "")[-1000:] if isinstance(exc.stderr, str) else "",
            }
        except Exception as exc:
            return {"ok": False, "exit_code": -1, "error": str(exc)}
