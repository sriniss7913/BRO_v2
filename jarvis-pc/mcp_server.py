"""FastMCP Streamable HTTP server for Raspberry Pi 4 hub readiness."""

from __future__ import annotations

import asyncio
import base64
import os
import secrets
import shutil
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.websockets import WebSocket

from antigravity_supervisor import AntigravitySupervisor
from config import JarvisConfig, get_config
from memory_engine import MemoryEngine
from safety import SafetyGate
from skill_manager import SkillManager
from tools_pc.camera_stream import CameraStreamManager
from tools_pc.gui_vision import GuiVisionTools
from tools_pc.lan_devices import LanDeviceTools
from tools_pc.system_ops import SystemOpsTools
from tools_pc.youtube_media import YouTubeMediaTools


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Enforces `Authorization: Bearer <PC_WORKER_TOKEN>` on all routes except `/health`."""

    def __init__(self, app: Any, expected_token: str) -> None:
        super().__init__(app)
        self.expected_token = expected_token

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        if request.url.path == "/health":
            return await call_next(request)

        if not self.expected_token:
            return JSONResponse(
                {"error": "Server misconfigured: PC_WORKER_TOKEN is empty."},
                status_code=503,
            )

        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse({"error": "Missing Bearer token"}, status_code=401)

        provided = auth_header[len("Bearer ") :].strip()
        if not secrets.compare_digest(provided, self.expected_token):
            return JSONResponse({"error": "Invalid Bearer token"}, status_code=401)

        return await call_next(request)


def build_mcp_server(
    config: JarvisConfig,
    safety: SafetyGate | None = None,
    memory: MemoryEngine | None = None,
    skills: SkillManager | None = None,
    camera: CameraStreamManager | None = None,
    task_handler: Callable[[str, bool], Awaitable[str]] | None = None,
    chat_handler: Callable[[str, str, str, str], Awaitable[str]] | None = None,
    audio_chat_handler: Callable[[bytes, str, str, str, str], Awaitable[str]] | None = None,
    live_ws_handler: Callable[[WebSocket], Awaitable[None]] | None = None,
    progress_handler: Callable[[str], dict[str, Any]] | None = None,
    attachments_handler: Callable[[str], list[dict[str, Any]]] | None = None,
    file_lookup_handler: Callable[[str], dict[str, Any] | None] | None = None,
    execute_handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    analyze_handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    build_handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    health_extras_handler: Callable[[], dict[str, Any]] | None = None,
) -> tuple[Any, Starlette]:
    """Construct the FastMCP/MCPServer instance and Starlette ASGI app with /health and Bearer auth."""
    try:
        from mcp.server.mcpserver import MCPServer as FastMCP
    except ImportError:  # pragma: no cover - mcp < 2.0 compatibility
        from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]

    safety_gate = safety or SafetyGate(config)
    memory_engine = memory or MemoryEngine(config)
    skill_mgr = skills or SkillManager(config)
    yt_tools = YouTubeMediaTools()
    sys_tools = SystemOpsTools(config, safety_gate)
    gui_tools = GuiVisionTools()
    lan_tools = LanDeviceTools()
    cam_mgr = camera or CameraStreamManager(config, safety_gate)
    agy_sup = AntigravitySupervisor(config)

    mcp = FastMCP("jarvis-pc-worker")

    # === Media & Volume ===
    @mcp.tool()
    def play_youtube(query: str) -> dict[str, Any]:
        """Search YouTube for the top video matching query and open it in the browser."""
        return yt_tools.play_youtube(query)

    @mcp.tool()
    def media_control(action: str) -> dict[str, Any]:
        """Control OS media playback: play_pause, next, prev, stop, volume_up, volume_down, mute."""
        return yt_tools.media_control(action)

    @mcp.tool()
    def set_volume(level_percent: int) -> dict[str, Any]:
        """Set Windows master volume (0-100)."""
        return yt_tools.set_volume(level_percent)

    # === System & Files ===
    @mcp.tool()
    def run_shell(command: str, shell: str = "powershell") -> dict[str, Any]:
        """Run a PowerShell or CMD command guarded by the safety tier engine."""
        return sys_tools.run_shell(command, shell=shell)

    @mcp.tool()
    def launch_app(target: str) -> dict[str, Any]:
        """Launch a local application or file using discovered Windows apps first."""
        from app_discovery import resolve_app_path
        resolved = resolve_app_path(target)
        res = sys_tools.launch_app(resolved or target)
        if not res.get("ok") and resolved is None:
            return {"ok": False, "error_code": "app_not_found", "error": f"Application '{target}' not found in discovered apps."}
        return res

    @mcp.tool()
    def get_system_status() -> dict[str, Any]:
        """Get CPU/RAM usage, top processes, and Docker container status."""
        return sys_tools.get_system_status()

    @mcp.tool()
    def read_file(path: str) -> dict[str, Any]:
        """Read a local file."""
        return sys_tools.read_file(path)

    @mcp.tool()
    def write_file(path: str, content: str) -> dict[str, Any]:
        """Write a file (workspace-scoped via SafetyGate)."""
        return sys_tools.write_file(path, content)

    # === GUI & Screen Vision ===
    @mcp.tool()
    def capture_screenshot_b64(monitor_index: int = 1) -> str:
        """Capture an on-demand screenshot and return base64 JPEG."""
        return base64.b64encode(gui_tools.capture_screenshot(monitor_index=monitor_index)).decode("ascii")

    @mcp.tool()
    def get_active_window() -> dict[str, Any]:
        """Get the currently focused window title and bounds."""
        return gui_tools.get_active_window()

    @mcp.tool()
    def focus_window(title_substring: str) -> dict[str, Any]:
        """Focus a window matching title_substring."""
        return gui_tools.focus_window(title_substring)

    @mcp.tool()
    def gui_click(x: int, y: int, button: str = "left", clicks: int = 1) -> dict[str, Any]:
        """Click at screen coordinates (x, y)."""
        return gui_tools.gui_click(x, y, button=button, clicks=clicks)

    @mcp.tool()
    def gui_type(text: str) -> dict[str, Any]:
        """Type text into the focused window."""
        return gui_tools.gui_type(text)

    # === LAN & Devices ===
    @mcp.tool()
    def arp_scan() -> list[dict[str, str]]:
        """List active LAN devices from the local ARP table."""
        return lan_tools.arp_scan()

    @mcp.tool()
    def check_port(host: str, port: int) -> dict[str, Any]:
        """Check if a TCP port is open on a LAN host."""
        return lan_tools.check_port(host, port)

    @mcp.tool()
    def discover_onvif_devices() -> list[dict[str, str]]:
        """Discover ONVIF-capable Wi-Fi cameras on the local subnet."""
        return lan_tools.discover_onvif_devices()

    # === Strictly Opt-In Camera ===
    @mcp.tool()
    def camera_capture_frame_b64(reason: str = "Remote camera frame request") -> str:
        """Capture one webcam JPEG frame (requires explicit Tier-3 user consent)."""
        jpeg = cam_mgr.capture_single_frame(reason=reason)
        return base64.b64encode(jpeg).decode("ascii")

    @mcp.tool()
    def camera_stop_stream() -> dict[str, Any]:
        """Immediately stop webcam streaming and release hardware."""
        cam_mgr.stop_stream()
        return {"ok": True, "camera_enabled": config.CAMERA_ENABLED, "live_stream_active": config.LIVE_STREAM_ACTIVE}

    # === Coding Supervisor, Memory & Skills ===
    @mcp.tool()
    def run_agy_task(repo_path: str, task_prompt: str) -> dict[str, Any]:
        """Run Antigravity (`agy`) CLI on a workspace repo with pytest/ruff verification loop."""
        return agy_sup.run_task(repo_path, task_prompt)

    @mcp.tool()
    def search_memory(query: str, limit: int = 5) -> list[dict[str, str]]:
        """Search past Jarvis conversation sessions using SQLite FTS5."""
        return memory_engine.search_sessions(query, limit=limit)

    @mcp.tool()
    def save_memory(target: str, entry: str) -> str:
        """Append a concise note to USER.md ('user') or MEMORY.md ('memory')."""
        tgt = "user" if target.strip().lower() == "user" else "memory"
        return memory_engine.append_memory(tgt, entry)

    @mcp.tool()
    def load_skill(name: str) -> str:
        """Load full instructions for a saved skill."""
        return skill_mgr.load_skill(name)

    @mcp.tool()
    def save_skill(name: str, description: str, instructions: str) -> str:
        """Save a reusable skill as SKILL.md."""
        path = skill_mgr.save_skill(name, description, instructions)
        return str(path)

    async def health(_request: Request) -> JSONResponse:
        from app_discovery import build_pc_device_manifest, discover_apps_and_projects, get_windows_session_info
        sess_type, sess_id = get_windows_session_info()
        disc = discover_apps_and_projects()
        payload: dict[str, Any] = {
            "status": "ok",
            "service": "jarvis-pc-worker",
            "session_type": sess_type,
            "session_id": sess_id,
            "discovered_apps_count": len(disc["apps"]),
            "projects": disc["projects"],
            "camera_enabled": config.CAMERA_ENABLED,
            "live_stream_active": config.LIVE_STREAM_ACTIVE,
            "device_manifest": build_pc_device_manifest(sess_type),
        }
        if health_extras_handler is not None:
            payload.update(health_extras_handler())
        return JSONResponse(payload)

    async def run_task_route(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)
        task = str(body.get("task", "")).strip()
        critical = bool(body.get("critical", True))
        llm_provider = str(body.get("llm_provider") or "").strip().lower()
        if llm_provider in ("deepseek", "gemini") and task_handler is not None and hasattr(task_handler, "__self__"):
            setattr(task_handler.__self__, "active_llm_provider", llm_provider)
        if not task:
            return JSONResponse({"ok": False, "error": "Missing task"}, status_code=400)
        if task_handler is None:
            return JSONResponse(
                {"ok": False, "error": "PC agent task handler not attached; run local_pc_agent.py."},
                status_code=503,
            )
        try:
            result = await task_handler(task, critical)
            return JSONResponse({"ok": True, "result": result})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    active_chat_tasks: dict[str, asyncio.Task[str]] = {}
    cancelled_chat_ids: set[str] = set()

    async def chat_route(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)
        msg = str(body.get("message") or body.get("text") or "").strip()
        if not msg:
            return JSONResponse({"ok": False, "error": "Missing message"}, status_code=400)
        turn_id = str(body.get("turn_id") or body.get("request_id") or uuid.uuid4()).strip()
        session_id = str(body.get("session_id") or "default").strip() or "default"
        source_agent = str(body.get("source_agent") or "phone_s24").strip() or "phone_s24"
        llm_provider = str(body.get("llm_provider") or "").strip().lower()
        if llm_provider in ("deepseek", "gemini") and chat_handler is not None and hasattr(chat_handler, "__self__"):
            setattr(chat_handler.__self__, "active_llm_provider", llm_provider)
        reasoning_effort = str(body.get("reasoning_effort") or "").strip().lower()
        if chat_handler is not None and hasattr(chat_handler, "__self__"):
            setattr(
                chat_handler.__self__,
                "_next_reasoning_effort",
                reasoning_effort if reasoning_effort in ("low", "medium", "high") else None,
            )

        if source_agent == "phone_s24" and "[CACHED_BRAIN_CONTEXT" not in msg:
            brain_dir = config.base_dir / "brain"
            snap_file = brain_dir / "state_snapshot.json"
            user_file = brain_dir / "user.md"
            ctx_parts: list[str] = []
            if user_file.exists():
                ctx_parts.append("User Profile:\n" + user_file.read_text(encoding="utf-8", errors="ignore")[:800])
            if snap_file.exists():
                ctx_parts.append("State Snapshot (authoritative plans & memories mirror):\n" + snap_file.read_text(encoding="utf-8", errors="ignore")[:4000])
            if ctx_parts:
                msg = (
                    "[PC_CACHED_BRAIN_CONTEXT]\n"
                    "Rule: For agenda/schedule/registration questions, rely ONLY on State Snapshot plans/memories. "
                    "If empty for the requested date, state it is empty—NEVER substitute Downloads or .txt files.\n"
                    + "\n".join(ctx_parts)
                    + "\n\nUser Request:\n"
                    + msg
                )

        handler = chat_handler or (
            (lambda m, _tid, _sid, _src: task_handler(m, True)) if task_handler is not None else None
        )
        if handler is None:
            return JSONResponse(
                {"ok": False, "error": "PC agent chat handler not attached; run local_pc_agent.py."},
                status_code=503,
            )

        cancelled_chat_ids.discard(turn_id)
        task = asyncio.create_task(handler(msg, turn_id, session_id, source_agent))
        active_chat_tasks[turn_id] = task
        try:
            while not task.done():
                if turn_id in cancelled_chat_ids:
                    task.cancel()
                    break
                await asyncio.sleep(0.1)
            reply = await task
            attachments = attachments_handler(turn_id) if attachments_handler else []
            return JSONResponse(
                {"ok": True, "reply": reply, "turn_id": turn_id, "target_agent": "pc_worker", "attachments": attachments}
            )
        except asyncio.CancelledError:
            return JSONResponse(
                {"ok": False, "cancelled": True, "reply": "", "turn_id": turn_id, "target_agent": "pc_worker"}
            )
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        finally:
            active_chat_tasks.pop(turn_id, None)
            cancelled_chat_ids.discard(turn_id)

    async def chat_cancel_route(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        tid = str(body.get("turn_id") or body.get("request_id") or "").strip()
        if tid:
            cancelled_chat_ids.add(tid)
            t = active_chat_tasks.get(tid)
            if t is not None and not t.done():
                t.cancel()
        return JSONResponse({"ok": True, "cancelled": tid})

    async def chat_audio_route(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)
        b64 = str(body.get("audio_b64") or "").strip()
        if not b64:
            return JSONResponse({"ok": False, "error": "Missing audio_b64"}, status_code=400)
        try:
            wav_bytes = base64.b64decode(b64)
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid base64 audio"}, status_code=400)
        turn_id = str(body.get("turn_id") or body.get("request_id") or uuid.uuid4()).strip()
        session_id = str(body.get("session_id") or "default").strip() or "default"
        source_agent = str(body.get("source_agent") or "phone_s24").strip() or "phone_s24"
        llm_provider = str(body.get("llm_provider") or "").strip().lower()
        if llm_provider in ("deepseek", "gemini") and chat_handler is not None and hasattr(chat_handler, "__self__"):
            setattr(chat_handler.__self__, "active_llm_provider", llm_provider)
        reasoning_effort = str(body.get("reasoning_effort") or "").strip().lower()
        if chat_handler is not None and hasattr(chat_handler, "__self__"):
            setattr(
                chat_handler.__self__,
                "_next_reasoning_effort",
                reasoning_effort if reasoning_effort in ("low", "medium", "high") else None,
            )

        if source_agent == "phone_s24" and "[CACHED_BRAIN_CONTEXT" not in msg:
            brain_dir = config.base_dir / "brain"
            snap_file = brain_dir / "state_snapshot.json"
            user_file = brain_dir / "user.md"
            ctx_parts: list[str] = []
            if user_file.exists():
                ctx_parts.append("User Profile:\n" + user_file.read_text(encoding="utf-8", errors="ignore")[:800])
            if snap_file.exists():
                ctx_parts.append("State Snapshot (authoritative plans & memories mirror):\n" + snap_file.read_text(encoding="utf-8", errors="ignore")[:4000])
            if ctx_parts:
                msg = (
                    "[PC_CACHED_BRAIN_CONTEXT]\n"
                    "Rule: For agenda/schedule/registration questions, rely ONLY on State Snapshot plans/memories. "
                    "If empty for the requested date, state it is empty—NEVER substitute Downloads or .txt files.\n"
                    + "\n".join(ctx_parts)
                    + "\n\nUser Request:\n"
                    + msg
                )
        locale = str(body.get("locale") or "ta-IN").strip() or "ta-IN"

        if audio_chat_handler is None:
            return JSONResponse(
                {"ok": False, "error": "PC agent audio chat handler not attached; run local_pc_agent.py."},
                status_code=503,
            )

        cancelled_chat_ids.discard(turn_id)
        task = asyncio.create_task(audio_chat_handler(wav_bytes, turn_id, session_id, source_agent, locale))
        active_chat_tasks[turn_id] = task
        try:
            while not task.done():
                if turn_id in cancelled_chat_ids:
                    task.cancel()
                    break
                await asyncio.sleep(0.1)
            reply = await task
            attachments = attachments_handler(turn_id) if attachments_handler else []
            return JSONResponse(
                {"ok": True, "reply": reply, "turn_id": turn_id, "target_agent": "pc_worker", "attachments": attachments}
            )
        except asyncio.CancelledError:
            return JSONResponse(
                {"ok": False, "cancelled": True, "reply": "", "turn_id": turn_id, "target_agent": "pc_worker"}
            )
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        finally:
            active_chat_tasks.pop(turn_id, None)
            cancelled_chat_ids.discard(turn_id)

    async def live_ws_route(websocket: WebSocket) -> None:
        expected = config.pc_worker_token
        auth_hdr = websocket.headers.get("authorization", "")
        query_tok = websocket.query_params.get("token", "").strip()
        provided = query_tok or (
            auth_hdr[len("Bearer ") :].strip() if auth_hdr.startswith("Bearer ") else ""
        )
        if not expected or not secrets.compare_digest(provided, expected):
            await websocket.close(code=4401)
            return
        if live_ws_handler is None:
            await websocket.accept()
            await websocket.send_text('{"type":"error","error":"Live WebSocket not configured"}')
            await websocket.close(code=1011)
            return
        await live_ws_handler(websocket)

    async def chat_progress_route(request: Request) -> JSONResponse:
        tid = request.query_params.get("turn_id", "").strip()
        active = tid in active_chat_tasks
        info = progress_handler(tid) if (progress_handler and tid) else {}
        return JSONResponse({
            "ok": True,
            "turn_id": tid,
            "active": active,
            "elapsed_sec": info.get("elapsed_sec", 0.0),
            "progress": info.get("progress") or ("Executing task on Windows PC..." if active else ""),
            "steps": info.get("steps") or ([{"title": "Executing task on Windows PC...", "status": "running"}] if active else []),
        })

    async def file_upload_route(request: Request) -> JSONResponse:
        import os
        from pathlib import Path

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)
        filename = Path(str(body.get("filename") or "upload.bin")).name or "upload.bin"
        content_b64 = str(body.get("content_b64") or "").strip()
        action = str(body.get("action") or "save").strip().lower()
        target_dir = str(body.get("target_dir") or "").strip().lower()
        if not content_b64:
            return JSONResponse({"ok": False, "error": "Missing content_b64"}, status_code=400)
        try:
            raw = base64.b64decode(content_b64)
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid base64"}, status_code=400)

        dest_dir = (Path.home() / "Desktop") if target_dir == "desktop" else (config.base_dir.parent / "shared_files")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / filename
        dest.write_bytes(raw)

        shown = False
        if action == "show_on_monitor":
            try:
                os.startfile(str(dest))  # type: ignore[attr-defined]
                shown = True
            except Exception as exc:
                return JSONResponse({"ok": True, "path": str(dest), "bytes": len(raw), "shown": False, "warning": str(exc)})
        return JSONResponse({"ok": True, "path": str(dest), "bytes": len(raw), "shown": shown})

    async def file_download_route(request: Request) -> Response:
        from pathlib import Path

        file_id = str(request.path_params.get("file_id") or "").strip()
        if not file_id or file_lookup_handler is None:
            return JSONResponse({"ok": False, "error": "File not found"}, status_code=404)
        meta = file_lookup_handler(file_id)
        if not meta:
            return JSONResponse({"ok": False, "error": "Unknown file_id"}, status_code=404)
        local_path = Path(str(meta.get("local_path") or ""))
        if not local_path.exists() or not local_path.is_file():
            return JSONResponse({"ok": False, "error": "File missing on disk"}, status_code=404)
        return FileResponse(
            path=str(local_path),
            media_type=str(meta.get("mime_type") or "application/octet-stream"),
            filename=str(meta.get("filename") or local_path.name),
        )

    async def execute_route(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)
        if execute_handler is None:
            return JSONResponse({"ok": False, "error": "execute handler not attached"}, status_code=503)
        try:
            return JSONResponse(await execute_handler(body))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def analyze_route(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)
        if analyze_handler is None:
            return JSONResponse({"ok": False, "error": "analyze handler not attached"}, status_code=503)
        try:
            return JSONResponse(await analyze_handler(body))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def build_route(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)
        if build_handler is None:
            return JSONResponse({"ok": False, "error": "build handler not attached"}, status_code=503)
        try:
            return JSONResponse(await build_handler(body))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def files_scan_route(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        scope = str(body.get("scope", "full")).strip().lower()
        bucket = str(body.get("bucket", "")).strip().lower()
        limit = int(body.get("limit", 15000))
        skip_dirs = {"node_modules", ".git", "venv", ".venv", "__pycache__", "AppData", "$Recycle.Bin", "System Volume Information"}
        text_exts = {".txt", ".md", ".py", ".csv", ".json", ".kt", ".java"}
        home = Path.home()
        bucket_roots = {
            "downloads": [home / "Downloads"],
            "desktop": [home / "Desktop"],
            "documents": [home / "Documents"],
            "projects": [Path(r"F:\BRO")],
        }
        if scope == "bucket" and bucket in bucket_roots:
            scan_targets = [(bucket, p) for p in bucket_roots[bucket]]
        else:
            scan_targets = [
                ("downloads", home / "Downloads"),
                ("desktop", home / "Desktop"),
                ("documents", home / "Documents"),
                ("projects", Path(r"F:\BRO")),
            ]

        def _do_scan():
            items = []
            seen = set()
            for b_name, root in scan_targets:
                if not root.exists():
                    continue
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
                    for fn in filenames:
                        full = Path(dirpath) / fn
                        full_str = str(full)
                        if full_str in seen:
                            continue
                        seen.add(full_str)
                        try:
                            st = full.stat()
                            ext = full.suffix.lower()
                            snippet = ""
                            if ext in text_exts and st.st_size <= 2 * 1024 * 1024:
                                try:
                                    with open(full, "r", encoding="utf-8", errors="ignore") as f:
                                        snippet = f.read(200).replace("\r", " ").replace("\n", " ").strip()
                                except Exception:
                                    snippet = ""
                            items.append({
                                "device": "pc",
                                "bucket": b_name,
                                "full_path": full_str,
                                "filename": fn,
                                "ext": ext,
                                "size_bytes": int(st.st_size),
                                "modified_epoch": int(st.st_mtime),
                                "snippet": snippet,
                            })
                            if len(items) >= limit:
                                return items
                        except Exception:
                            continue
            return items

        import asyncio
        files = await asyncio.to_thread(_do_scan)
        return JSONResponse({"ok": True, "device": "pc", "scope": scope, "bucket": bucket or None, "count": len(files), "files": files})

    def _normalize_win_path(raw: str) -> str:
        import os as _os, re as _re
        s = (raw or "").strip()
        if not s:
            return s
        s = _re.sub(r"(?i)^([A-Za-z]:\\Users)([^\\])", r"\1\\\2", s)
        return _os.path.expandvars(_os.path.expanduser(s))

    async def files_manage_route(request):
        try:
            body = await request.json()
            action = str(body.get("action", "")).strip().lower()
            src_raw = _normalize_win_path(str(body.get("source_path", "")))
            dst_raw = _normalize_win_path(str(body.get("dest_path", "")))
            if not src_raw:
                return JSONResponse({"ok": False, "error": "source_path required"}, status_code=400)
            src = Path(src_raw)
            if not src.exists():
                return JSONResponse({"ok": False, "error": f"Not found: {src_raw}"}, status_code=404)
            import shutil
            from datetime import datetime as _dt, timezone as _tz
            if action == "list_dir":
                if not src.is_dir():
                    return JSONResponse({"ok": False, "error": f"Not a directory: {src_raw}"}, status_code=400)
                items = []
                for p in src.iterdir():
                    try:
                        st = p.stat()
                        items.append({
                            "name": p.name,
                            "is_dir": p.is_dir(),
                            "size_bytes": 0 if p.is_dir() else int(st.st_size),
                            "modified_epoch": float(st.st_mtime),
                            "modified_iso": _dt.fromtimestamp(st.st_mtime, tz=_tz.utc).isoformat(),
                            "full_path": str(p),
                        })
                    except Exception:
                        continue
                items.sort(key=lambda x: x["modified_epoch"], reverse=True)
                for it in items:
                    it.pop("modified_epoch", None)
                return JSONResponse({"ok": True, "path": str(src), "count": len(items[:200]), "entries": items[:200]})
            if action == "read_preview":
                if src.is_dir():
                    entries = sorted([p.name for p in src.iterdir()])[:50]
                    return JSONResponse({"ok": True, "action": action, "is_dir": True, "entries": entries})
                preview = src.read_text(encoding="utf-8", errors="replace")[:2000]
                return JSONResponse({"ok": True, "action": action, "size_bytes": src.stat().st_size, "preview": preview})
            if action in ("move", "rename", "copy"):
                if not dst_raw:
                    return JSONResponse({"ok": False, "error": "dest_path required"}, status_code=400)
                dst = Path(dst_raw)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if action == "copy":
                    if src.is_dir():
                        shutil.copytree(src, dst, dirs_exist_ok=True)
                    else:
                        shutil.copy2(src, dst)
                else:
                    shutil.move(str(src), str(dst))
                return JSONResponse({"ok": True, "action": action, "source_path": str(src), "dest_path": str(dst)})
            return JSONResponse({"ok": False, "error": f"Unsupported action: {action}"}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def files_read_document_route(request):
        try:
            body = await request.json()
            fpath = _normalize_win_path(str(body.get("path") or body.get("source_path") or ""))
            if not fpath:
                return JSONResponse({"ok": False, "error": "path required"}, status_code=400)
            force_vision = bool(body.get("force_vision", False))
            max_image_pages = int(body.get("max_image_pages", 6))
            from document_reader import extract_file_for_llm
            data = await asyncio.to_thread(extract_file_for_llm, fpath, max_image_pages, force_vision)
            return JSONResponse({"ok": True, **data})
        except FileNotFoundError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def files_edit_route(request):
        """Guarded PC code/file edit: backs up .bak, edits, runs py_compile for .py, rolls back on failure."""
        import shutil, subprocess, sys
        try:
            body = await request.json()
            fpath = _normalize_win_path(str(body.get("path") or body.get("file_path") or ""))
            if not fpath:
                return JSONResponse({"ok": False, "error": "path required"}, status_code=400)
            p = Path(fpath).resolve()
            allowed_roots = [Path(r"F:\BRO\jarvis-pc").resolve(), Path(r"F:\BRO\BRO_Workspace").resolve()]
            if not any(root == p or root in p.parents for root in allowed_roots):
                return JSONResponse({"ok": False, "error": f"Path outside allowed roots: {p}"}, status_code=403)
            if not p.exists() or not p.is_file():
                return JSONResponse({"ok": False, "error": f"File not found: {p}"}, status_code=404)

            old_text = p.read_text(encoding="utf-8")
            new_content = body.get("new_content")
            if new_content is not None:
                updated = str(new_content)
            else:
                target = body.get("target")
                replacement = body.get("replacement")
                if not target or replacement is None:
                    return JSONResponse({"ok": False, "error": "Provide target+replacement or new_content"}, status_code=400)
                if str(target) not in old_text:
                    return JSONResponse({"ok": False, "error": "Target text not found in file"}, status_code=400)
                updated = old_text.replace(str(target), str(replacement), 1)

            bak = Path(str(p) + ".bak")
            shutil.copy2(p, bak)
            p.write_text(updated, encoding="utf-8")

            if p.suffix.lower() == ".py":
                proc = subprocess.run([sys.executable, "-m", "py_compile", str(p)], capture_output=True, text=True, timeout=15)
                if proc.returncode != 0:
                    shutil.copy2(bak, p)
                    return JSONResponse({
                        "ok": False,
                        "rolled_back": True,
                        "error": f"py_compile failed (rolled back): {(proc.stderr or proc.stdout).strip()[:400]}",
                    }, status_code=400)
            return JSONResponse({"ok": True, "path": str(p), "backup_path": str(bak), "compiled": p.suffix.lower() == ".py"})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def brain_snapshot_route(request):
        import json as _json
        snap_file = config.base_dir / "brain" / "state_snapshot.json"
        if not snap_file.exists():
            return JSONResponse({"ok": True, "status": "empty", "plans": [], "memories": [], "file_index_summary": {}, "synced_at_ist": ""})
        try:
            data = _json.loads(snap_file.read_text(encoding="utf-8", errors="ignore"))
            return JSONResponse({"ok": True, **data})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def brain_sync_route(request):
        import json as _json
        import httpx as _httpx
        brain_dir = config.base_dir / "brain"
        brain_dir.mkdir(parents=True, exist_ok=True)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if body and isinstance(body, dict) and ("state_snapshot" in body or "plans" in body or "memories" in body):
            snap = body.get("state_snapshot") if "state_snapshot" in body else body
            (brain_dir / "state_snapshot.json").write_text(_json.dumps(snap, indent=2, ensure_ascii=False), encoding="utf-8")
            return JSONResponse({"ok": True, "source": "push", "synced_at_ist": snap.get("synced_at_ist") or snap.get("generated_at_ist", "")})
        pi_url = os.getenv("PI_URL", "http://100.79.87.60:8765").rstrip("/")
        tok = config.pc_worker_token
        try:
            async with _httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(f"{pi_url}/brain/sync-bundle", headers={"Authorization": f"Bearer {tok}"})
            if r.status_code == 200:
                data = r.json()
                snap = data.get("state_snapshot") or {}
                (brain_dir / "state_snapshot.json").write_text(_json.dumps(snap, indent=2, ensure_ascii=False), encoding="utf-8")
                return JSONResponse({"ok": True, "source": "tonypi", "synced_at_ist": snap.get("synced_at_ist") or snap.get("generated_at_ist", "")})
            return JSONResponse({"ok": False, "error": f"tonypi HTTP {r.status_code}"}, status_code=502)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    async def brain_agenda_route(request):
        import json as _json
        from datetime import datetime as _dt, timedelta as _td
        from zoneinfo import ZoneInfo as _ZI
        ist = _ZI("Asia/Kolkata")
        now_ist = _dt.now(ist)
        d_raw = str(request.query_params.get("date_ist") or "today").strip().lower()
        if d_raw in ("today", ""):
            td = now_ist.date()
        elif d_raw == "tomorrow":
            td = (now_ist + _td(days=1)).date()
        else:
            try:
                td = _dt.strptime(d_raw[:10], "%Y-%m-%d").date()
            except Exception:
                td = now_ist.date()
        target_str = td.strftime("%Y-%m-%d")
        snap_file = config.base_dir / "brain" / "state_snapshot.json"
        if not snap_file.exists():
            return JSONResponse({"ok": True, "status": "empty", "date_ist": target_str, "source_table": "pc_snapshot", "plans": []})
        try:
            snap = _json.loads(snap_file.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            snap = {}
        candidates = []
        for src in [snap.get("plans") or [], (snap.get("agenda_today") or {}).get("plans") or [], (snap.get("agenda_tomorrow") or {}).get("plans") or []]:
            for item in src:
                if isinstance(item, dict):
                    candidates.append(item)
        seen_ids = set()
        matched = []
        for item in candidates:
            pid = item.get("plan_id") or str(item)
            if pid in seen_ids:
                continue
            ev_ist = str(item.get("event_time_ist") or "")
            if ev_ist.startswith(target_str):
                seen_ids.add(pid)
                matched.append(item)
        return JSONResponse({
            "ok": True,
            "status": "empty" if not matched else "ok",
            "date_ist": target_str,
            "is_past_date": td < now_ist.date(),
            "source_table": "pc_snapshot",
            "canonical_path": str(snap_file),
            "synced_at_ist": snap.get("synced_at_ist") or snap.get("generated_at_ist", ""),
            "count": len(matched),
            "plans": matched,
        })

    _pc_ui_proc_holder: dict[str, Any] = {"proc": None}

    async def ui_open_route(request: Request) -> JSONResponse:
        import subprocess, sys
        try:
            body = await request.json()
        except Exception:
            body = {}
        sid = str(body.get("session_id") or "").strip()
        if sid:
            sf = config.base_dir / "data" / "pc_ui_session.txt"
            sf.parent.mkdir(parents=True, exist_ok=True)
            sf.write_text(sid, encoding="utf-8")
        cur = _pc_ui_proc_holder.get("proc")
        if cur is not None and cur.poll() is None:
            return JSONResponse({"ok": True, "already_open": True, "pid": cur.pid})
        ui_script = config.base_dir / "pc_ui.py"
        if not ui_script.exists():
            return JSONResponse({"ok": False, "error": f"Missing {ui_script}"}, status_code=404)
        proc = subprocess.Popen(
            [sys.executable, str(ui_script)],
            cwd=str(config.base_dir),
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        _pc_ui_proc_holder["proc"] = proc
        return JSONResponse({"ok": True, "opened": True, "pid": proc.pid})

    async def ui_close_route(request: Request) -> JSONResponse:
        cur = _pc_ui_proc_holder.get("proc")
        if cur is not None and cur.poll() is None:
            cur.terminate()
            _pc_ui_proc_holder["proc"] = None
            return JSONResponse({"ok": True, "closed": True})
        return JSONResponse({"ok": True, "closed": False})

    async def agy_projects_route(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "projects": agy_sup.list_projects()})

    async def agy_start_route(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)
        repo_path = str(body.get("repo_path") or "").strip()
        prompt = str(body.get("prompt") or "").strip()
        conversation_id = str(body.get("conversation_id") or "").strip() or None
        mode = str(body.get("mode") or "accept-edits").strip()
        if not repo_path or not prompt:
            return JSONResponse({"ok": False, "error": "'repo_path' and 'prompt' are required."}, status_code=400)
        try:
            res = agy_sup.start_async_job(repo_path, prompt, conversation_id=conversation_id, mode=mode)
            return JSONResponse(res, status_code=200 if res.get("ok") else 400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)

    async def agy_status_route(request: Request) -> JSONResponse:
        job_id = str(request.path_params.get("job_id") or "").strip()
        res = agy_sup.get_job_status(job_id)
        return JSONResponse(res, status_code=200 if res.get("ok") else 404)

    async def agy_stop_route(request: Request) -> JSONResponse:
        job_id = str(request.path_params.get("job_id") or "").strip()
        res = agy_sup.stop_job(job_id)
        return JSONResponse(res, status_code=200 if res.get("ok") else 404)

    mcp_http_app = mcp.streamable_http_app()
    app = Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/run-task", run_task_route, methods=["POST"]),
            Route("/execute", execute_route, methods=["POST"]),
            Route("/analyze", analyze_route, methods=["POST"]),
            Route("/build", build_route, methods=["POST"]),
            Route("/chat", chat_route, methods=["POST"]),
            Route("/chat/audio", chat_audio_route, methods=["POST"]),
            Route("/chat/cancel", chat_cancel_route, methods=["POST"]),
            Route("/chat/progress", chat_progress_route, methods=["GET"]),
            Route("/agy/projects", agy_projects_route, methods=["GET"]),
            Route("/agy/start", agy_start_route, methods=["POST"]),
            Route("/agy/status/{job_id}", agy_status_route, methods=["GET"]),
            Route("/agy/stop/{job_id}", agy_stop_route, methods=["POST"]),
            Route("/files/upload", file_upload_route, methods=["POST"]),
            Route("/files/download/{file_id}", file_download_route, methods=["GET"]),
            Route("/files/scan", files_scan_route, methods=["POST"]),
            Route("/files/manage", files_manage_route, methods=["POST"]),
            Route("/files/read_document", files_read_document_route, methods=["POST"]),
            Route("/files/edit", files_edit_route, methods=["POST"]),
            Route("/brain/snapshot", brain_snapshot_route, methods=["GET"]),
            Route("/brain/sync", brain_sync_route, methods=["POST"]),
            Route("/brain/agenda", brain_agenda_route, methods=["GET"]),
            Route("/ui/open", ui_open_route, methods=["POST"]),
            Route("/ui/close", ui_close_route, methods=["POST"]),
            WebSocketRoute("/live/ws", live_ws_route),
            Mount("/", app=mcp_http_app),
        ],
        lifespan=getattr(mcp_http_app.router, "lifespan_context", None),
    )
    app.add_middleware(BearerAuthMiddleware, expected_token=config.pc_worker_token)
    return mcp, app


def run_server() -> None:
    """Start the FastMCP Streamable HTTP server via uvicorn."""
    import uvicorn

    cfg = get_config()
    _, app = build_mcp_server(cfg)
    uvicorn.run(app, host=cfg.mcp_host, port=cfg.mcp_port)


if __name__ == "__main__":
    run_server()
