"""Main PC orchestrator connecting Gemini (google-genai), memory, skills, safety, voice, and HUD."""

from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

from google import genai
from google.genai import types

from antigravity_supervisor import AntigravitySupervisor
from autonomy.knowledge_engine import KnowledgeEngine
from autonomy.mcp_client import MCPClientManager
from autonomy.proactive_daemon import ProactiveDaemon
from autonomy.router_and_guard import AuditLogger, BudgetAndCircuitBreaker, ModelRouter
from autonomy.task_runner import TaskRunner
from config import JarvisConfig, get_config
from hud import JarvisHUD
from logging_setup import setup_logging
from memory_engine import MemoryEngine
from phone_adb import PhoneADBTools
from safety import ApprovalRequest, SafetyError, SafetyGate, SafetyTier
from skill_manager import SkillManager
from tools_pc.browser_ops import BrowserOpsTools
from tools_pc.camera_stream import CameraStreamManager
from tools_pc.desktop_ops import DesktopOpsTools
from tools_pc.gui_vision import GuiVisionTools
from tools_pc.lan_devices import LanDeviceTools
from tools_pc.system_ops import SystemOpsTools
from tools_pc.youtube_media import YouTubeMediaTools
from voice_engine import StreamingSentenceTTS, VoiceEngine
from analyzer import DeepAnalyzer
from builder import ProjectBuilder
from file_bridge import PiFileBridge
from idle_guard import IdleAutoSleepGuard
from ws_client import PiLogForwarder, PiWebSocketClient

logger = logging.getLogger(__name__)
RESTART_EXIT_CODE = 42


class LocalPCAgent:
    """Standalone Jarvis PC orchestrator."""

    def __init__(self, config: JarvisConfig | None = None, enable_hud: bool = True) -> None:
        self.config = config or get_config()
        self.session_id = str(uuid.uuid4())

        self.hud = JarvisHUD(enabled=enable_hud)
        self.safety = SafetyGate(
            self.config,
            approval_callback=self.hud.request_approval if enable_hud else None,
        )
        self.memory = MemoryEngine(self.config)
        self.skills = SkillManager(self.config)
        self.voice = VoiceEngine(self.config)

        # PC Tools
        self.youtube = YouTubeMediaTools()
        self.sys_ops = SystemOpsTools(self.config, self.safety)
        self.gui = GuiVisionTools()
        self.lan = LanDeviceTools()
        self.camera = CameraStreamManager(
            self.config,
            self.safety,
            on_state_change=self.hud.set_camera_live,
        )
        self.agy = AntigravitySupervisor(self.config)
        self.phone_adb = PhoneADBTools()

        self.client = genai.Client(api_key=self.config.gemini_api_key) if self.config.gemini_api_key else None
        self._progress_state: dict[str, dict[str, Any]] = {}
        self._active_turn_id: str | None = None
        self.active_llm_provider: str = "gemini"
        from deepseek_pc import DeepSeekPCClient
        self.deepseek_pc = DeepSeekPCClient()
        self._outbound_files: dict[str, dict[str, Any]] = {}
        self._turn_attachments: dict[str, list[dict[str, Any]]] = {}

        # tonypi Hub Bridge, Builder, Analyzer & Idle Auto-Sleep Guard
        self.file_bridge = PiFileBridge(self.config.pi_agent_url, self.config.pc_worker_token)
        self.log_forwarder = PiLogForwarder(self.config.pi_agent_url, self.config.pc_worker_token)
        self.ws_client = PiWebSocketClient(
            self.config.pi_agent_url,
            self.config.pc_worker_token,
            explicit_ws_url=self.config.pi_ws_url,
            on_command=self.handle_ws_command,
            on_config_sync=self.apply_config_sync,
        )
        self.idle_guard = IdleAutoSleepGuard(
            base_dir=self.config.base_dir,
            workspace_dir=self.config.bro_workspace_dir,
            ws_client=self.ws_client,
            log_forwarder=self.log_forwarder,
            idle_minutes=self.config.idle_sleep_minutes,
            enabled=self.config.idle_sleep_enabled,
        )
        self.builder = ProjectBuilder(self.config, self.client, self.ws_client, self.file_bridge)
        self.analyzer = DeepAnalyzer(self.config, self.client, self.ws_client, self.file_bridge)

        # Autonomy Modules
        self.audit = AuditLogger(self.config.audit_log_file)
        self.router = ModelRouter(self.config)
        self.budget = BudgetAndCircuitBreaker(self.config, self.memory, self.audit)
        self.knowledge = KnowledgeEngine(self.config, self.memory)
        self.browser = BrowserOpsTools(self.config, self.safety, self.memory)
        self.desktop = DesktopOpsTools(self.config, self.safety, self.memory)
        self.mcp_client = MCPClientManager(self.config, self.safety)
        self.task_runner = TaskRunner(
            config=self.config,
            memory=self.memory,
            safety=self.safety,
            router=self.router,
            budget=self.budget,
            audit=self.audit,
            tool_provider=lambda: {fn.__name__: fn for fn in self._get_tool_callables()},
            tier_classifier=self.classify_tool_tier,
            client=self.client,
        )
        self.daemon = ProactiveDaemon(
            config=self.config,
            memory=self.memory,
            budget=self.budget,
            audit=self.audit,
            goal_runner=lambda g: self.task_runner.run_autonomous_task(g),
        )

        self.live_mic_muted: bool = False
        self._pending_auto_mute_on_media: bool = False
        self._pending_end_live_session: bool = False
        self.restart_requested: bool = False
        self._chat_history: list[types.Content] = []

    def _record_file_action(self, action: str, path: str | Path, summary: str = "") -> None:
        """Persist created/modified/opened file paths into file_artifacts, FTS5, and MEMORY.md."""
        artifact = self.memory.record_file_artifact(path, action, summary=summary)
        self.memory.log_message(
            self.session_id,
            "system",
            f"[FILE_ACTION] action={action} filename={artifact['filename']} path={artifact['full_path']}",
        )
        self.memory.append_memory("memory", f"File {action}: {artifact['filename']} (`{artifact['full_path']}`)")
        logger.info("Recorded file artifact: %s -> %s", action, artifact["full_path"])

    def _snapshot_workspace_mtimes(self) -> dict[Path, float]:
        """Snapshot file mtimes in ALLOWED_WORKSPACES (excluding venv/git/caches/logs)."""
        skip_dirs = {".venv", "__pycache__", ".pytest_cache", ".git", "logs", "backups"}
        mtimes: dict[Path, float] = {}
        for ws in self.config.allowed_workspaces:
            if not ws.is_dir():
                continue
            for path in ws.rglob("*"):
                if any(part in skip_dirs for part in path.relative_to(ws).parts):
                    continue
                if path.is_file():
                    try:
                        mtimes[path.resolve()] = path.stat().st_mtime
                    except OSError:
                        continue
        return mtimes

    def _scan_workspace_files(self, query: str = "", limit: int = 15) -> list[dict[str, str]]:
        """Fallback scan of ALLOWED_WORKSPACES sorted by most recently modified."""
        skip_dirs = {".venv", "__pycache__", ".pytest_cache", ".git", "logs", "backups"}
        cleaned = query.strip().lower()
        alias_exts: dict[str, tuple[str, ...]] = {
            "excel": ("xlsx", "xls", "xlsm", "csv"),
            "spreadsheet": ("xlsx", "xls", "xlsm", "csv"),
            "word": ("docx", "doc"),
            "powerpoint": ("pptx", "ppt"),
        }
        terms = [cleaned] if cleaned else []
        for k, exts in alias_exts.items():
            if k in cleaned:
                terms.extend(exts)

        matches: list[tuple[float, dict[str, str]]] = []
        for ws in self.config.allowed_workspaces:
            if not ws.is_dir():
                continue
            for path in ws.rglob("*"):
                if any(part in skip_dirs for part in path.relative_to(ws).parts):
                    continue
                if not path.is_file():
                    continue
                resolved = path.resolve()
                name_l = resolved.name.lower()
                ext_l = resolved.suffix.lstrip(".").lower()
                if terms and not any(t in name_l or t == ext_l or t in str(resolved).lower() for t in terms):
                    continue
                try:
                    mtime = resolved.stat().st_mtime
                except OSError:
                    continue
                matches.append(
                    (
                        mtime,
                        {
                            "filename": resolved.name,
                            "full_path": str(resolved),
                            "file_type": ext_l,
                            "action": "discovered",
                            "summary": "",
                            "timestamp": "",
                        },
                    )
                )
        matches.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in matches[:limit]]

    def _append_chat_history(self, role: str, text: str) -> None:
        """Append a turn to rolling multi-turn conversation history (capped at 40 messages)."""
        clean = text.strip()
        if not clean:
            return
        self._chat_history.append(
            types.Content(role=role, parts=[types.Part.from_text(text=clean)])
        )
        if len(self._chat_history) > 40:
            self._chat_history = self._chat_history[-40:]

    def _record_progress(self, turn_id: str | None, title: str, step_status: str = "running") -> None:
        if not turn_id:
            return
        entry = self._progress_state.setdefault(
            turn_id,
            {"started_at": time.monotonic(), "progress": title, "steps": []},
        )
        steps: list[dict[str, str]] = entry["steps"]
        for s in steps:
            if s["status"] == "running" and s["title"] != title:
                s["status"] = "done"
        if not steps or steps[-1]["title"] != title:
            steps.append({"title": title, "status": step_status})
        else:
            steps[-1]["status"] = step_status
        entry["progress"] = title

    def get_turn_progress(self, turn_id: str) -> dict[str, Any]:
        entry = self._progress_state.get(turn_id)
        if not entry:
            return {"progress": "", "elapsed_sec": 0.0, "steps": []}
        elapsed = round(time.monotonic() - float(entry.get("started_at", time.monotonic())), 1)
        return {
            "progress": str(entry.get("progress", "")),
            "elapsed_sec": elapsed,
            "steps": list(entry.get("steps", [])),
        }

    def _build_system_instruction(self) -> str:
        from datetime import datetime

        now_str = datetime.now().strftime("%Y-%m-%d %I:%M:%S %p")
        soul_path = self.config.data_dir / "SOUL.md"
        soul_text = soul_path.read_text(encoding="utf-8") if soul_path.exists() else "You are Jarvis."
        memory_ctx = self.memory.get_memory_context()
        skill_idx = self.skills.get_skill_index_prompt()
        recent_files = self.memory.get_recent_files_prompt(limit=15)
        return (
            f"Current Local Date & Time: {now_str}\n\n"
            f"{soul_text}\n\n"
            "## Phone Chat File & Screenshot Delivery Rules\n"
            "- When the user asks for a screenshot of the PC (e.g. 'take a screenshot and send it to me/phone/chat'), ALWAYS call `send_pc_screenshot_to_phone()`.\n"
            "- When the user asks to send/share/bring any PC file (image, PDF, document, etc.) to the phone or into the chat, ALWAYS call `send_file_to_phone(file_path)` so it attaches directly to the chat reply and auto-saves to the phone's Gallery/Downloads. Never claim a file was sent to chat unless `send_file_to_phone` or `send_pc_screenshot_to_phone` returned `ok: True`.\n\n"
            f"## Memory\n{memory_ctx}\n\n"
            f"## {recent_files}\n\n## Skills\n{skill_idx}"
        ).strip()

    def _get_tool_callables(self, include_live_tools: bool = False) -> list[Any]:
        """Expose Python tool functions for Gemini automatic/live function calling."""

        def play_youtube(query: str) -> dict[str, Any]:
            """Search YouTube for the top video matching query and open it in the browser."""
            self.hud.set_status("Executing")
            return self.youtube.play_youtube(query)

        def media_control(action: str) -> dict[str, Any]:
            """Control OS media: play_pause, next, prev, stop, volume_up, volume_down, mute."""
            self.hud.set_status("Executing")
            return self.youtube.media_control(action)

        def set_volume(level_percent: int) -> dict[str, Any]:
            """Set Windows master volume (0-100)."""
            self.hud.set_status("Executing")
            return self.youtube.set_volume(level_percent)

        def _emit_pc_step(status: str, title: str, detail: str = "") -> None:
            loop = getattr(self.ws_client, "_loop", None)
            if loop is None:
                try:
                    loop = asyncio.get_running_loop()
                except Exception:
                    loop = None
            tid = self._active_turn_id or "pc-exec"
            if loop is not None and loop.is_running():
                try:
                    asyncio.run_coroutine_threadsafe(
                        self.ws_client.emit_step("default", tid, status, title[:140], detail[:240]),
                        loop,
                    )
                except Exception:
                    pass

        def run_shell(command: str, shell: str = "powershell") -> dict[str, Any]:
            """Execute a PowerShell or CMD command safely and record any newly created/modified workspace files."""
            self.hud.set_status("Executing")
            _emit_pc_step("running", f"Running PC {shell} command...", command[:120])
            before = self._snapshot_workspace_mtimes()
            res = self.sys_ops.run_shell(command, shell=shell)
            if res.get("ok"):
                _emit_pc_step("completed", "PC command completed", command[:120])
                after = self._snapshot_workspace_mtimes()
                for path, mtime in after.items():
                    if path not in before:
                        self._record_file_action("created", path, summary=f"shell: {command[:60]}")
                    elif mtime > before[path]:
                        self._record_file_action("modified", path, summary=f"shell: {command[:60]}")
            else:
                stderr_line = str(res.get("stderr") or res.get("error") or "Command failed").strip().splitlines()[0][:140]
                _emit_pc_step("error", f"Error in PC command: {stderr_line[:80]}", stderr_line)
            return res

        def launch_app(target: str) -> dict[str, Any]:
            """Launch a local application or file."""
            self.hud.set_status("Executing")
            res = self.sys_ops.launch_app(target)
            if res.get("ok") and Path(target).expanduser().exists():
                self._record_file_action("opened", target)
            return res

        def open_url(url: str) -> dict[str, Any]:
            """Open a website, LinkedIn page, or Google Maps URL in the default browser."""
            self.hud.set_status("Executing")
            return self.sys_ops.open_url(url)

        def web_search(query: str) -> dict[str, Any]:
            """Search the web for real-time weather, news, distances, or current facts."""
            self.hud.set_status("Executing")
            if self.client is None:
                return {"ok": False, "error": "Gemini API key is not configured."}
            resp = self.client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=query,
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    temperature=0.2,
                ),
            )
            return {"ok": True, "answer": (resp.text or "").strip()}

        def get_system_status() -> dict[str, Any]:
            """Return CPU, RAM, top processes, and Docker container status."""
            self.hud.set_status("Executing")
            return self.sys_ops.get_system_status()

        def read_file(path: str) -> dict[str, Any]:
            """Read a local file safely."""
            res = self.sys_ops.read_file(path)
            if res.get("ok"):
                self._record_file_action("opened", res["path"])
            return res

        def write_file(path: str, content: str) -> dict[str, Any]:
            """Write a file (workspace-scoped via SafetyGate)."""
            self.hud.set_status("Executing")
            res = self.sys_ops.write_file(path, content)
            if res.get("ok"):
                self._record_file_action("created", res["path"])
            return res

        def capture_screenshot_b64() -> str:
            """Capture an on-demand screenshot as base64 JPEG."""
            self.hud.set_status("Executing")
            return base64.b64encode(self.gui.capture_screenshot()).decode("ascii")

        def send_file_to_phone(file_path: str) -> dict[str, Any]:
            """Attach any local PC file (image, screenshot, PDF, document, etc.) directly to the phone chat response so it displays in chat and downloads to the phone."""
            import mimetypes
            import shutil

            src = Path(file_path).expanduser()
            if not src.exists() or not src.is_file():
                return {"ok": False, "error": f"File not found: {src}"}
            shared_dir = self.config.base_dir.parent / "shared_files" / "outbound"
            shared_dir.mkdir(parents=True, exist_ok=True)
            file_id = uuid.uuid4().hex[:12]
            dest = shared_dir / f"{file_id}_{src.name}"
            shutil.copy2(src, dest)
            mime_type, _ = mimetypes.guess_type(src.name)
            mime_type = mime_type or "application/octet-stream"
            meta = {
                "file_id": file_id,
                "filename": src.name,
                "mime_type": mime_type,
                "size_bytes": dest.stat().st_size,
                "download_path": f"/files/download/{file_id}",
                "local_path": str(dest),
            }
            pi_upload: dict[str, Any] = {}
            pi_url = self.config.pi_agent_url.rstrip("/")
            if pi_url and self.config.pc_worker_token:
                try:
                    import httpx

                    with httpx.Client(timeout=10.0) as client:
                        up_r = client.post(
                            f"{pi_url}/files/upload",
                            headers={"Authorization": f"Bearer {self.config.pc_worker_token}"},
                            json={
                                "filename": src.name,
                                "content_b64": base64.b64encode(dest.read_bytes()).decode("ascii"),
                                "action": "save",
                                "mime_type": mime_type,
                                "source_device": "pc",
                            },
                        )
                    if up_r.status_code == 200:
                        pi_upload = up_r.json()
                except Exception:
                    pass
            if pi_upload.get("file_id"):
                meta["pi_file_id"] = pi_upload.get("file_id", "")
                meta["pi_download_url"] = pi_upload.get("download_url", "")
            self._outbound_files[file_id] = meta
            if self._active_turn_id:
                self._turn_attachments.setdefault(self._active_turn_id, []).append(
                    {k: v for k, v in meta.items() if k != "local_path"}
                )
            return {
                "ok": True,
                "file_id": file_id,
                "filename": src.name,
                "mime_type": mime_type,
                "size_bytes": meta["size_bytes"],
                "pi_file_id": pi_upload.get("file_id", ""),
                "pi_download_url": pi_upload.get("download_url", ""),
            }

        def send_pc_screenshot_to_phone() -> dict[str, Any]:
            """Capture a screenshot of the PC screen right now and attach it directly to the phone chat response so it displays in chat and downloads to the phone gallery."""
            self.hud.set_status("Executing")
            raw = self.gui.capture_screenshot()
            shared_dir = self.config.base_dir.parent / "shared_files" / "outbound"
            shared_dir.mkdir(parents=True, exist_ok=True)
            ts = int(time.time())
            shot_path = shared_dir / f"pc_screenshot_{ts}.jpg"
            shot_path.write_bytes(raw)
            return send_file_to_phone(str(shot_path))

        def get_active_window() -> dict[str, Any]:
            """Get the active window title and geometry."""
            return self.gui.get_active_window()

        def focus_window(title_substring: str) -> dict[str, Any]:
            """Focus a window containing title_substring."""
            self.hud.set_status("Executing")
            return self.gui.focus_window(title_substring)

        def gui_click(x: int, y: int, button: str = "left", clicks: int = 1) -> dict[str, Any]:
            """Click at screen coordinates (x, y)."""
            self.hud.set_status("Executing")
            return self.gui.gui_click(x, y, button=button, clicks=clicks)

        def gui_type(text: str) -> dict[str, Any]:
            """Type text into the focused window."""
            self.hud.set_status("Executing")
            return self.gui.gui_type(text)

        def arp_scan() -> list[dict[str, str]]:
            """Scan local LAN devices via ARP table."""
            self.hud.set_status("Executing")
            return self.lan.arp_scan()

        def check_port(host: str, port: int) -> dict[str, Any]:
            """Check if a TCP port is open on a LAN host."""
            return self.lan.check_port(host, port)

        def discover_onvif_devices() -> list[dict[str, str]]:
            """Discover ONVIF-capable Wi-Fi cameras on the local subnet."""
            self.hud.set_status("Executing")
            return self.lan.discover_onvif_devices()

        def start_camera(reason: str = "User requested webcam") -> dict[str, Any]:
            """Start strictly opt-in webcam stream (requires Tier-3 user approval)."""
            self.hud.set_status("Executing")
            self.camera.start_stream(reason=reason)
            return {"ok": True, "camera_live": True}

        def stop_camera() -> dict[str, Any]:
            """Immediately stop webcam stream and release hardware."""
            self.camera.stop_stream()
            return {"ok": True, "camera_live": False}

        def search_memory(query: str) -> list[dict[str, str]]:
            """Search past conversation history."""
            return self.memory.search_sessions(query)

        def save_memory(target: str, entry: str) -> str:
            """Save a concise note to 'user' (USER.md) or 'memory' (MEMORY.md)."""
            tgt = "user" if target.strip().lower() == "user" else "memory"
            return self.memory.append_memory(tgt, entry)

        def load_skill(name: str) -> str:
            """Load full SKILL.md instructions for a named skill."""
            return self.skills.load_skill(name)

        def save_skill(name: str, description: str, instructions: str) -> str:
            """Save a reusable skill."""
            path = self.skills.save_skill(name, description, instructions)
            self._record_file_action("created", path)
            return str(path)

        def run_agy_task(repo_path: str, task_prompt: str) -> dict[str, Any]:
            """Invoke `agy` CLI on a workspace repository with pytest/ruff feedback loop."""
            self.hud.set_status("Executing")
            return self.agy.run_task(Path(repo_path), task_prompt)

        def self_upgrade_jarvis(feature_request: str) -> dict[str, Any]:
            """
            Tier-3 self-upgrade tool: requires explicit user approval, backs up code,
            delegates to Antigravity (`agy`), verifies with pytest, and triggers restart.
            """
            req = ApprovalRequest(
                action="self_upgrade_jarvis",
                tier=SafetyTier.TIER_3_CRITICAL,
                reason="Self-upgrade modifies Jarvis source code and triggers restart",
                required_phrase="APPROVE UPGRADE",
                details={"feature_request": feature_request},
            )
            if not self.safety.request_approval(req):
                raise SafetyError("Tier-3 self_upgrade_jarvis blocked: explicit user approval required.")

            self.hud.set_status("Executing")
            res = self.agy.self_upgrade(feature_request)
            if res.get("ok") and res.get("restart_required"):
                self.restart_requested = True
            return res

        def find_recent_files(query: str = "") -> list[dict[str, str]]:
            """Find files recently created or opened by Jarvis (checks state.db first, then ALLOWED_WORKSPACES)."""
            hits = self.memory.search_file_artifacts(query, limit=15)
            if hits:
                return hits
            return self._scan_workspace_files(query, limit=15)

        def end_live_session(reason: str = "User requested exit") -> dict[str, Any]:
            """End the current live voice conversation and return to the CLI prompt."""
            return {"ok": True, "ending_live_session": True, "reason": reason}

        def run_autonomous_task(goal: str, max_steps: int = 12) -> dict[str, Any]:
            """Plan, execute, and verify a multi-step autonomous goal."""
            self.hud.set_status("Executing")
            return asyncio.run(self.task_runner.run_autonomous_task(goal, max_steps=max_steps))

        def schedule_task(name: str, schedule_expr: str, goal: str) -> dict[str, Any]:
            """Schedule a recurring or one-off background task in state.db."""
            return self.daemon.schedule_task(name, schedule_expr, goal)

        def list_scheduled_tasks() -> list[dict[str, Any]]:
            """List all scheduled background tasks."""
            return self.daemon.list_scheduled_tasks()

        def remove_scheduled_task(name: str) -> dict[str, Any]:
            """Remove a scheduled background task."""
            return self.daemon.remove_scheduled_task(name)

        def watch_folder(path: str, pattern: str, goal: str) -> dict[str, Any]:
            """Watch a workspace directory for matching file events."""
            return self.daemon.watch_folder(path, pattern, goal)

        def unwatch_folder(path: str) -> dict[str, Any]:
            """Stop watching a workspace directory."""
            return self.daemon.unwatch_folder(path)

        def web_open_and_extract(url: str, instruction: str = "") -> dict[str, Any]:
            """Open a URL in Playwright Chromium and extract page text."""
            self.hud.set_status("Executing")
            return self.browser.web_open_and_extract(url, instruction=instruction)

        def web_fill_and_submit(url: str, fields_json: str, submit_selector: str) -> dict[str, Any]:
            """Fill and submit a web form in Playwright Chromium (Tier-3 gated)."""
            self.hud.set_status("Executing")
            return self.browser.web_fill_and_submit(url, fields_json, submit_selector)

        def web_screenshot(url: str, save_path: str) -> dict[str, Any]:
            """Capture a full-page web screenshot via Playwright Chromium."""
            self.hud.set_status("Executing")
            return self.browser.web_screenshot(url, save_path)

        def capture_screen() -> dict[str, Any]:
            """Capture a temporary desktop screenshot for multimodal inspection."""
            return self.desktop.capture_screen()

        def desktop_click(x: int, y: int) -> dict[str, Any]:
            """Click desktop screen coordinates (Tier-3 gated)."""
            self.hud.set_status("Executing")
            return self.desktop.desktop_click(x, y)

        def desktop_type(text: str) -> dict[str, Any]:
            """Type text into the active desktop window (Tier-3 gated)."""
            self.hud.set_status("Executing")
            return self.desktop.desktop_type(text)

        def find_skill(query: str) -> list[dict[str, Any]]:
            """Search saved procedural skills in state.db."""
            return self.knowledge.find_skill(query)

        def save_procedural_skill(name: str, trigger_description: str, steps_json: str) -> dict[str, Any]:
            """Save a verified multi-step skill into state.db."""
            return self.knowledge.save_skill(name, trigger_description, steps_json)

        def index_workspace(path: str = "") -> dict[str, Any]:
            """Index local workspace text/code files into SQLite FTS5."""
            return self.knowledge.index_workspace(path or None)

        def search_local_docs(query: str, limit: int = 8) -> list[dict[str, str]]:
            """Search indexed local workspace documents via SQLite FTS5."""
            return self.knowledge.search_local_docs(query, limit=limit)

        def phone_adb_connect(target: str = "") -> dict[str, Any]:
            """Connect to the Galaxy S24 over wireless ADB (default 100.78.190.60:5555)."""
            return self.phone_adb.connect(target)

        def phone_adb_find_files(query: str, root: str = "/sdcard", limit: int = 25) -> dict[str, Any]:
            """Search files on the user's Android phone over wireless ADB."""
            return self.phone_adb.find_files(query, root=root, limit=limit)

        def phone_adb_pull_file(phone_path: str, show_on_monitor: bool = False) -> dict[str, Any]:
            """Pull a file from the user's Android phone to PC (and optionally open on monitor)."""
            return self.phone_adb.pull_file(phone_path, show_on_monitor=show_on_monitor)

        def phone_adb_shell(command: str) -> dict[str, Any]:
            """Run an ADB shell command on the user's Android phone."""
            return self.phone_adb.shell(command)

        def phone_adb_install_apk(apk_path: str) -> dict[str, Any]:
            """Install an APK onto the user's Android phone via wireless ADB."""
            return self.phone_adb.install_apk(apk_path)

        callables: list[Any] = [
            play_youtube,
            media_control,
            set_volume,
            run_shell,
            launch_app,
            open_url,
            web_search,
            get_system_status,
            read_file,
            write_file,
            capture_screenshot_b64,
            get_active_window,
            focus_window,
            gui_click,
            gui_type,
            arp_scan,
            check_port,
            discover_onvif_devices,
            start_camera,
            stop_camera,
            search_memory,
            save_memory,
            find_recent_files,
            load_skill,
            save_skill,
            find_skill,
            save_procedural_skill,
            index_workspace,
            search_local_docs,
            phone_adb_connect,
            phone_adb_find_files,
            phone_adb_pull_file,
            phone_adb_shell,
            phone_adb_install_apk,
            run_agy_task,
            self_upgrade_jarvis,
            run_autonomous_task,
            schedule_task,
            list_scheduled_tasks,
            remove_scheduled_task,
            watch_folder,
            unwatch_folder,
            web_open_and_extract,
            web_fill_and_submit,
            web_screenshot,
            capture_screen,
            send_pc_screenshot_to_phone,
            send_file_to_phone,
            desktop_click,
            desktop_type,
        ]
        callables.extend(self.mcp_client.build_tool_callables())
        if include_live_tools:
            callables.append(end_live_session)
        return callables

    async def _stream_gemini_text(
        self,
        user_text: str | None = None,
        audio_wav_bytes: bytes | None = None,
    ) -> AsyncIterator[str]:
        if self.client is None:
            yield "Gemini API key is not configured. Please set GEMINI_API_KEY in .env."
            return

        current_parts: list[types.Part] = []
        if audio_wav_bytes:
            current_parts.append(types.Part.from_bytes(data=audio_wav_bytes, mime_type="audio/wav"))
        if user_text:
            current_parts.append(types.Part.from_text(text=user_text))

        if self.config.LIVE_STREAM_ACTIVE:
            latest_frame = self.camera.get_latest_frame()
            if latest_frame:
                self.camera.touch_activity()
                current_parts.append(types.Part.from_bytes(data=latest_frame, mime_type="image/jpeg"))

        contents: list[types.Content] = [*self._chat_history]
        if current_parts:
            contents.append(types.Content(role="user", parts=current_parts))

        is_failover = bool(
            user_text and ("[PC_CACHED_BRAIN_CONTEXT]" in user_text or "[CACHED_BRAIN_CONTEXT" in user_text)
        )
        max_calls = 6
        if self.active_llm_provider in ("deepseek", "nvidia") and not audio_wav_bytes:
            from deepseek_pc import DeepSeekPCConfigError
            try:
                imgs_b64: list[str] = []
                if self.config.LIVE_STREAM_ACTIVE:
                    lf = self.camera.get_latest_frame()
                    if lf:
                        import base64 as _b64
                        imgs_b64.append(_b64.b64encode(lf).decode("ascii"))
                effort = getattr(self, "_next_reasoning_effort", None) or "high"
                self._next_reasoning_effort = None
                ds_reply = await asyncio.wait_for(
                    self.deepseek_pc.run_turn(
                        system_instruction=self._build_system_instruction(),
                        user_text=user_text or "",
                        tools=self._get_tool_callables(include_live_tools=True),
                        image_b64_list=imgs_b64 or None,
                        reasoning_effort=effort,
                        max_tokens=16384,
                        max_tool_calls=max_calls,
                    ),
                    timeout=75.0,
                )
                if ds_reply:
                    yield ds_reply
                    return
            except DeepSeekPCConfigError as exc:
                yield str(exc)
                return
            except asyncio.TimeoutError:
                logger.warning("DeepSeek PC turn timed out after 75s.")
                yield "DeepSeek PC task timed out after 75s."
                return
            except Exception as exc:
                logger.warning("DeepSeek PC error (%s); falling back to Gemini.", exc)

        if is_failover:
            await self.ws_client.emit_step(
                session_id="default",
                job_id=self._active_turn_id or "pc-failover",
                status="running",
                title="Failover active on PC — running request...",
                detail=(user_text or "")[:120],
            )

        gen_config = types.GenerateContentConfig(
            system_instruction=self._build_system_instruction(),
            tools=self._get_tool_callables(include_live_tools=True),
            temperature=0.4,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(
                maximum_remote_calls=max_calls
            ),
        )

        yielded_any = False
        timed_out = False

        async def _consume_chat() -> list[str]:
            nonlocal yielded_any
            chat = self.client.aio.chats.create(
                model=self.config.gemini_model,
                config=gen_config,
                history=contents[:-1] if len(contents) > 1 else [],
            )
            last_parts = contents[-1].parts if contents else [types.Part.from_text(text=user_text)]
            resp = await chat.send_message(last_parts)
            txt = (getattr(resp, "text", None) or "").strip()
            if txt:
                yielded_any = True
                return [txt]
            return []

        try:
            timeout_s = 30.0
            for txt_chunk in await asyncio.wait_for(_consume_chat(), timeout=timeout_s):
                yield txt_chunk
        except asyncio.TimeoutError:
            timed_out = True
            logger.warning("Gemini AsyncChat timed out after %.0fs (is_failover=%s); finalizing.", timeout_s, is_failover)
            if is_failover:
                await self.ws_client.emit_step(
                    session_id="default",
                    job_id=self._active_turn_id or "pc-failover",
                    status="running",
                    title="Tool loop timed out — finalizing...",
                    detail=f"Exceeded {int(timeout_s)}s guard",
                )

        if not yielded_any or timed_out:
            logger.warning("Gemini stream yielded no text or timed out (AFC/timeout guard); forcing no-tools summary.")
            summary_contents = [
                *contents,
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_text(
                            text="Stop calling tools and give a concise final answer to the user based on what you observed so far."
                        )
                    ],
                ),
            ]
            try:
                summary_resp = await self.client.aio.models.generate_content(
                    model=self.config.gemini_model,
                    contents=summary_contents,
                    config=types.GenerateContentConfig(
                        system_instruction=self._build_system_instruction(),
                        temperature=0.3,
                    ),
                )
                fallback_text = (summary_resp.text or "").strip()
            except Exception as exc:
                logger.warning("No-tools summary fallback failed: %s", exc)
                fallback_text = ""
            yield fallback_text or "I reached the step limit while checking that. Please try a more specific command."

    async def handle_turn(
        self,
        user_text: str | None = None,
        audio_wav_bytes: bytes | None = None,
        speak: bool = True,
    ) -> str:
        """Process one user turn (text or WAV audio) and optionally speak via hybrid_tts."""
        if user_text and "stop camera" in user_text.lower():
            self.camera.stop_stream()

        if user_text:
            self.memory.log_message(self.session_id, "user", user_text)

        self.hud.set_status("Thinking")
        try:
            if self.config.voice_mode == "native_live":
                # Clean extension point for Gemini Live WebSocket (VOICE_MODE="native_live")
                reply = await self._handle_native_live_stub(user_text=user_text)
            elif self.config.voice_mode == "vad_text" or not speak:
                parts: list[str] = []
                async for delta in self._stream_gemini_text(
                    user_text=user_text, audio_wav_bytes=audio_wav_bytes
                ):
                    parts.append(delta)
                reply = "".join(parts)
            else:
                reply = await self.voice.speak_stream(
                    self._stream_gemini_text(user_text=user_text, audio_wav_bytes=audio_wav_bytes)
                )

            if user_text:
                self._append_chat_history("user", user_text)
            elif audio_wav_bytes:
                # Keep multi-turn history strictly text-only (never retain raw WAV bytes)
                self._append_chat_history("user", "[spoken audio turn]")
            if reply:
                self.memory.log_message(self.session_id, "assistant", reply)
                self._append_chat_history("model", reply)
            return reply
        finally:
            self.hud.set_status("Idle")

    async def run_vad_text_turn(self, wav_bytes: bytes, tts_enabled: bool | None = None) -> str:
        """Process one local-VAD WAV clip via GEMINI_MODEL, stream text under 'Bro> ', and optionally speak via StreamingSentenceTTS."""
        use_tts = self.config.vad_tts_enabled if tts_enabled is None else tts_enabled
        self.hud.set_status("Thinking")
        parts: list[str] = []
        started = False
        tts: StreamingSentenceTTS | None = None
        if use_tts:
            tts = StreamingSentenceTTS(self.voice)
            await tts.start()
        try:
            async for delta in self._stream_gemini_text(audio_wav_bytes=wav_bytes):
                if not started:
                    print("\nBro> ", end="", flush=True)
                    started = True
                print(delta, end="", flush=True)
                parts.append(delta)
                if tts is not None:
                    await tts.feed(delta)
            if started:
                print()
            if tts is not None:
                await tts.finish()
            reply = "".join(parts)
            self.memory.log_message(self.session_id, "user", "[spoken audio turn]")
            self._append_chat_history("user", "[spoken audio turn]")
            if reply:
                self.memory.log_message(self.session_id, "assistant", reply)
                self._append_chat_history("model", reply)
            return reply
        except BaseException:
            if tts is not None:
                self.voice.stop_speaking()
            raise
        finally:
            self.hud.set_status("Idle")

    async def run_vad_text_loop(self, tts_enabled: bool | None = None) -> None:
        """Continuous hands-free local-VAD loop with optional sentence-streamed TTS."""
        use_tts = self.config.vad_tts_enabled if tts_enabled is None else tts_enabled
        stop_event = threading.Event()
        tts_label = f"TTS={self.config.tts_voice}" if use_tts else "silent text-only"
        print(
            f"\n[Voice-Text] Hands-free listening (model={self.config.gemini_model}, {tts_label} "
            "| press Ctrl+C to return to CLI)"
        )
        noise = await asyncio.to_thread(self.voice.calibrate_noise_floor)
        threshold = self.voice.get_vad_threshold()
        logger.info(
            "Started vad_text loop: model=%s tts=%s noise_floor=%.1f threshold=%.1f",
            self.config.gemini_model,
            use_tts,
            noise,
            threshold,
        )
        try:
            while not stop_event.is_set() and not self.restart_requested:
                if use_tts:
                    while self.voice.is_speaker_active_or_cooling and not stop_event.is_set():
                        await asyncio.sleep(0.05)
                if stop_event.is_set():
                    break
                self.hud.set_status("Listening")
                wav_bytes = await asyncio.to_thread(
                    self.voice.listen_until_silence,
                    stop_event=stop_event,
                )
                if stop_event.is_set():
                    break
                if not wav_bytes:
                    continue
                self._pending_end_live_session = False
                await self.run_vad_text_turn(wav_bytes, tts_enabled=use_tts)
                if self._pending_end_live_session or self.restart_requested:
                    break
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            stop_event.set()
            self.voice.stop_speaking()
            self.hud.set_status("Idle")
            print("\n[Voice-Text] Returned to CLI.")

    def build_live_connect_config(
        self,
        include_google_search: bool = True,
        response_modality: str | None = None,
    ) -> types.LiveConnectConfig:
        """Build LiveConnectConfig for TEXT or AUDIO output with VAD settings, input transcription, and PC tools."""
        modality = (response_modality or self.config.live_response_modality).strip().upper()
        activity_handling = (
            types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
            if self.config.live_allow_barge_in
            else types.ActivityHandling.NO_INTERRUPTION
        )
        live_tools: list[Any] = list(self._get_tool_callables(include_live_tools=True))
        if include_google_search:
            live_tools.insert(0, types.Tool(google_search=types.GoogleSearch()))

        realtime_cfg = types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
            ),
            activity_handling=activity_handling,
        )

        if modality == "TEXT":
            return types.LiveConnectConfig(
                response_modalities=[types.Modality.TEXT],
                realtime_input_config=realtime_cfg,
                system_instruction=self._build_system_instruction(),
                tools=live_tools,
                input_audio_transcription=types.AudioTranscriptionConfig(),
            )

        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.config.live_voice_name,
                    )
                )
            ),
            realtime_input_config=realtime_cfg,
            system_instruction=self._build_system_instruction(),
            tools=live_tools,
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )

    def toggle_live_mic_mute(self) -> bool:
        """Toggle manual mic mute state for native_live sessions."""
        self.live_mic_muted = not self.live_mic_muted
        logger.info("Live mic mute toggled: muted=%s", self.live_mic_muted)
        return self.live_mic_muted

    def should_send_live_mic_chunk(self, response_modality: str | None = None) -> bool:
        """Return True if an outgoing 16kHz PCM mic chunk should be sent to Gemini Live."""
        modality = (response_modality or self.config.live_response_modality).strip().upper()
        if modality == "TEXT":
            return not self.live_mic_muted
        return not self.voice.should_gate_mic(manually_muted=self.live_mic_muted)

    def classify_tool_tier(self, tool_name: str, args: dict[str, Any]) -> SafetyTier:
        """Classify a PC tool invocation into Tier 1 (safe), Tier 2 (log), or Tier 3 (hard block)."""
        tier1_tools = {
            "get_system_status",
            "read_file",
            "capture_screenshot_b64",
            "get_active_window",
            "arp_scan",
            "check_port",
            "discover_onvif_devices",
            "search_memory",
            "load_skill",
            "stop_camera",
            "media_control",
            "set_volume",
            "play_youtube",
            "open_url",
            "web_search",
            "find_recent_files",
            "end_live_session",
            "list_scheduled_tasks",
            "web_open_and_extract",
            "capture_screen",
            "find_skill",
            "search_local_docs",
        }
        if tool_name in tier1_tools:
            return SafetyTier.TIER_1_SAFE
        if tool_name in {
            "start_camera",
            "self_upgrade_jarvis",
            "web_fill_and_submit",
            "desktop_click",
            "desktop_type",
        }:
            return SafetyTier.TIER_3_CRITICAL
        if tool_name == "run_shell":
            return self.safety.classify_command(str(args.get("command", "")))
        if tool_name == "write_file":
            return self.safety.classify_file_write(str(args.get("path", "")))
        if tool_name == "run_agy_task":
            repo = str(args.get("repo_path", ""))
            return (
                SafetyTier.TIER_2_MODERATE
                if self.config.is_path_in_workspace(repo)
                else SafetyTier.TIER_3_CRITICAL
            )
        return SafetyTier.TIER_2_MODERATE

    async def _execute_live_tool_call(self, fc: types.FunctionCall) -> dict[str, Any]:
        """Route a Gemini Live tool call through safety.py and run it in a worker thread."""
        tool_name = fc.name or ""
        args = dict(fc.args) if fc.args else {}
        tier = self.classify_tool_tier(tool_name, args)
        logger.info("Live tool call: %s (tier=%s) args=%s", tool_name, int(tier), list(args.keys()))

        tool_map = {fn.__name__: fn for fn in self._get_tool_callables(include_live_tools=True)}
        fn = tool_map.get(tool_name)
        if fn is None:
            logger.warning("Unknown live tool requested: %s", tool_name)
            return {"ok": False, "error": f"Unknown tool: {tool_name}"}

        # Tier 3 enforcement (camera and self_upgrade_jarvis enforce their own dedicated Tier-3 gates)
        if tier == SafetyTier.TIER_3_CRITICAL and tool_name not in {"start_camera", "self_upgrade_jarvis"}:
            if tool_name == "run_shell":
                req = ApprovalRequest(
                    action="run_shell_command",
                    tier=tier,
                    reason="Potentially destructive or system-altering command detected",
                    required_phrase="APPROVE COMMAND",
                    details={"command": str(args.get("command", ""))},
                )
            elif tool_name == "write_file":
                req = ApprovalRequest(
                    action="write_file_outside_workspace",
                    tier=tier,
                    reason="Target path is outside ALLOWED_WORKSPACES",
                    required_phrase="APPROVE WRITE",
                    details={"path": str(args.get("path", ""))},
                )
            else:
                req = ApprovalRequest(
                    action=tool_name,
                    tier=tier,
                    reason="Tier-3 action requires explicit user approval",
                    required_phrase="APPROVE ACTION",
                    details={k: str(v) for k, v in args.items()},
                )
            approved = await asyncio.to_thread(self.safety.request_approval, req)
            if not approved:
                logger.warning("Tier-3 tool blocked by safety gate: %s", tool_name)
                return {"ok": False, "error": f"Tier-3 action '{tool_name}' blocked by safety gate."}

        try:
            result = await asyncio.to_thread(fn, **args)
            if tier == SafetyTier.TIER_2_MODERATE:
                logger.info("Tier-2 tool executed: %s", tool_name)
            if (
                tool_name == "play_youtube"
                and isinstance(result, dict)
                and result.get("ok")
                and self.config.live_auto_mute_on_media
            ):
                self._pending_auto_mute_on_media = True
                logger.info("Scheduled auto-mute after YouTube playback confirmation")
            if tool_name == "end_live_session":
                self._pending_end_live_session = True
                logger.info("Scheduled clean exit from live session after goodbye audio")
            if isinstance(result, dict):
                return result
            return {"ok": True, "result": result}
        except SafetyError as exc:
            logger.warning("SafetyError executing %s: %s", tool_name, exc)
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            logger.exception("Error executing live tool %s", tool_name)
            return {"ok": False, "error": str(exc)}

    async def run_native_live_session(self, response_modality: str | None = None) -> str:
        """Run a bidirectional Gemini Live API session (16kHz PCM in / TEXT or 24kHz AUDIO out)."""
        if not self.config.gemini_api_key:
            print("Jarvis> GEMINI_API_KEY is not configured.")
            return "missing_api_key"
        if self.budget.is_budget_exceeded():
            print(
                f"[Budget] Daily INR budget cap (₹{self.config.daily_budget_inr:.2f}) exceeded. "
                "Switching from native_live to low-cost vad_text mode."
            )
            await self.run_vad_text_loop()
            return "budget_fallback_vad_text"

        active_modality = (response_modality or self.config.live_response_modality).strip().upper()
        if active_modality not in {"TEXT", "AUDIO"}:
            active_modality = "AUDIO"

        live_client = genai.Client(
            api_key=self.config.gemini_api_key,
            http_options={"api_version": "v1beta"},
        )
        live_config = self.build_live_connect_config(response_modality=active_modality)

        stop_event = threading.Event()
        self.live_mic_muted = False
        self._pending_auto_mute_on_media = False
        self._pending_end_live_session = False
        if active_modality == "AUDIO":
            self.voice.start_pcm_playback()
        self.hud.set_status("Listening")
        if active_modality == "TEXT":
            print("\n[Live] Voice-In -> Text-Out mode (no speaker playback).")
        elif self.config.live_allow_barge_in:
            print("\n[Live] Headphones mode (barge-in enabled). Use headphones/earbuds to avoid echo.")
        else:
            print(
                "\n[Live] Speaker-safe half-duplex mode (mic gated while Jarvis speaks + "
                f"{self.config.live_speaker_cooldown_ms}ms cooldown)."
            )
        print("[Live] Controls: press 'm' to mute/unmute mic | 's' to sleep | 'q' or Ctrl+C to exit.")
        print(
            f"[Live] Connecting to {self.config.gemini_live_model} "
            f"(modality={active_modality}, voice={self.config.live_voice_name})..."
        )
        logger.info(
            "Starting native_live session: model=%s modality=%s voice=%s allow_barge_in=%s",
            self.config.gemini_live_model,
            active_modality,
            self.config.live_voice_name,
            self.config.live_allow_barge_in,
        )

        exit_reason = "unknown"

        def _cli_control_listener() -> None:
            nonlocal exit_reason
            while not stop_event.is_set():
                cmd_key = self._poll_console_key()
                if cmd_key is None:
                    stop_event.wait(0.05)
                    continue
                if cmd_key == "m":
                    muted = self.toggle_live_mic_mute()
                    if muted:
                        print("[Mic MUTED - press m to resume]")
                    else:
                        print("[Mic LIVE]")
                elif cmd_key == "s":
                    exit_reason = "user_sleep"
                    logger.info("Live session sleep requested by user ('s')")
                    stop_event.set()
                    break
                elif cmd_key == "q":
                    exit_reason = "user_quit"
                    logger.info("Live session exit requested by user ('q')")
                    stop_event.set()
                    break

        ctrl_thread = threading.Thread(target=_cli_control_listener, daemon=True, name="jarvis-live-ctrl")
        ctrl_thread.start()

        mode_label = "Voice-In -> Text-Out" if active_modality == "TEXT" else "Voice-In -> Audio-Out"
        try:
            try:
                logger.info("Connecting Live session with native google_search + function_declarations")
                async with live_client.aio.live.connect(
                    model=self.config.gemini_live_model,
                    config=live_config,
                ) as session:
                    print(f"[Live] Connected ({mode_label} | Google Search active). [Mic LIVE]")
                    loop_reason = await self._run_live_session_loop(
                        session, stop_event, response_modality=active_modality
                    )
                    if exit_reason == "unknown":
                        exit_reason = loop_reason
            except Exception as search_exc:
                if stop_event.is_set():
                    raise
                logger.warning(
                    "Live connect with google_search+tools failed (%s); falling back to web_search tool",
                    search_exc,
                )
                fallback_config = self.build_live_connect_config(
                    include_google_search=False,
                    response_modality=active_modality,
                )
                async with live_client.aio.live.connect(
                    model=self.config.gemini_live_model,
                    config=fallback_config,
                ) as session:
                    print(f"[Live] Connected ({mode_label} | web_search tool fallback active). [Mic LIVE]")
                    loop_reason = await self._run_live_session_loop(
                        session, stop_event, response_modality=active_modality
                    )
                    if exit_reason == "unknown":
                        exit_reason = loop_reason
        except (KeyboardInterrupt, asyncio.CancelledError):
            exit_reason = "ctrl_c"
            logger.info("Live session exited via Ctrl+C / cancellation")
        except Exception as exc:
            exit_reason = f"error: {type(exc).__name__}: {exc}"
            logger.exception("native_live session error")
            print(f"\n[Live] Session error (see data/logs/jarvis.log): {exc}")
        finally:
            stop_event.set()
            ctrl_thread.join(timeout=0.5)
            self._flush_console_keys()
            if active_modality == "AUDIO":
                self.voice.stop_pcm_playback()
            self.hud.set_status("Idle")
            logger.info("native_live session ended (reason=%s)", exit_reason)
            print(f"\n[Live] Returned to CLI ({exit_reason}).")
        return exit_reason

    @staticmethod
    def _poll_console_key() -> str | None:
        """Non-blocking single-key console reader using msvcrt on Windows (never blocks stdin)."""
        try:
            import msvcrt

            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                return ch.lower() if ch else None
        except Exception:
            return None
        return None

    @staticmethod
    def _flush_console_keys() -> None:
        """Discard any buffered keypresses in Windows console so they don't pollute You> prompt."""
        try:
            import msvcrt

            while msvcrt.kbhit():
                msvcrt.getwch()
        except Exception:
            pass

    async def _run_live_session_loop(
        self,
        session: Any,
        stop_event: threading.Event,
        response_modality: str | None = None,
    ) -> str:
        """Run concurrent mic-send, multi-turn server-receive, and idle-timeout watchdog."""
        active_modality = (response_modality or self.config.live_response_modality).strip().upper()
        exit_reason = "stopped"
        last_activity_ts = time.monotonic()

        async def _idle_watchdog() -> None:
            nonlocal exit_reason, last_activity_ts
            timeout_sec = float(self.config.live_idle_timeout_sec)
            if timeout_sec <= 0:
                while not stop_event.is_set():
                    await asyncio.sleep(0.5)
                return
            poll_interval = min(0.25, max(0.02, timeout_sec / 4.0))
            while not stop_event.is_set():
                await asyncio.sleep(poll_interval)
                if stop_event.is_set():
                    break
                if active_modality == "AUDIO" and self.voice.is_speaker_active_or_cooling:
                    last_activity_ts = time.monotonic()
                    continue
                if (time.monotonic() - last_activity_ts) >= timeout_sec:
                    exit_reason = "idle_timeout"
                    logger.info("Live session idle timeout (%ss); sleeping", timeout_sec)
                    stop_event.set()
                    break

        async def _stop_event_watcher() -> None:
            while not stop_event.is_set():
                await asyncio.sleep(0.05)

        async def _send_mic() -> None:
            async for pcm_chunk in self.voice.iter_pcm16_chunks(stop_event, chunk_ms=100):
                if stop_event.is_set():
                    break
                if not self.should_send_live_mic_chunk(response_modality=active_modality):
                    continue
                await session.send_realtime_input(
                    audio=types.Blob(data=pcm_chunk, mime_type="audio/pcm;rate=16000")
                )

        async def _recv_server() -> None:
            nonlocal exit_reason, last_activity_ts
            user_buf: list[str] = []
            model_buf: list[str] = []
            streamed_text_inline = False

            def _flush_transcripts() -> None:
                nonlocal streamed_text_inline
                user_txt = "".join(user_buf).strip()
                if user_txt:
                    print(f"\nYou> {user_txt}")
                    self.memory.log_message(self.session_id, "user", user_txt)
                    self._append_chat_history("user", user_txt)
                    if "stop camera" in user_txt.lower():
                        self.camera.stop_stream()
                    user_buf.clear()

                model_txt = "".join(model_buf).strip()
                if model_txt:
                    if streamed_text_inline:
                        print()
                    else:
                        print(f"Jarvis> {model_txt}")
                    self.memory.log_message(self.session_id, "assistant", model_txt)
                    self._append_chat_history("model", model_txt)
                    model_buf.clear()
                streamed_text_inline = False

            while not stop_event.is_set():
                yielded_any = False
                async for response in session.receive():
                    yielded_any = True
                    if stop_event.is_set():
                        break

                    sc = response.server_content
                    if sc is not None:
                        if sc.interrupted:
                            if active_modality == "AUDIO":
                                self.voice.flush_pcm_playback()
                            model_buf.clear()
                            streamed_text_inline = False
                            self.hud.set_status("Listening")
                            print("\n[Live] Interrupted")
                            logger.info("Live session interrupted (barge-in)")

                        if sc.input_transcription and sc.input_transcription.text:
                            last_activity_ts = time.monotonic()
                            user_buf.append(sc.input_transcription.text)

                        if sc.output_transcription and sc.output_transcription.text:
                            last_activity_ts = time.monotonic()
                            model_buf.append(sc.output_transcription.text)

                        if sc.model_turn and sc.model_turn.parts:
                            last_activity_ts = time.monotonic()
                            for part in sc.model_turn.parts:
                                if getattr(part, "text", None):
                                    if user_buf:
                                        _flush_transcripts()
                                    if not streamed_text_inline:
                                        print("Jarvis> ", end="", flush=True)
                                        streamed_text_inline = True
                                    print(part.text, end="", flush=True)
                                    model_buf.append(part.text)
                                if active_modality == "AUDIO" and part.inline_data and part.inline_data.data:
                                    self.voice.enqueue_pcm24(part.inline_data.data)

                        if sc.turn_complete:
                            last_activity_ts = time.monotonic()
                            _flush_transcripts()
                            self.hud.set_status("Listening")
                            if self._pending_end_live_session or self.restart_requested:
                                if active_modality == "AUDIO":
                                    waited = 0.0
                                    while self.voice.is_speaker_active_or_cooling and waited < 5.0:
                                        await asyncio.sleep(0.05)
                                        waited += 0.05
                                self._pending_end_live_session = False
                                exit_reason = (
                                    "self_upgrade_restart" if self.restart_requested else "voice_exit"
                                )
                                logger.info("Ending live session (%s)", exit_reason)
                                stop_event.set()
                                break
                            if self._pending_auto_mute_on_media:
                                if active_modality == "AUDIO":
                                    waited = 0.0
                                    while self.voice.is_speaker_active_or_cooling and waited < 5.0:
                                        await asyncio.sleep(0.05)
                                        waited += 0.05
                                self.live_mic_muted = True
                                self._pending_auto_mute_on_media = False
                                print("[Mic MUTED automatically for YouTube playback - press m to resume]")
                                logger.info("Auto-muted live mic after YouTube playback")

                    tc = response.tool_call
                    if tc is not None and tc.function_calls:
                        last_activity_ts = time.monotonic()
                        _flush_transcripts()
                        self.hud.set_status("Executing")
                        fn_responses: list[types.FunctionResponse] = []
                        for fc in tc.function_calls:
                            res = await self._execute_live_tool_call(fc)
                            fn_responses.append(
                                types.FunctionResponse(
                                    id=fc.id,
                                    name=fc.name,
                                    response=res,
                                )
                            )
                        await session.send_tool_response(function_responses=fn_responses)
                        self.hud.set_status("Listening")

                _flush_transcripts()
                if not yielded_any and not stop_event.is_set():
                    exit_reason = "websocket_closed"
                    logger.info("Live session receive stream closed by server")
                    stop_event.set()
                    break

        send_task = asyncio.create_task(_send_mic(), name="live-send-mic")
        recv_task = asyncio.create_task(_recv_server(), name="live-recv-server")
        watchdog_task = asyncio.create_task(_idle_watchdog(), name="live-idle-watchdog")
        stop_watcher_task = asyncio.create_task(_stop_event_watcher(), name="live-stop-watcher")
        exit_triggers = [recv_task, watchdog_task, stop_watcher_task]
        all_tasks = [send_task, *exit_triggers]

        try:
            _done, _pending = await asyncio.wait(exit_triggers, return_when=asyncio.FIRST_COMPLETED)
            stop_event.set()
            pending = [t for t in all_tasks if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=True),
                        timeout=1.0,
                    )
                except asyncio.TimeoutError:
                    logger.warning("Timed out waiting for cancelled Live tasks to finish")
        except BaseException:
            stop_event.set()
            for task in all_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*all_tasks, return_exceptions=True)
            raise
        return exit_reason

    async def _handle_native_live_stub(self, user_text: str | None = None) -> str:
        """Single-turn fallback when handle_turn is called directly in native_live mode."""
        if self.client is None:
            return "Gemini API key is not configured."
        parts: list[str] = []
        async for delta in self._stream_gemini_text(user_text=user_text):
            parts.append(delta)
        return "".join(parts)

    async def run_wake_standby(self) -> None:
        """
        Continuous offline Wake Word standby loop (0 Gemini tokens until wake word triggers).
        Transitions into native_live on wake, then returns to standby on sleep/idle/voice_exit.
        """
        self.config.wake_word_enabled = True
        standby_stop = threading.Event()

        def _standby_key_watcher() -> None:
            while not standby_stop.is_set():
                key = self._poll_console_key()
                if key == "q":
                    standby_stop.set()
                    break
                standby_stop.wait(0.05)

        watcher = threading.Thread(target=_standby_key_watcher, daemon=True, name="jarvis-wake-ctrl")
        watcher.start()

        print(
            f'\n[Wake] Standby (₹0 tokens) — say "Hey Jarvis" ({self.config.wake_word_model}) to wake, '
            "or press 'q' to return to CLI typing"
        )
        try:
            while not standby_stop.is_set():
                self.hud.set_status("Idle")
                triggered = await asyncio.to_thread(self.voice.wait_for_wake_word, standby_stop)
                if not triggered or standby_stop.is_set():
                    break

                await asyncio.to_thread(self.voice.play_wake_chime)
                print("[Wake] Triggered -> Starting Live session...")
                logger.info("Wake word triggered; entering native_live session")

                reason = await self.run_native_live_session()
                if self.restart_requested or reason == "user_quit":
                    break

                print(
                    '\n[Wake] Standby (₹0 tokens) — say "Hey Jarvis" to wake, '
                    "or press 'q' to return to CLI typing"
                )
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            standby_stop.set()
            watcher.join(timeout=0.5)
            self._flush_console_keys()
            self.hud.set_status("Idle")
            print("\n[Wake] Exited Wake Word standby.")

    async def handle_remote_task(self, task: str, critical: bool = True) -> str:
        """Execute a delegated task from the Raspberry Pi primary agent."""
        logger.info("Remote Pi task (critical=%s): %s", critical, task)
        prompt = (
            f"[Remote task from Raspberry Pi — use fast tools like find_recent_files/read_file first and return a concise summary]\n"
            f"{task}"
        )
        return await self.handle_turn(user_text=prompt, speak=False)

    async def handle_direct_chat(
        self,
        message: str,
        turn_id: str,
        session_id: str = "default",
        source_agent: str = "phone_s24",
    ) -> str:
        """Handle Direct PC /chat turn: pull Pi context, answer, and sync turns/usage back to Pi."""
        pi_url = os.getenv("PI_AGENT_URL", "").strip().rstrip("/")
        headers = {"Authorization": f"Bearer {self.config.pc_worker_token}"} if self.config.pc_worker_token else {}
        ctx_lines: list[str] = []
        if pi_url:
            try:
                import httpx

                async with httpx.AsyncClient(timeout=1.5) as client:
                    mem_resp = await client.get(
                        f"{pi_url}/memory/context",
                        params={"device": "pc", "query": message[:300], "limit": 12},
                        headers=headers,
                    )
                    if mem_resp.status_code == 200:
                        mdata = mem_resp.json()
                        md = str(mdata.get("memory_md", "")).strip()
                        if md:
                            ctx_lines.append("Shared SSD Memory:\n" + md[-1800:])
                        for sk in mdata.get("matched_skills", [])[:3]:
                            ctx_lines.append(f"Skill {sk.get('name')}: {sk.get('description')} (cmd: {sk.get('command')})")
                    resp = await client.get(
                        f"{pi_url}/context/recent",
                        params={"session_id": session_id, "limit": 16},
                        headers=headers,
                    )
                    if resp.status_code == 200:
                        for t in resp.json().get("turns", []):
                            ctx_lines.append(
                                f"[{t.get('source_agent', '')} -> {t.get('target_agent', '')}] {t.get('role', 'user')}: {str(t.get('content', ''))[:300]}"
                            )
            except Exception as exc:
                logger.debug("Pi context pull skipped: %s", exc)

        prompt = (
            f"[Direct {source_agent} -> pc_worker]\nRecent Cross-Device Context:\n"
            + "\n".join(ctx_lines)
            + f"\n\nUser: {message}"
            if ctx_lines
            else message
        )
        self._active_turn_id = turn_id
        self._record_progress(turn_id, "Analyzing request on Windows PC...", "running")
        try:
            reply = await self.handle_turn(user_text=prompt, speak=False)
            # Guard against 0-tool promise-only replies (e.g. "ஒரு நிமிஷம் செக் பண்றேன்")
            if self.client is not None and any(
                p in reply.lower()
                for p in ("செக் பண்றேன்", "ரன் பண்றேன்", "ஓபன் பண்றேன்", "checking now", "i'll check", "one minute")
            ):
                self._record_progress(turn_id, "Forcing tool execution on Windows PC...", "running")
                tools = self._get_tool_callables(include_live_tools=False)
                force_cfg = types.GenerateContentConfig(
                    system_instruction=self._build_system_instruction(),
                    tools=tools,
                    temperature=0.2,
                    tool_config=types.ToolConfig(
                        function_calling_config=types.FunctionCallingConfig(mode="ANY")
                    ),
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                )
                forced = await asyncio.to_thread(
                    self.client.models.generate_content,
                    model=self.config.gemini_model,
                    contents=prompt,
                    config=force_cfg,
                )
                fcs = getattr(forced, "function_calls", None) or []
                if fcs:
                    tool_map = {fn.__name__: fn for fn in tools}
                    fn_parts: list[types.Part] = []
                    for fc in fcs:
                        fn_name = fc.name or ""
                        fn_args = dict(fc.args) if fc.args else {}
                        self._record_progress(turn_id, f"Running {fn_name} on PC...", "running")
                        fn = tool_map.get(fn_name)
                        if fn is None:
                            res: Any = {"ok": False, "error": f"Unknown tool: {fn_name}"}
                        else:
                            try:
                                res = await asyncio.to_thread(fn, **fn_args)
                            except Exception as exc:
                                res = {"ok": False, "error": str(exc)}
                        fn_parts.append(types.Part.from_function_response(name=fn_name, response={"result": res}))
                    self._record_progress(turn_id, "Summarizing PC result...", "running")
                    follow_resp = await asyncio.to_thread(
                        self.client.models.generate_content,
                        model=self.config.gemini_model,
                        contents=[
                            types.Content(role="user", parts=[types.Part.from_text(text=prompt)]),
                            forced.candidates[0].content,
                            types.Content(role="user", parts=fn_parts),
                        ],
                        config=types.GenerateContentConfig(
                            system_instruction=self._build_system_instruction(),
                            tools=tools,
                            temperature=0.35,
                        ),
                    )
                    if (follow_resp.text or "").strip():
                        reply = (follow_resp.text or "").strip()
            if not (reply or "").strip():
                reply = "I finished running the steps, but no text response was produced. Please try again."
        finally:
            self._progress_state.pop(turn_id, None)
            self._active_turn_id = None

        turns_to_sync = [
            {
                "turn_id": turn_id,
                "session_id": session_id,
                "source_agent": source_agent,
                "target_agent": "pc_worker",
                "role": "user",
                "content": message,
            },
            {
                "turn_id": f"{turn_id}-reply",
                "session_id": session_id,
                "source_agent": "pc_worker",
                "target_agent": source_agent,
                "role": "assistant",
                "content": reply,
            },
        ]
        queue_file = self.config.data_dir / "pending_pi_sync.jsonl"
        if queue_file.exists():
            try:
                for line in queue_file.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        turns_to_sync.insert(0, json.loads(line))
            except Exception:
                pass

        synced = False
        if pi_url:
            try:
                import httpx

                async with httpx.AsyncClient(timeout=3.0) as client:
                    r1 = await client.post(f"{pi_url}/sync/turns", headers=headers, json={"turns": turns_to_sync})
                    await client.post(
                        f"{pi_url}/memory/turn",
                        headers=headers,
                        json={
                            "device": "pc",
                            "user_text": message,
                            "assistant_text": reply,
                            "metadata": {"session_id": session_id, "turn_id": turn_id},
                        },
                    )
                    await client.post(
                        f"{pi_url}/sync/state",
                        headers=headers,
                        json={
                            "memories": [],
                            "usage": [{"model": self.config.gemini_model, "input_tokens": 0, "output_tokens": 0, "source": "pc_worker_direct"}],
                        },
                    )
                    synced = r1.status_code == 200
            except Exception as exc:
                logger.debug("Pi sync queued locally (%s)", exc)

        if synced:
            if queue_file.exists():
                queue_file.unlink(missing_ok=True)
        else:
            try:
                with queue_file.open("a", encoding="utf-8") as fh:
                    for t in turns_to_sync[-2:]:
                        fh.write(json.dumps(t) + "\n")
            except Exception:
                pass
        return reply

    async def handle_direct_audio_chat(
        self,
        wav_bytes: bytes,
        turn_id: str,
        session_id: str = "default",
        source_agent: str = "phone_s24",
        locale: str = "ta-IN",
    ) -> str:
        """Handle Direct PC /chat/audio turn using the local WAV clip without retaining audio in history."""
        reply = await self.handle_turn(
            user_text=f"[Remote voice from {source_agent}, locale={locale}]",
            audio_wav_bytes=wav_bytes,
            speak=False,
        )
        pi_url = os.getenv("PI_AGENT_URL", "").strip().rstrip("/")
        if pi_url:
            headers = {"Authorization": f"Bearer {self.config.pc_worker_token}"} if self.config.pc_worker_token else {}
            turns = [
                {
                    "turn_id": turn_id,
                    "session_id": session_id,
                    "source_agent": source_agent,
                    "target_agent": "pc_worker",
                    "role": "user",
                    "content": "[voice utterance]",
                },
                {
                    "turn_id": f"{turn_id}-reply",
                    "session_id": session_id,
                    "source_agent": "pc_worker",
                    "target_agent": source_agent,
                    "role": "assistant",
                    "content": reply,
                },
            ]
            try:
                import httpx

                async with httpx.AsyncClient(timeout=3.0) as client:
                    await client.post(f"{pi_url}/sync/turns", headers=headers, json={"turns": turns})
                    await client.post(
                        f"{pi_url}/memory/turn",
                        headers=headers,
                        json={
                            "device": "pc",
                            "user_text": "[voice utterance]",
                            "assistant_text": reply,
                            "metadata": {"session_id": session_id, "turn_id": turn_id},
                        },
                    )
            except Exception:
                pass
        return reply

    async def handle_live_ws(self, websocket: Any) -> None:
        """Bridge a Phone /live/ws WebSocket directly to Gemini Live on the PC worker."""
        import json
        import re

        await websocket.accept()
        live_model = self.config.gemini_live_model or "gemini-3.8-live"
        switch_requested = asyncio.Event()

        def switch_to_default_mode(reason: str = "user_requested") -> dict[str, Any]:
            """Switch back from Gemini Live mode to Default Mode."""
            switch_requested.set()
            return {"ok": True, "mode": "default", "reason": reason}

        qparams = getattr(websocket, "query_params", {}) or {}
        is_bro_live = str(qparams.get("mode", "")).strip().lower() == "bro_live"
        sensitivity = str(qparams.get("sensitivity", "HIGH")).strip().upper()
        vocab_hint = (
            "\n[B.R.O. Live Vocabulary Hint]\n"
            "Expect terms: tonypi, jarvis-pc, B.R.O., and natural Tamil/English (Tanglish) code-switching."
            if is_bro_live
            else ""
        )
        realtime_cfg = None
        if is_bro_live:
            sens = (
                types.StartSensitivity.START_SENSITIVITY_LOW
                if sensitivity == "LOW"
                else types.StartSensitivity.START_SENSITIVITY_HIGH
            )
            realtime_cfg = types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=sens,
                    prefix_padding_ms=150,
                    silence_duration_ms=500,
                )
            )

        live_tools = [*self._get_tool_callables(include_live_tools=True), switch_to_default_mode]
        tool_map = {fn.__name__: fn for fn in live_tools}
        live_cfg = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            system_instruction=(
                self._build_system_instruction()
                + vocab_hint
                + "\n\n[Gemini Live Mode Active]\n"
                "If the user says 'go to default mode', 'switch to default mode', 'bye', 'bye bye', 'goodbye', or 'see you later', "
                "immediately call switch_to_default_mode()."
            ),
            tools=live_tools,
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            realtime_input_config=realtime_cfg,
        )
        default_mode_re = re.compile(
            r"\b(go to|switch to|back to)\s+default\s+mode\b|\b(bye(\s+bye)?|goodbye|see\s+you\s+later)\b",
            re.IGNORECASE,
        )
        self.hud.set_status("Listening")
        try:
            live_client = genai.Client(
                api_key=self.config.gemini_api_key,
                http_options={"api_version": "v1beta"},
            )
            async with live_client.aio.live.connect(model=live_model, config=live_cfg) as live_session:
                await websocket.send_text(json.dumps({"type": "ready", "model": live_model}))

                async def _ws_to_gemini() -> None:
                    while not switch_requested.is_set():
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        raw_bytes = msg.get("bytes")
                        if raw_bytes:
                            await live_session.send_realtime_input(
                                audio=types.Blob(data=raw_bytes, mime_type="audio/pcm;rate=16000")
                            )
                            continue
                        raw_text = msg.get("text")
                        if raw_text:
                            try:
                                data = json.loads(raw_text)
                                if data.get("type") == "close":
                                    break
                                if data.get("type") == "text" and data.get("text"):
                                    await live_session.send_realtime_input(text=str(data["text"]))
                            except Exception:
                                pass

                async def _gemini_to_ws() -> None:
                    user_buf: list[str] = []
                    model_buf: list[str] = []
                    try:
                        while not switch_requested.is_set():
                            async for response in live_session.receive():
                                if switch_requested.is_set():
                                    break
                                sc = getattr(response, "server_content", None)
                                if sc is not None:
                                    if getattr(sc, "interrupted", False):
                                        await websocket.send_text(json.dumps({"type": "interrupted"}))
                                    in_tx = getattr(sc, "input_transcription", None)
                                    if in_tx and getattr(in_tx, "text", None):
                                        txt = str(in_tx.text)
                                        user_buf.append(txt)
                                        if default_mode_re.search("".join(user_buf)):
                                            switch_requested.set()
                                            await websocket.send_text(
                                                json.dumps({"type": "mode_switch", "mode": "default"})
                                            )
                                            return
                                    out_tx = getattr(sc, "output_transcription", None)
                                    if out_tx and getattr(out_tx, "text", None):
                                        model_buf.append(str(out_tx.text))
                                    mt = getattr(sc, "model_turn", None)
                                    if mt and getattr(mt, "parts", None):
                                        for part in mt.parts:
                                            inline = getattr(part, "inline_data", None)
                                            if inline and getattr(inline, "data", None):
                                                await websocket.send_bytes(inline.data)
                                    if getattr(sc, "turn_complete", False):
                                        u_full = "".join(user_buf).strip()
                                        m_full = "".join(model_buf).strip()
                                        user_buf.clear()
                                        model_buf.clear()
                                        if u_full:
                                            await websocket.send_text(
                                                json.dumps({"type": "transcript", "role": "user", "text": u_full})
                                            )
                                        if m_full:
                                            await websocket.send_text(
                                                json.dumps({"type": "transcript", "role": "assistant", "text": m_full})
                                            )
                                        await websocket.send_text(json.dumps({"type": "turn_complete"}))

                                tc = getattr(response, "tool_call", None)
                                if tc and getattr(tc, "function_calls", None):
                                    self.hud.set_status("Executing")
                                    fn_responses: list[types.FunctionResponse] = []
                                    for fc in tc.function_calls:
                                        fn_name = fc.name or ""
                                        fn_args = dict(fc.args) if fc.args else {}
                                        fn = tool_map.get(fn_name)
                                        if fn is None:
                                            res: Any = {"ok": False, "error": f"Unknown tool: {fn_name}"}
                                        else:
                                            try:
                                                res = await asyncio.to_thread(fn, **fn_args)
                                            except Exception as exc:
                                                res = {"ok": False, "error": str(exc)}
                                        fn_responses.append(
                                            types.FunctionResponse(
                                                id=fc.id,
                                                name=fn_name,
                                                response={"result": res},
                                            )
                                        )
                                    await live_session.send_tool_response(function_responses=fn_responses)
                                    self.hud.set_status("Listening")
                                    if switch_requested.is_set():
                                        await websocket.send_text(
                                            json.dumps({"type": "mode_switch", "mode": "default"})
                                        )
                                        return
                    except Exception as exc:
                        err_s = str(exc)
                        if "1008" in err_s or "inactivity" in err_s.lower():
                            logger.info("Gemini Live closed gracefully on client inactivity (1008).")
                        else:
                            raise

                async def _live_heartbeat() -> None:
                    while not switch_requested.is_set():
                        await asyncio.sleep(20.0)
                        try:
                            await websocket.send_text(json.dumps({"type": "ping"}))
                        except Exception:
                            break

                t1 = asyncio.create_task(_ws_to_gemini())
                t2 = asyncio.create_task(_gemini_to_ws())
                t3 = asyncio.create_task(_live_heartbeat())
                done, pending = await asyncio.wait({t1, t2, t3}, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except Exception as exc:
            try:
                await websocket.send_text(json.dumps({"type": "error", "error": str(exc)}))
            except Exception:
                pass
        finally:
            self.hud.set_status("Idle")
            try:
                await websocket.close()
            except Exception:
                pass

    def get_health_extras(self) -> dict[str, Any]:
        return {
            "ws_connected": self.ws_client.connected,
            "workspace_dir": str(self.config.bro_workspace_dir),
            "idle_guard": self.idle_guard.status(),
        }

    async def handle_ws_command(self, frame: dict[str, Any]) -> dict[str, Any]:
        session_id = str(frame.get("session_id") or "default")
        job_id = str(frame.get("job_id") or uuid.uuid4().hex[:10])
        msg = str(frame.get("message") or frame.get("command") or "").strip()
        if not msg:
            return {"ok": False, "error": "Empty command"}
        return await self.handle_execute_route({"command": msg, "session_id": session_id, "job_id": job_id})

    async def handle_execute_route(self, body: dict[str, Any]) -> dict[str, Any]:
        cmd = str(body.get("command") or body.get("message") or body.get("task") or "").strip()
        if not cmd:
            return {"ok": False, "error": "Missing command"}
        session_id = str(body.get("session_id") or "default")
        job_id = str(body.get("job_id") or body.get("turn_id") or uuid.uuid4().hex[:10])
        self.idle_guard.begin_job()
        try:
            await self.ws_client.emit_step(session_id, job_id, "plan", "Executing on Windows PC", cmd[:120])
            reply = await self.handle_direct_chat(cmd, turn_id=job_id, session_id=session_id, source_agent="pi_bro")
            attachments = self._turn_attachments.get(job_id, [])
            await self.ws_client.emit_step(session_id, job_id, "completed", "PC execution finished", reply[:160])
            return {"ok": True, "job_id": job_id, "reply": reply, "attachments": attachments}
        finally:
            self.idle_guard.end_job()

    async def handle_analyze_route(self, body: dict[str, Any]) -> dict[str, Any]:
        self.idle_guard.begin_job()
        try:
            return await self.analyzer.analyze(
                query=str(body.get("query") or "Summarize this concisely with exact references."),
                file_id=str(body.get("file_id") or ""),
                local_path=str(body.get("local_path") or body.get("path") or ""),
                session_id=str(body.get("session_id") or "default"),
                job_id=str(body.get("job_id") or uuid.uuid4().hex[:10]),
            )
        finally:
            self.idle_guard.end_job()

    async def handle_build_route(self, body: dict[str, Any]) -> dict[str, Any]:
        self.idle_guard.begin_job()
        try:
            return await self.builder.build(
                project_name=str(body.get("project_name") or "bro_app"),
                spec=str(body.get("spec") or body.get("prompt") or ""),
                mode=str(body.get("mode") or "autonomous").lower(),
                test_command=str(body.get("test_command") or ""),
                session_id=str(body.get("session_id") or "default"),
                job_id=str(body.get("job_id") or uuid.uuid4().hex[:10]),
                upload_zip=bool(body.get("upload_zip", True)),
            )
        finally:
            self.idle_guard.end_job()

    def apply_config_sync(self, frame: dict[str, Any]) -> None:
        """Apply active LLM provider and API keys pushed by tonypi over /ws/pc."""
        prov = str(frame.get("llm_provider") or "").strip().lower()
        if prov in ("gemini", "deepseek", "nvidia"):
            self.active_llm_provider = prov
        g_key = str(frame.get("gemini_api_key") or "").strip()
        if g_key and g_key != self.config.gemini_api_key:
            os.environ["GEMINI_API_KEY"] = g_key
            self.config.gemini_api_key = g_key
            self.client = genai.Client(api_key=g_key, http_options={"api_version": "v1alpha"})
        d_key = str(frame.get("deepseek_api_key") or "").strip()
        if d_key:
            os.environ["DEEPSEEK_API_KEY"] = d_key
        nv_key = str(frame.get("nvidia_api_key") or "").strip()
        nv_mod = str(frame.get("nvidia_model") or "").strip()
        if nv_key:
            os.environ["NVIDIA_API_KEY"] = nv_key
        if nv_mod:
            os.environ["NVIDIA_MODEL"] = nv_mod

        if self.active_llm_provider == "nvidia" and nv_key:
            self.deepseek_pc.BASE_URL = "https://integrate.api.nvidia.com/v1"
            self.deepseek_pc.MODEL_ID = nv_mod or "moonshotai/kimi-k3.1-pro"
            self.deepseek_pc._api_key = nv_key
            self.deepseek_pc._client = None
        else:
            self.deepseek_pc.BASE_URL = "https://inference.verda.com/v1"
            self.deepseek_pc.MODEL_ID = "deepseek-4-1-flash-1214"
            if d_key:
                self.deepseek_pc._api_key = d_key
                self.deepseek_pc._client = None
        logger.info("Applied config_sync from tonypi: provider=%s", self.active_llm_provider)

    def _start_mcp_background_server(self) -> tuple[Any | None, asyncio.Task[None] | None]:
        """Start the FastMCP + /run-task + /chat HTTP server in the background for Raspberry Pi & Phone bridge."""
        try:
            import uvicorn
            from mcp_server import build_mcp_server

            loop = asyncio.get_running_loop()
            logging.getLogger().addHandler(self.log_forwarder)
            self.log_forwarder.start(loop)
            self.ws_client.start(loop)
            self.idle_guard.start(loop)

            _, app = build_mcp_server(
                self.config,
                safety=self.safety,
                memory=self.memory,
                skills=self.skills,
                camera=self.camera,
                task_handler=self.handle_remote_task,
                chat_handler=self.handle_direct_chat,
                audio_chat_handler=self.handle_direct_audio_chat,
                live_ws_handler=self.handle_live_ws,
                progress_handler=self.get_turn_progress,
                attachments_handler=lambda tid: self._turn_attachments.pop(tid, []),
                file_lookup_handler=lambda fid: self._outbound_files.get(fid),
                execute_handler=self.handle_execute_route,
                analyze_handler=self.handle_analyze_route,
                build_handler=self.handle_build_route,
                health_extras_handler=self.get_health_extras,
            )
            uv_cfg = uvicorn.Config(
                app,
                host=self.config.mcp_host,
                port=self.config.mcp_port,
                log_level="warning",
                access_log=False,
                log_config=None,
            )
            server = uvicorn.Server(uv_cfg)
            server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            task = asyncio.create_task(server.serve(), name="pc-mcp-server")
            logger.info("PC worker HTTP/MCP server listening on %s:%s", self.config.mcp_host, self.config.mcp_port)
            return server, task
        except Exception as exc:
            logger.warning("Failed to start background PC worker HTTP server: %s", exc)
            return None, None

    async def run_cli(
        self,
        start_live: bool = False,
        start_wake: bool = False,
        start_voice_text: bool = False,
        start_text: bool = False,
        start_daemon: bool = False,
    ) -> None:
        """Interactive terminal loop for Jarvis."""
        self.hud.start()
        self.daemon.start(loop=asyncio.get_running_loop())
        mcp_server, mcp_task = self._start_mcp_background_server()
        await self.mcp_client.discover_all_tools()
        stop_wake = threading.Event()
        if not start_text and not start_daemon and self.config.voice_mode != "text":
            self.voice.start_wake_word_listener(
                on_wake=lambda: logger.info("Wake Word Detected: Jarvis listening..."),
                stop_event=stop_wake,
            )

        print(
            "Jarvis PC Assistant ready. Commands: /voice-text, /live, /wake, /task <goal>, "
            "/jobs, /skills, /budget, /mcp reload, /quit."
        )
        try:
            if start_daemon:
                logger.info("Running in headless --daemon mode; serving HTTP/MCP on %s:%s", self.config.mcp_host, self.config.mcp_port)
                while not self.restart_requested:
                    await asyncio.sleep(1.0)
                return

            if start_wake:
                await self.run_wake_standby()
                if self.restart_requested:
                    return
            elif start_live:
                await self.run_native_live_session()
                if self.restart_requested:
                    return
            elif not start_text and (start_voice_text or self.config.voice_mode == "vad_text"):
                await self.run_vad_text_loop()
                if self.restart_requested:
                    return

            while True:
                if self.restart_requested:
                    break
                try:
                    user_input = await asyncio.to_thread(input, "\nYou> ")
                except EOFError:
                    if not sys.stdin or not sys.stdin.isatty():
                        logger.info("Non-interactive stdin closed; keeping PC HTTP/MCP server alive in background.")
                        while not self.restart_requested:
                            await asyncio.sleep(1.0)
                    break
                except (KeyboardInterrupt, asyncio.CancelledError):
                    break
                cmd = user_input.strip()
                if not cmd:
                    continue
                if cmd.lower() in {"/quit", "exit", "quit"}:
                    break
                if cmd.lower() == "/mic":
                    self.hud.set_status("Listening")
                    print("Listening for 5 seconds...")
                    wav_bytes = await asyncio.to_thread(self.voice.record_wav_bytes, 5.0)
                    reply = await self.handle_turn(audio_wav_bytes=wav_bytes, speak=True)
                    print(f"Jarvis> {reply}")
                    continue
                if cmd.lower() in {"/voice-text", "/voice-text silent"}:
                    tts_flag = False if cmd.lower() == "/voice-text silent" else None
                    await self.run_vad_text_loop(tts_enabled=tts_flag)
                    if self.restart_requested:
                        break
                    continue
                if cmd.lower() in {"/live", "/live text", "/live audio"}:
                    modality_override = None
                    if cmd.lower() == "/live text":
                        modality_override = "TEXT"
                    elif cmd.lower() == "/live audio":
                        modality_override = "AUDIO"
                    await self.run_native_live_session(response_modality=modality_override)
                    if self.restart_requested:
                        break
                    continue
                if cmd.lower() == "/wake":
                    await self.run_wake_standby()
                    if self.restart_requested:
                        break
                    continue
                if cmd.lower() == "/stopcam":
                    self.camera.stop_stream()
                    print("Jarvis> Camera stopped and hardware released.")
                    continue
                if cmd.lower().startswith("/task "):
                    goal = cmd[6:].strip()
                    if not goal:
                        print("Usage: /task <goal>")
                        continue
                    res = await self.task_runner.run_autonomous_task(goal)
                    print(f"Jarvis [Task #{res.get('run_id')}]> {res.get('status')}: {res.get('summary')}")
                    continue
                if cmd.lower() == "/jobs":
                    jobs = self.daemon.list_scheduled_tasks()
                    if not jobs:
                        print("No scheduled jobs.")
                    else:
                        for j in jobs:
                            print(f"- {j['name']} ({j['schedule_expr']}) enabled={bool(j['enabled'])} -> {j['goal']}")
                    continue
                if cmd.lower() == "/skills":
                    skills = self.knowledge.list_skills()
                    if not skills:
                        print("No procedural skills saved yet.")
                    else:
                        for s in skills:
                            print(f"- {s['name']}: {s['trigger_description']}")
                    continue
                if cmd.lower() == "/budget":
                    b = self.budget.get_budget_status()
                    print(
                        f"Budget ({b['date']}): ₹{b['daily_spend_inr']:.4f} / ₹{b['daily_budget_inr']:.2f} "
                        f"(remaining ₹{b['remaining_inr']:.4f}, exceeded={b['exceeded']})"
                    )
                    continue
                if cmd.lower() == "/mcp reload":
                    tools = await self.mcp_client.discover_all_tools()
                    print(f"MCP reloaded: {len(tools)} external tools discovered.")
                    continue

                reply = await self.handle_turn(user_text=cmd, speak=True)
                print(f"Jarvis> {reply}")
                if self.restart_requested:
                    break
        except (EOFError, KeyboardInterrupt, asyncio.CancelledError):
            logger.info("CLI exited cleanly via EOF/Ctrl+C")
        finally:
            stop_wake.set()
            if mcp_server is not None:
                mcp_server.should_exit = True
            if mcp_task is not None and not mcp_task.done():
                mcp_task.cancel()
                await asyncio.gather(mcp_task, return_exceptions=True)
            self.daemon.shutdown()
            self.camera.stop_stream()
            self.hud.stop()
            self.memory.close()

    async def _run_hybrid_live_loop(self) -> None:
        """Continuous RMS-VAD loop for hybrid_tts fallback mode."""
        print("Calibrating ambient noise floor...")
        noise = await asyncio.to_thread(self.voice.calibrate_noise_floor)
        print(f"Live VAD mode active (noise floor RMS={noise:.1f}). Press Ctrl+C to stop.")
        try:
            while True:
                self.hud.set_status("Listening")
                wav_bytes = await asyncio.to_thread(self.voice.listen_until_silence)
                if not wav_bytes:
                    continue
                reply = await self.handle_turn(audio_wav_bytes=wav_bytes, speak=True)
                print(f"Jarvis> {reply}")
        except (KeyboardInterrupt, asyncio.CancelledError):
            self.voice.stop_speaking()
            self.hud.set_status("Idle")
            print("\nExited /live voice mode.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Jarvis PC Assistant")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Launch directly into live voice mode.",
    )
    parser.add_argument(
        "--wake",
        action="store_true",
        help="Launch directly into offline wake-word standby mode.",
    )
    parser.add_argument(
        "--voice-text",
        action="store_true",
        help="Launch directly into local-VAD Voice-In -> Text-Out mode.",
    )
    parser.add_argument(
        "--text",
        action="store_true",
        help="Launch directly into CLI text mode (skips voice_mode=vad_text auto-start).",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="Run headlessly in the background serving the HTTP/MCP bridge without reading stdin.",
    )
    args = parser.parse_args()

    cfg = get_config()
    setup_logging(cfg.log_file)
    agent = LocalPCAgent(config=cfg)
    try:
        asyncio.run(
            agent.run_cli(
                start_live=args.live,
                start_wake=args.wake,
                start_voice_text=args.voice_text,
                start_text=args.text,
                start_daemon=args.daemon,
            )
        )
    except (KeyboardInterrupt, EOFError):
        pass
    if agent.restart_requested:
        logger.info("Exiting with code %s for self-upgrade relaunch", RESTART_EXIT_CODE)
        sys.exit(RESTART_EXIT_CODE)


if __name__ == "__main__":
    main()
