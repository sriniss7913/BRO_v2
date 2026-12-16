"""Sandboxed autonomous & Antigravity (`agy`) project builder (`D:\\BRO_Workspace` or `F:\\BRO\\BRO_Workspace`)."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

from antigravity_supervisor import AntigravitySupervisor
from config import JarvisConfig
from file_bridge import PiFileBridge
from ws_client import PiWebSocketClient


class ProjectBuilder:
    """Builds, tests, and verifies scripts/apps inside a sandboxed project workspace."""

    def __init__(
        self,
        config: JarvisConfig,
        genai_client: Any,
        ws_client: PiWebSocketClient,
        file_bridge: PiFileBridge,
    ) -> None:
        self.config = config
        self.client = genai_client
        self.ws_client = ws_client
        self.file_bridge = file_bridge
        self.agy = AntigravitySupervisor(config)
        self.workspace_root = config.bro_workspace_dir
        self.workspace_root.mkdir(parents=True, exist_ok=True)

    def _project_dir(self, project_name: str) -> Path:
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", project_name.strip()).strip("_") or "bro_project"
        target = (self.workspace_root / slug).resolve()
        root = self.workspace_root.resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"Invalid project_name: {project_name!r}")
        target.mkdir(parents=True, exist_ok=True)
        return target

    async def build(
        self,
        project_name: str,
        spec: str,
        mode: str = "autonomous",
        test_command: str = "",
        session_id: str = "default",
        job_id: str = "",
        upload_zip: bool = True,
    ) -> dict[str, Any]:
        proj_dir = self._project_dir(project_name)
        await self.ws_client.emit_step(session_id, job_id, "plan", f"Preparing {proj_dir.name}", f"mode={mode}")

        if mode == "agy":
            spec_file = proj_dir / "SPEC.md"
            spec_file.write_text(f"# {project_name}\n\n{spec.strip()}\n", encoding="utf-8")
            await self.ws_client.emit_step(session_id, job_id, "running_script", "Running Antigravity (`agy`) handoff", str(spec_file))
            res = await asyncio.to_thread(self.agy.run_agy_task, f"Read SPEC.md and build {project_name}: {spec}", str(proj_dir))
            await self.ws_client.emit_step(session_id, job_id, "completed" if res.get("ok") else "error", "Antigravity build finished", str(res.get("summary", ""))[:200])
            return {"ok": bool(res.get("ok")), "mode": "agy", "project_dir": str(proj_dir), "result": res}

        # Direct autonomous build (max 5 verification iterations)
        if self.client is None:
            return {"ok": False, "error": "Gemini client not configured for autonomous build."}

        last_error = ""
        files_written: list[str] = []
        test_out = ""
        passed = False

        for iteration in range(1, 6):
            await self.ws_client.emit_step(session_id, job_id, "running_script", f"Build iteration {iteration}/5", f"Scaffolding in {proj_dir.name}")
            prompt = (
                f"You are an autonomous software engineer working inside `{proj_dir}`.\n"
                f"Goal: {spec}\n"
                + (f"Previous test/run error to fix:\n{last_error[-2500:]}\n" if last_error else "")
                + 'Return STRICT JSON only: {"files": [{"path": "relative/path.py", "content": "..."}], "test_command": "python -m pytest -q or python main.py"}'
            )
            try:
                from google.genai import types

                resp = await asyncio.to_thread(
                    self.client.models.generate_content,
                    model=self.config.gemini_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.2, response_mime_type="application/json"),
                )
                plan = json.loads((resp.text or "{}").strip())
            except Exception as exc:
                last_error = f"LLM scaffold error: {exc}"
                continue

            files_written = []
            for item in plan.get("files", []):
                rel = str(item.get("path") or "").strip().lstrip("/\\")
                if not rel or ".." in Path(rel).parts:
                    continue
                dest = (proj_dir / rel).resolve()
                if proj_dir.resolve() not in dest.parents and dest != proj_dir.resolve():
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(str(item.get("content") or ""), encoding="utf-8")
                files_written.append(rel)

            cmd = (test_command or str(plan.get("test_command") or "")).strip()
            if not cmd:
                passed = bool(files_written)
                break

            await self.ws_client.emit_step(session_id, job_id, "testing", f"Testing ({iteration}/5)", cmd)
            proc = await asyncio.to_thread(
                subprocess.run,
                cmd,
                cwd=str(proj_dir),
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
            test_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            if proc.returncode == 0:
                passed = True
                break
            last_error = f"Command `{cmd}` exited {proc.returncode}:\n{test_out}"

        artifacts: list[dict[str, Any]] = []
        if upload_zip and files_written:
            await self.ws_client.emit_step(session_id, job_id, "syncing_artifact", "Syncing project artifact to tonypi", proj_dir.name)
            zip_path = self.workspace_root / f"{proj_dir.name}.zip"
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in proj_dir.rglob("*"):
                    if p.is_file() and ".venv" not in p.parts:
                        zf.write(p, p.relative_to(proj_dir))
            up = await self.file_bridge.upload_artifact(zip_path)
            if up.get("ok"):
                artifacts.append({"file_id": up.get("file_id"), "download_url": up.get("download_url"), "filename": zip_path.name})

        await self.ws_client.emit_step(
            session_id,
            job_id,
            "completed" if passed else "error",
            f"Build {'passed' if passed else 'finished with errors'}",
            f"files={len(files_written)}",
        )
        return {
            "ok": passed,
            "mode": "autonomous",
            "project_dir": str(proj_dir),
            "files": files_written,
            "test_output": test_out[-2000:],
            "error": "" if passed else last_error[-1000:],
            "artifacts": artifacts,
        }
