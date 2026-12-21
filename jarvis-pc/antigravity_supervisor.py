"""Antigravity (`agy`) CLI supervisor with pytest/ruff auto-feedback loop."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import JarvisConfig
from safety import SafetyError


class AntigravitySupervisor:
    """Invokes local `agy` CLI on target repos and verifies with pytest + ruff."""

    def __init__(self, config: JarvisConfig) -> None:
        self.config = config
        self._jobs: dict[str, dict[str, Any]] = {}
        self._jobs_dir = Path.home() / ".jarvis_pc" / "agy_jobs"
        self._jobs_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _resolve_agy_bin() -> str | None:
        found = shutil.which("agy")
        if found:
            return found
        fallback = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
        return str(fallback) if fallback.is_file() else None

    def list_projects(self) -> list[dict[str, Any]]:
        return [
            {
                "name": p.name,
                "path": str(p),
                "exists": p.is_dir(),
            }
            for p in self.config.allowed_workspaces
        ]

    def start_async_job(
        self,
        repo_path: str | Path,
        task_prompt: str,
        conversation_id: str | None = None,
        mode: str = "accept-edits",
    ) -> dict[str, Any]:
        """Launch `agy -p ... --output-format json` detached in the background."""
        target = Path(repo_path).expanduser().resolve()
        if not self.config.is_path_in_workspace(target):
            raise SafetyError(f"Repository path outside ALLOWED_WORKSPACES: {target}")
        if not target.is_dir():
            return {"ok": False, "error": f"Directory does not exist: {target}"}

        agy_bin = self._resolve_agy_bin()
        if not agy_bin:
            return {"ok": False, "error": "agy CLI binary not found on jarvis-pc."}

        job_id = f"agy_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        log_path = self._jobs_dir / f"{job_id}.log"

        cmd = [
            agy_bin,
            "-p",
            task_prompt,
            "--output-format",
            "json",
            "--mode",
            mode or "accept-edits",
            "--dangerously-skip-permissions",
        ]
        if conversation_id and conversation_id.strip():
            cmd.extend(["--conversation", conversation_id.strip()])

        env = os.environ.copy()
        env["AGY_CLI_NONINTERACTIVE_HEADLESS"] = "true"
        env["PYTHONUTF8"] = "1"

        log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            cwd=str(target),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=creationflags,
        )

        self._jobs[job_id] = {
            "job_id": job_id,
            "pid": proc.pid,
            "proc": proc,
            "log_fh": log_fh,
            "log_path": log_path,
            "repo_path": str(target),
            "project_name": target.name,
            "prompt": task_prompt,
            "conversation_id": (conversation_id or "").strip() or None,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "running",
            "returncode": None,
        }
        return {
            "ok": True,
            "job_id": job_id,
            "pid": proc.pid,
            "repo_path": str(target),
            "project_name": target.name,
            "status": "running",
            "started_at": self._jobs[job_id]["started_at"],
        }

    def get_job_status(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if not job:
            return {"ok": False, "error": f"Unknown AGY job_id: {job_id}"}

        proc: subprocess.Popen[Any] = job["proc"]
        rc = proc.poll()
        if rc is None:
            status = "running" if job["status"] != "stopped" else "stopped"
        else:
            if job.get("log_fh") and not job["log_fh"].closed:
                try:
                    job["log_fh"].close()
                except Exception:
                    pass
            if job["status"] == "stopped":
                status = "stopped"
            else:
                status = "completed" if rc == 0 else "failed"
            job["status"] = status
            job["returncode"] = rc

        log_path: Path = job["log_path"]
        raw_log = ""
        if log_path.is_file():
            try:
                raw_log = log_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                raw_log = ""

        tail = raw_log[-3000:] if raw_log else ""
        parsed_reply = ""
        new_conv_id = job.get("conversation_id")
        if status in ("completed", "failed") and raw_log.strip():
            for line in reversed(raw_log.strip().splitlines()):
                line_s = line.strip()
                if line_s.startswith("{") and line_s.endswith("}"):
                    try:
                        obj = json.loads(line_s)
                        parsed_reply = (
                            obj.get("result")
                            or obj.get("response")
                            or obj.get("text")
                            or obj.get("message")
                            or ""
                        )
                        cid = obj.get("conversation_id") or obj.get("conversationId") or obj.get("session_id")
                        if cid:
                            new_conv_id = str(cid)
                            job["conversation_id"] = new_conv_id
                        break
                    except Exception:
                        pass

        diff_stat = ""
        if status in ("completed", "failed"):
            try:
                dp = subprocess.run(
                    ["git", "diff", "--stat"],
                    cwd=job["repo_path"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    check=False,
                )
                if dp.returncode == 0:
                    diff_stat = dp.stdout.strip()
            except Exception:
                pass

        return {
            "ok": True,
            "job_id": job_id,
            "pid": job["pid"],
            "repo_path": job["repo_path"],
            "project_name": job["project_name"],
            "status": status,
            "returncode": rc,
            "started_at": job["started_at"],
            "conversation_id": new_conv_id,
            "reply": parsed_reply or tail[-2000:],
            "log_tail": tail,
            "diff_stat": diff_stat,
        }

    def stop_job(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if not job:
            return {"ok": False, "error": f"Unknown AGY job_id: {job_id}"}
        proc: subprocess.Popen[Any] = job["proc"]
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        job["status"] = "stopped"
        if job.get("log_fh") and not job["log_fh"].closed:
            try:
                job["log_fh"].close()
            except Exception:
                pass
        return {"ok": True, "job_id": job_id, "status": "stopped"}

    def _run_tool(self, args: list[str], cwd: Path, timeout_sec: int = 120) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )

    @staticmethod
    def _run_agy_sdk(prompt: str, cwd: Path) -> tuple[int, str]:
        """Run a coding/automation task via the `google-antigravity` Python SDK."""
        from google.antigravity import Agent, CapabilitiesConfig, LocalAgentConfig

        async def _exec() -> str:
            cfg = LocalAgentConfig(
                system_instructions=(
                    f"Working directory: {cwd}. Implement the requested change cleanly, "
                    "verify tests/builds, and summarize what was done."
                ),
                capabilities=CapabilitiesConfig(),
                working_directory=str(cwd),
            )
            chunks: list[str] = []
            async with Agent(cfg) as agent:
                resp = await agent.chat(prompt)
                async for tok in resp:
                    chunks.append(str(tok))
            return "".join(chunks).strip()

        try:
            out = asyncio.run(_exec())
            return 0, out
        except Exception as exc:
            return 1, str(exc)

    def run_task(self, repo_path: str | Path, task_prompt: str) -> dict[str, Any]:
        """
        Run `agy` (CLI or `google-antigravity` Python SDK) on `repo_path` with `task_prompt`,
        then run `ruff check` and `pytest`.
        """
        target = Path(repo_path).expanduser().resolve()
        if not self.config.is_path_in_workspace(target):
            raise SafetyError(f"Repository path outside ALLOWED_WORKSPACES: {target}")
        if not target.is_dir():
            return {"ok": False, "error": f"Directory does not exist: {target}"}

        max_retries = self.config.agy_max_retries
        current_prompt = task_prompt
        history: list[dict[str, Any]] = []

        for attempt in range(1, max_retries + 1):
            agy_output = ""
            try:
                agy_proc = self._run_tool(["agy", "run", current_prompt], cwd=target, timeout_sec=300)
                agy_rc = agy_proc.returncode
                agy_output = agy_proc.stdout
            except FileNotFoundError:
                agy_rc, agy_output = self._run_agy_sdk(current_prompt, target)

            ruff_proc = self._run_tool(["ruff", "check", "."], cwd=target, timeout_sec=60)
            pytest_proc = self._run_tool(["pytest", "-q"], cwd=target, timeout_sec=180)

            passed = ruff_proc.returncode == 0 and pytest_proc.returncode == 0
            attempt_record = {
                "attempt": attempt,
                "agy_returncode": agy_rc,
                "agy_output": agy_output[-1000:],
                "ruff_returncode": ruff_proc.returncode,
                "pytest_returncode": pytest_proc.returncode,
                "passed": passed,
            }
            history.append(attempt_record)

            if passed:
                return {
                    "ok": True,
                    "attempts": attempt,
                    "history": history,
                    "pytest_output": pytest_proc.stdout.strip(),
                }

            feedback_parts = []
            if ruff_proc.returncode != 0:
                feedback_parts.append(f"RUFF ERRORS:\n{ruff_proc.stdout}\n{ruff_proc.stderr}")
            if pytest_proc.returncode != 0:
                feedback_parts.append(f"PYTEST FAILURES:\n{pytest_proc.stdout}\n{pytest_proc.stderr}")
            feedback = "\n\n".join(feedback_parts)[:4000]
            current_prompt = (
                f"Original task: {task_prompt}\n\n"
                f"Verification failed on attempt {attempt}. Fix these issues:\n{feedback}"
            )

        return {
            "ok": False,
            "error": f"Verification still failing after {max_retries} attempts.",
            "history": history,
        }

    @staticmethod
    def _iter_python_files(root: Path) -> list[Path]:
        skip_dirs = {".venv", "__pycache__", ".pytest_cache", "data", ".git"}
        py_files: list[Path] = []
        for path in root.rglob("*.py"):
            if any(part in skip_dirs for part in path.relative_to(root).parts):
                continue
            if path.is_file():
                py_files.append(path)
        return py_files

    def _create_backup_snapshot(self, target: Path) -> Path:
        """Back up all .py files under target into data/backups/<timestamp>/ (and git tag if git repo)."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        backup_dir = self.config.data_dir / "backups" / stamp
        backup_dir.mkdir(parents=True, exist_ok=True)

        for src in self._iter_python_files(target):
            rel = src.relative_to(target)
            dst = backup_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

        if (target / ".git").exists():
            try:
                self._run_tool(["git", "tag", f"jarvis-backup-{stamp}"], cwd=target, timeout_sec=15)
            except Exception:
                pass

        return backup_dir

    def _restore_backup_snapshot(self, target: Path, backup_dir: Path) -> None:
        """Restore backed-up .py files and remove any newly introduced .py files."""
        backed_up_rels = {
            p.relative_to(backup_dir)
            for p in backup_dir.rglob("*.py")
            if p.is_file()
        }
        for current in self._iter_python_files(target):
            rel = current.relative_to(target)
            if rel not in backed_up_rels:
                current.unlink(missing_ok=True)

        for rel in backed_up_rels:
            src = backup_dir / rel
            dst = target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    def self_upgrade(
        self,
        feature_request: str,
        target_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """
        Safely upgrade Jarvis using `agy`:
        1. Verify target_dir is inside ALLOWED_WORKSPACES.
        2. Create a rollback backup snapshot.
        3. Run `agy` with instructions to implement, add unit tests, and run pytest.
        4. Independently run pytest; roll back automatically on any failure.
        """
        target = Path(target_dir or self.config.base_dir).expanduser().resolve()
        if not self.config.is_path_in_workspace(target):
            raise SafetyError(f"Upgrade target outside ALLOWED_WORKSPACES: {target}")

        backup_dir = self._create_backup_snapshot(target)
        upgrade_prompt = (
            f"Implement the following upgrade in {target}:\n{feature_request}\n\n"
            "Requirements: preserve all existing safety/camera/voice/memory behavior, "
            "add unit tests covering the new behavior, and run pytest until all tests pass."
        )

        agy_result = self.run_task(target, upgrade_prompt)
        if not agy_result.get("ok"):
            self._restore_backup_snapshot(target, backup_dir)
            return {
                "ok": False,
                "rolled_back": True,
                "restart_required": False,
                "backup_dir": str(backup_dir),
                "error": agy_result.get("error", "agy upgrade task failed."),
            }

        pytest_proc = self._run_tool(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=target,
            timeout_sec=180,
        )
        if pytest_proc.returncode != 0:
            self._restore_backup_snapshot(target, backup_dir)
            return {
                "ok": False,
                "rolled_back": True,
                "restart_required": False,
                "backup_dir": str(backup_dir),
                "error": f"Independent pytest verification failed:\n{pytest_proc.stdout}\n{pytest_proc.stderr}".strip(),
            }

        return {
            "ok": True,
            "rolled_back": False,
            "restart_required": True,
            "exit_code": 42,
            "backup_dir": str(backup_dir),
            "pytest_output": pytest_proc.stdout.strip(),
        }
