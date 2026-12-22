"""Standalone Bro Pi Primary Agent (FastAPI HTTP API + google-genai + Scheduler)."""

from __future__ import annotations

import asyncio
import os
import socket as _socket_mod
_orig_getaddrinfo = _socket_mod.getaddrinfo
def _ipv4_preferred_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    res = _orig_getaddrinfo(host, port, family, type, proto, flags)
    if family == 0:
        v4 = [r for r in res if r[0] == _socket_mod.AF_INET]
        if v4:
            return v4
    return res
_socket_mod.getaddrinfo = _ipv4_preferred_getaddrinfo
import base64
import json
import logging
import re
import secrets
import socket
import uuid
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from google import genai
from google.genai import types
from pydantic import BaseModel

from brain_store import BrainStore
from bro_state import BroStateDB, MemoryManager
from config import PiConfig, get_config
from pc_bridge import PCBridge
from pc_lifecycle import PCLifecycleManager, grounded_web_search, save_to_dropzone
from phone_adb import PhoneADBTools
from orchestrator_v2 import DeviceRegistry, PlanFirstOrchestrator
from pi_files import PiFileTools
from pi_memory_hub import PiMemoryHub
from pi_scheduler import PiScheduler
from pi_state import PiStateDB
from ws_hub import ConnectionManager

logger = logging.getLogger(__name__)


class ChatRequest(BaseModel):
    llm_provider: str = ""
    message: str = ""
    text: str = ""
    turn_id: str | None = None
    request_id: str | None = None
    session_id: str = "default"
    source_agent: str = "phone_s24"
    attachment_ids: list[str] = []


class AudioChatRequest(BaseModel):
    audio_b64: str
    turn_id: str | None = None
    request_id: str | None = None
    session_id: str = "default"
    source_agent: str = "phone_s24"
    locale: str = "ta-IN"


class CancelRequest(BaseModel):
    turn_id: str | None = None
    request_id: str | None = None
    session_id: str = "default"
    scope: str = ""


class SyncTurnsRequest(BaseModel):
    turns: list[dict[str, Any]] = []


class SyncStateRequest(BaseModel):
    memories: list[dict[str, str]] = []
    usage: list[dict[str, Any]] = []


class MemoryTurnRequest(BaseModel):
    device: str = "phone"
    user_text: str = ""
    assistant_text: str = ""
    metadata: dict[str, Any] = {}


class SkillSaveRequest(BaseModel):
    name: str
    description: str = ""
    command: str
    device: str = "pi"
    triggers: list[str] = []


class FileUploadRequest(BaseModel):
    filename: str
    content_b64: str
    action: str = "save"  # "save" or "show_on_monitor"
    mime_type: str = "application/octet-stream"
    source_device: str = "phone"


class BrainUpdateRequest(BaseModel):
    path: str
    content: str


class LogPostRequest(BaseModel):
    device: str = "phone"
    session_id: str = ""
    job_id: str = ""
    level: str = "INFO"
    component: str = "agent"
    message: str
    details: dict[str, Any] = {}


class PCJobRequest(BaseModel):
    command: str
    session_id: str = "default"


class PlanCreateRequest(BaseModel):
    title: str
    event_time: str
    source: str = "notification"
    details: dict[str, Any] = {}


class PlanNotificationRequest(BaseModel):
    title: str
    text: str = ""
    package_name: str = ""
    posted_at_ms: int = 0


def send_wol_magic_packet(mac_address: str) -> dict[str, Any]:
    """Send a Wake-on-LAN UDP magic packet to the configured PC MAC address."""
    cleaned = mac_address.replace(":", "").replace("-", "").strip()
    if len(cleaned) != 12:
        return {"ok": False, "error": f"Invalid or missing PC_MAC_ADDRESS: {mac_address!r}"}
    try:
        mac_bytes = bytes.fromhex(cleaned)
    except ValueError as exc:
        return {"ok": False, "error": f"Invalid MAC hex: {exc}"}
    packet = b"\xff" * 6 + mac_bytes * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, ("255.255.255.255", 9))
    return {"ok": True, "mac": mac_address, "dispatched": True}


class BroPiAgent:
    """Core Pi Primary Agent orchestrator."""

    def __init__(self, config: PiConfig | None = None) -> None:
        self.config = config or get_config()
        self.state = PiStateDB(self.config.db_path)
        self.brain = BrainStore(self.config.brain_dir)
        self.bro_db = BroStateDB(self.config.bro_state_db_path)
        self.memory_manager = MemoryManager(self.bro_db, self.brain)
        self.ws_hub = ConnectionManager()
        self.pc_lifecycle = PCLifecycleManager(self.config, self.bro_db, self.ws_hub, send_wol_magic_packet)
        self.memory_hub = PiMemoryHub(
            self.config.ssd_memory_dir,
            fallback_dir=self.config.base_dir / "bro-memory",
        )
        self.files = PiFileTools(self.config)
        self.phone_adb = PhoneADBTools()
        self.device_registry = DeviceRegistry(self.ws_hub, self.pc_lifecycle)
        self.orchestrator_v2 = PlanFirstOrchestrator(self, self.device_registry)
        self.bridge = PCBridge(self.config, self.state)
        self.scheduler = PiScheduler(
            self.config,
            self.state,
            on_goal=self._handle_proactive_goal,
            on_plan_check=self._check_due_plans,
            on_retry_check=self._process_due_retry_jobs,
            on_watch_check=self._process_due_watch_jobs,
            on_nightly_index=self._run_nightly_file_index,
            on_morning_briefing=self._run_morning_briefing,
            on_whatsapp_digest=self._run_whatsapp_digest,
            on_weekly_review=self._run_weekly_review,
            on_evening_wrap=self._run_evening_wrap,
        )
        self.client = genai.Client(api_key=self.config.gemini_api_key, http_options=types.HttpOptions(timeout=12000)) if self.config.gemini_api_key else None
        self._progress: dict[str, str] = {}
        self._progress_data: dict[str, dict[str, Any]] = {}
        self._active_turn_id: str | None = None
        self._turn_citations: dict[str, list[dict[str, Any]]] = {}
        self._turn_images: dict[str, list[dict[str, Any]]] = {}
        self._turn_attachments: dict[str, list[dict[str, Any]]] = {}
        self._turn_tool_counts: dict[str, dict[str, int]] = {}
        self._turn_tool_fail_counts: dict[str, dict[str, int]] = {}
        self._pending_network_info: dict[str, asyncio.Future[Any]] = {}
        self._pending_file_scans: dict[str, asyncio.Future[Any]] = {}
        self._active_session_id: str = "default"
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._refresh_capabilities_memory()

    def _refresh_capabilities_memory(self) -> None:
        """Auto-refresh installed scripts, timers, DB tables, and recent commits on startup."""
        import sqlite3
        import subprocess
        try:
            base = self.config.base_dir
            scripts_dir = base / "scripts"
            scripts = sorted(p.name for p in scripts_dir.iterdir() if p.is_file() and p.suffix in (".py", ".sh")) if scripts_dir.exists() else []
            timers: list[str] = []
            try:
                t_out = subprocess.check_output(
                    ["systemctl", "--user", "list-timers", "--all", "--no-pager"],
                    text=True,
                    timeout=2,
                    stderr=subprocess.DEVNULL,
                )
                for ln in t_out.splitlines():
                    if "bro-" in ln:
                        toks = ln.split()
                        unit = next((t for t in toks if t.startswith("bro-") and t.endswith(".timer")), "")
                        if unit:
                            timers.append(unit)
            except Exception:
                pass
            commits: list[str] = []
            try:
                g_out = subprocess.check_output(
                    ["git", "-C", str(base), "log", "-n", "5", "--oneline"],
                    text=True,
                    timeout=2,
                    stderr=subprocess.DEVNULL,
                )
                commits = [ln.strip() for ln in g_out.splitlines() if ln.strip()]
            except Exception:
                pass
            tables: list[str] = []
            try:
                with sqlite3.connect(self.config.bro_state_db_path) as conn:
                    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'memories_fts%'")]
            except Exception:
                pass
            summary = (
                f"Scripts: {', '.join(scripts) or 'none'} | "
                f"Active Timers: {', '.join(sorted(set(timers))) or 'none'} | "
                f"DB Tables: {', '.join(tables)} | "
                f"Recent Commits: {'; '.join(commits) or 'none'}"
            )
            self.bro_db.upsert_memory(
                key="bro_capabilities",
                value=summary,
                category="system",
                source_agent="pi",
            )
        except Exception as exc:
            logger.debug("Failed to refresh bro_capabilities: %s", exc)

    @staticmethod
    def _crawl_pi_files(bucket: str | None = None) -> list[dict[str, Any]]:
        from pathlib import Path as _P
        import os as _os

        roots = {
            "downloads": [_P.home() / "Downloads"],
            "documents": [_P.home() / "Documents"],
            "projects": [_P.home() / "bro-pi", _P.home() / "shared"],
        }
        skip = {".git", "node_modules", ".venv", "venv", "__pycache__", ".cache"}
        text_exts = {"txt", "md", "py", "csv", "json", "log", "yaml", "yml"}
        selected = {bucket: roots[bucket]} if (bucket and bucket in roots) else roots
        out: list[dict[str, Any]] = []
        for bkt, paths in selected.items():
            for base in paths:
                if not base.exists():
                    continue
                for root_dir, dirs, files in _os.walk(base):
                    dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
                    for fn in files:
                        p = _P(root_dir) / fn
                        try:
                            st = p.stat()
                        except Exception:
                            continue
                        ext = p.suffix.lstrip(".").lower()
                        snip = ""
                        if ext in text_exts and st.st_size <= 2 * 1024 * 1024:
                            try:
                                snip = p.read_text(encoding="utf-8", errors="ignore")[:200]
                            except Exception:
                                snip = ""
                        out.append({
                            "bucket": bkt,
                            "full_path": str(p),
                            "filename": fn,
                            "ext": ext,
                            "size_bytes": int(st.st_size),
                            "modified_epoch": float(st.st_mtime),
                            "snippet": snip,
                        })
                        if len(out) >= 1500:
                            return out
        return out

    async def _scan_device_files(self, device: str, scope: str = "full", bucket: str | None = None) -> dict[str, Any]:
        import httpx

        dev = device.strip().lower()
        if dev == "pi":
            entries = await asyncio.to_thread(self._crawl_pi_files, bucket if scope == "bucket" else None)
            return self.bro_db.upsert_file_index("pi", entries, prune_bucket=bucket if scope == "bucket" else None, full_prune=(scope == "full"))
        if dev == "pc":
            pc_url = (self.bridge.resolve_pc_url() or self.config.pc_agent_url or "").rstrip("/")
            if not pc_url or not self.config.pc_agent_token:
                return {"ok": False, "error": "PC not configured"}
            try:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    r = await client.post(
                        f"{pc_url}/files/scan",
                        headers={"Authorization": f"Bearer {self.config.pc_agent_token}"},
                        json={"scope": scope, "bucket": bucket or ""},
                    )
                if r.status_code == 200:
                    data = r.json()
                    entries = data.get("files") or []
                    return self.bro_db.upsert_file_index("pc", entries, prune_bucket=bucket if scope == "bucket" else None, full_prune=(scope == "full"))
                return {"ok": False, "error": f"PC scan HTTP {r.status_code}"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        if dev == "phone":
            loop = self._main_loop or asyncio.get_running_loop()
            req_id = f"fscan-{uuid.uuid4().hex[:8]}"
            fut: asyncio.Future[Any] = loop.create_future()
            self._pending_file_scans[req_id] = fut
            try:
                sent = await self.ws_hub.send_to("phone", {"type": "scan_files", "request_id": req_id, "scope": scope, "bucket": bucket or ""})
                if not sent:
                    return {"ok": False, "error": "Phone offline"}
                entries = await asyncio.wait_for(fut, timeout=20.0)
                return self.bro_db.upsert_file_index("phone", entries, prune_bucket=bucket if scope == "bucket" else None, full_prune=(scope == "full"))
            except asyncio.TimeoutError:
                return {"ok": False, "error": "phone_ws_timeout"}
            except Exception as exc:
                return {"ok": False, "error": str(exc) or type(exc).__name__}
            finally:
                self._pending_file_scans.pop(req_id, None)
        return {"ok": False, "error": f"Unknown device: {device}"}

    async def _run_nightly_file_index(self) -> None:
        self._main_loop = asyncio.get_running_loop()
        res_pi = await self._scan_device_files("pi", scope="full")
        res_pc = await self._scan_device_files("pc", scope="full")
        res_ph = await self._scan_device_files("phone", scope="full")
        self.bro_db.add_log("pi", "INFO", "file_index", f"Nightly index: pi={res_pi.get('upserted', 0)} pc={res_pc.get('upserted', 0)} phone={res_ph.get('upserted', 0)}")

    async def _run_morning_briefing(self) -> None:
        import importlib.util as _ilu
        from pathlib import Path as _P

        script = _P(__file__).resolve().parent / "scripts" / "morning_briefing.py"
        spec = _ilu.spec_from_file_location("morning_briefing", script)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        res = await asyncio.to_thread(mod.build_briefing, self.bro_db.db_path)
        text = str(res.get("text") or "").strip()
        if not text:
            return
        await self.ws_hub.send_to(
            "phone",
            {
                "type": "watch_job_alert",
                "job_id": "morning_briefing",
                "session_id": "default",
                "title": "Morning Briefing",
                "message": text,
                "speak": True,
            },
        )
        self.bro_db.add_log("pi", "INFO", "morning_briefing", "Morning briefing pushed to phone", session_id="default")

    async def _run_whatsapp_digest(self) -> None:
        import importlib.util as _ilu
        from pathlib import Path as _P

        script = _P(__file__).resolve().parent / "scripts" / "whatsapp_digest.py"
        spec = _ilu.spec_from_file_location("whatsapp_digest", script)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        res = await asyncio.to_thread(mod.build_digest, self.bro_db.db_path)
        text = str(res.get("text") or "").strip()
        if not text:
            return
        await self.ws_hub.send_to(
            "phone",
            {
                "type": "watch_job_alert",
                "job_id": "whatsapp_digest",
                "session_id": "default",
                "title": "WhatsApp Digest",
                "message": text,
                "speak": True,
            },
        )
        self.bro_db.add_log("pi", "INFO", "whatsapp_digest", "WhatsApp digest pushed to phone", session_id="default")

    async def _run_evening_wrap(self) -> None:
        import importlib.util as _ilu
        from pathlib import Path as _P

        script = _P(__file__).resolve().parent / "scripts" / "pa_playbook.py"
        spec = _ilu.spec_from_file_location("pa_playbook", script)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        res = await asyncio.to_thread(mod.build_evening_wrap, self.bro_db.db_path)
        text = str(res.get("text") or "").strip()
        if not text:
            return
        await self.ws_hub.send_to(
            "phone",
            {
                "type": "watch_job_alert",
                "job_id": "evening_wrap",
                "session_id": "default",
                "title": "Evening Wrap",
                "message": text,
                "speak": True,
            },
        )
        self.bro_db.add_log("pi", "INFO", "evening_wrap", "Evening wrap pushed to phone", session_id="default")

    async def _run_weekly_review(self) -> None:
        import importlib.util as _ilu
        from pathlib import Path as _P

        script = _P(__file__).resolve().parent / "scripts" / "weekly_review.py"
        spec = _ilu.spec_from_file_location("weekly_review", script)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        res = await asyncio.to_thread(mod.build_review, self.bro_db.db_path)
        text = str(res.get("text") or "").strip()
        if not text:
            return
        await self.ws_hub.send_to(
            "phone",
            {
                "type": "watch_job_alert",
                "job_id": "weekly_review",
                "session_id": "default",
                "title": "Weekly Self-Review",
                "message": text,
                "speak": True,
            },
        )
        self.bro_db.add_log("pi", "INFO", "weekly_review", "Weekly self-review pushed to phone", session_id="default")

    async def _broadcast_sync_bundle_updated(self) -> None:
        frame = {"type": "sync_bundle_updated", "version": self.brain.get_manifest().get("version", "")}
        await self.ws_hub.send_to("phone", frame)
        await self.ws_hub.send_to("pc", frame)

    async def _check_due_plans(self) -> None:
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).isoformat()
        due = self.bro_db.pop_due_plans(now_iso)
        for p in due:
            await self.ws_hub.send_to(
                "phone",
                {
                    "type": "plan_reminder",
                    "plan": p,
                    "timestamp": now_iso,
                },
            )
        due_rems = self.bro_db.pop_due_reminders(now_iso)
        for r in due_rems:
            try:
                det = json.loads(r.get("details_json") or "{}")
            except Exception:
                det = {}
            await self.ws_hub.send_to(
                "phone",
                {
                    "type": "reminder_alert",
                    "reminder_id": r["plan_id"],
                    "title": r["title"],
                    "trigger_epoch_ms": det.get("trigger_epoch_ms", 0),
                    "session_id": det.get("session_id", "default"),
                    "timestamp": now_iso,
                },
            )
        # PA playbook lifecycle nudges (T-24h / T-2h / T-1h / T+0 / T+1h) via pa_nudges gate
        try:
            import importlib.util as _ilu
            from pathlib import Path as _P

            _script = _P(__file__).resolve().parent / "scripts" / "pa_playbook.py"
            _spec = _ilu.spec_from_file_location("pa_playbook", _script)
            _mod = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            nudges = await asyncio.to_thread(_mod.tick, self.bro_db.db_path)
            for n in nudges or []:
                await self.ws_hub.send_to(
                    "phone",
                    {
                        "type": "watch_job_alert",
                        "job_id": f"pa_{n.get('stage', 'nudge')}",
                        "session_id": "default",
                        "title": n.get("title") or "PA Nudge",
                        "message": n.get("message") or "",
                        "speak": True,
                        "plan_id": n.get("plan_id"),
                        "priority": n.get("priority"),
                        "timestamp": now_iso,
                    },
                )
        except Exception as exc:
            self.bro_db.add_log("pi", "WARN", "pa_playbook", f"tick failed: {exc}", session_id="default")

    def _schedule_pc_retry(self, command: str, reason: str, delay_sec: int = 60) -> dict[str, Any]:
        jid = self._active_turn_id or f"retry-{uuid.uuid4().hex[:8]}"
        job = self.bro_db.schedule_retry_job(
            job_id=jid,
            session_id="default",
            target_device="pc",
            command=command,
            delay_sec=delay_sec,
            max_retries=3,
            error=reason[:300],
        )
        self.bro_db.add_log(
            device="pi",
            level="WARN",
            component="pc_retry",
            message=f"Scheduled retry ({job.get('status')}, attempt {job.get('retry_count')}/3): {reason[:160]}",
            job_id=jid,
        )
        if self._loop is not None and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self.ws_hub.emit_step(
                    "phone",
                    "default",
                    jid,
                    "retry_scheduled" if job.get("status") == "retry_scheduled" else "error",
                    "PC busy/locked — retry scheduled (+60s)" if job.get("status") == "retry_scheduled" else "PC retry limit reached",
                    reason[:180],
                ),
                self._loop,
            )
        return job

    async def _process_due_retry_jobs(self) -> None:
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).isoformat()
        due = self.bro_db.pop_due_retry_jobs(now_iso)
        for job in due:
            jid = job["job_id"]
            sid = job.get("session_id") or "default"
            cmd = job["command"]
            retry_n = int(job.get("retry_count") or 1)
            await self.ws_hub.emit_step("phone", sid, jid, "running", f"Retrying PC job (attempt {retry_n}/3)", cmd[:120])
            self.bro_db.add_log(device="pi", level="INFO", component="pc_retry", message=f"Executing due retry {jid} (attempt {retry_n}/3)", session_id=sid, job_id=jid)
            try:
                res = await self.chat(cmd, session_id=sid, turn_id=jid)
                if res.get("ok") and not self._turn_had_retry_block(jid):
                    self.bro_db.update_job(jid, "completed", result=res)
                    await self.ws_hub.emit_step("phone", sid, jid, "completed", "PC retry completed", str(res.get("reply", ""))[:160])
                    await self.ws_hub.send_to("phone", {"type": "chat_result", "turn_id": jid, "session_id": sid, **res})
                else:
                    err = str(res.get("error") or "PC still busy/unreachable")
                    next_job = self.bro_db.schedule_retry_job(jid, sid, "pc", cmd, delay_sec=60, max_retries=3, error=err)
                    if next_job.get("status") == "failed":
                        self.bro_db.add_log(device="pi", level="ERROR", component="pc_retry", message=f"Job {jid} failed after 3 retries: {err}", session_id=sid, job_id=jid)
                        await self.ws_hub.emit_step("phone", sid, jid, "error", "PC retry failed after 3 attempts", err[:160])
                    else:
                        await self.ws_hub.emit_step("phone", sid, jid, "retry_scheduled", f"Rescheduled retry ({next_job.get('retry_count')}/3)", err[:160])
            except Exception as exc:
                self.bro_db.add_log(device="pi", level="ERROR", component="pc_retry", message=f"Retry {jid} exception: {exc}", session_id=sid, job_id=jid)
                self.bro_db.update_job(jid, "failed", error=str(exc))
                await self.ws_hub.emit_step("phone", sid, jid, "error", "PC retry error", str(exc)[:160])

    @staticmethod
    def _probe_host_reachable(target_host: str) -> bool:
        import socket
        import subprocess

        host_raw = (target_host or "").strip()
        if not host_raw:
            return False
        if ":" in host_raw:
            host, _, port_s = host_raw.partition(":")
            try:
                with socket.create_connection((host.strip(), int(port_s.strip())), timeout=2.0):
                    return True
            except Exception:
                return False
        try:
            r = subprocess.run(["ping", "-c", "1", "-W", "1", host_raw], capture_output=True, timeout=3)
            if r.returncode == 0:
                return True
        except Exception:
            pass
        for port in (80, 443, 554, 22):
            try:
                with socket.create_connection((host_raw, port), timeout=1.5):
                    return True
            except Exception:
                continue
        return False

    async def _process_due_watch_jobs(self) -> None:
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).isoformat()
        due = self.bro_db.pop_due_watch_jobs(now_iso)
        for job in due:
            jid = job["job_id"]
            sid = job.get("session_id") or "default"
            try:
                meta = json.loads(job.get("result_json") or "{}")
            except Exception:
                meta = {}
            w = meta.get("watch") if isinstance(meta.get("watch"), dict) else {}
            attempts = int(w.get("attempts", 0)) + 1
            max_attempts = int(w.get("max_attempts", 12))
            expect_state = str(w.get("expect_state") or "timer").lower()
            target_host = str(w.get("target_host") or "").strip()
            poll_interval = int(w.get("poll_interval_seconds", 15))
            followup = str(w.get("followup_instruction") or job.get("command") or "").strip()

            if expect_state == "online" and target_host:
                condition_met = await asyncio.to_thread(self._probe_host_reachable, target_host)
            elif expect_state == "offline" and target_host:
                condition_met = not (await asyncio.to_thread(self._probe_host_reachable, target_host))
            else:
                condition_met = True

            if condition_met:
                await self.ws_hub.emit_step("phone", sid, jid, "running", f"Watch triggered ({expect_state})", followup[:140])
                self.bro_db.add_log("pi", "INFO", "watch_job", f"Watch job {jid} triggered ({expect_state} on {target_host or 'timer'})", session_id=sid, job_id=jid)
                desc_txt = str(w.get("description") or followup or jid)
                await self.ws_hub.send_to("phone", {"type": "watch_job_alert", "job_id": jid, "session_id": sid, "title": "Watch Job Triggered", "message": desc_txt, "speak": True})
                try:
                    res = await self.chat(followup, session_id=sid, turn_id=jid, is_watch_followup=True)
                    self.bro_db.update_job(jid, "completed", result=res)
                    reply_txt = str(res.get("reply", "")).strip()
                    await self.ws_hub.emit_step("phone", sid, jid, "completed", "Watch job completed", reply_txt[:160])
                    await self.ws_hub.send_to("phone", {"type": "chat_result", "turn_id": jid, "session_id": sid, **res})
                except Exception as exc:
                    self.bro_db.update_job(jid, "failed", error=str(exc))
                    self.bro_db.add_log("pi", "ERROR", "watch_job", f"Watch job {jid} execution error: {exc}", session_id=sid, job_id=jid)
                    await self.ws_hub.emit_step("phone", sid, jid, "error", "Watch job failed", str(exc)[:160])
            elif attempts >= max_attempts:
                err_msg = f"Watch condition '{expect_state}' on '{target_host}' not met after {attempts} attempts."
                self.bro_db.update_job(jid, "failed", error=err_msg)
                self.bro_db.add_log("pi", "ERROR", "watch_job", err_msg, session_id=sid, job_id=jid)
                await self.ws_hub.emit_step("phone", sid, jid, "error", "Watch job expired", err_msg[:160])
                await self.ws_hub.send_to("phone", {"type": "chat_result", "turn_id": jid, "session_id": sid, "ok": False, "reply": err_msg, "error": err_msg})
            else:
                detail = f"Waiting for {target_host or 'condition'} -> {expect_state} (poll {attempts}/{max_attempts})"
                self.bro_db.reschedule_watch_job(jid, attempts, poll_interval, detail)
                await self.ws_hub.emit_step("phone", sid, jid, "watch_scheduled", f"Watch poll {attempts}/{max_attempts}", detail)

    def _turn_had_retry_block(self, job_id: str) -> bool:
        j = self.bro_db.get_job(job_id)
        return bool(j and j.get("status") == "retry_scheduled")

    def _record_progress(self, turn_id: str | None, title: str, step_status: str = "running") -> None:
        if not turn_id:
            return
        import time as _t

        self._progress[turn_id] = title
        entry = self._progress_data.setdefault(
            turn_id,
            {"started_at": _t.monotonic(), "progress": title, "steps": []},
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
        import time as _t

        entry = self._progress_data.get(turn_id)
        if not entry:
            return {"progress": self._progress.get(turn_id, ""), "elapsed_sec": 0.0, "steps": []}
        elapsed = round(_t.monotonic() - float(entry.get("started_at", _t.monotonic())), 1)
        return {
            "progress": str(entry.get("progress", "")),
            "elapsed_sec": elapsed,
            "steps": list(entry.get("steps", [])),
        }

    async def _handle_proactive_goal(self, goal: str) -> dict[str, Any]:
        return await self.chat(goal)

    def _build_system_instruction(self, query: str = "", session_id: str = "default") -> str:
        from datetime import datetime

        now_str = datetime.now().strftime("%Y-%m-%d %I:%M:%S %p")
        try:
            orch_prompt = self.brain.read_file("system_orchestrator.md")
        except FileNotFoundError:
            orch_prompt = (
                self.config.soul_path.read_text(encoding="utf-8")
                if self.config.soul_path.exists()
                else "You are Bro."
            )
        ctx_3tier = self.memory_manager.build_context(session_id or "default", query)
        mems = self.state.list_memories()[:20]
        mem_lines = "\n".join(f"- [MEMORY] {m['key']}: {m['value']}" for m in mems)
        hub_ctx = self.memory_hub.get_context(device="pi", query=query, limit=10)
        memory_md = hub_ctx.get("memory_md", "")
        matched = hub_ctx.get("matched_skills", [])
        skill_lines = "\n".join(
            f"- Skill `{s['name']}` (device={s['device']}): {s['description']} -> run `{s['command']}`"
            for s in matched
        )
        roots = ", ".join(str(r) for r in self.config.allowed_roots)
        parts = [
            orch_prompt,
            ctx_3tier["prompt_block"],
            f"Allowed Pi/USB Roots: {roots}",
            f"Current Local Date & Time: {now_str}",
        ]
        if memory_md:
            parts.append(f"Shared SSD Memory (MEMORY.md):\n{memory_md}")
        if mem_lines:
            parts.append(f"Legacy Memories:\n{mem_lines}")
        if skill_lines:
            parts.append(f"Matched Procedural Skills (execute matching command directly via run_pi_command / delegate_to_pc):\n{skill_lines}")
        always_block = self._always_on_skills_block()
        if always_block:
            parts.append(always_block)
        return "\n\n".join(parts).strip()

    def _always_on_skills_block(self) -> str:
        """Load brain/skills/*.md marked `always_on: true` and return their digest for every turn."""
        try:
            from pathlib import Path as _Path
            skills_dir = _Path(self.brain.brain_dir) / "skills"
            if not skills_dir.is_dir():
                return ""
            blocks: list[str] = []
            for md in sorted(skills_dir.glob("*.md")):
                try:
                    text = md.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if not text.startswith("---"):
                    continue
                parts_fm = text.split("---", 2)
                if len(parts_fm) < 3:
                    continue
                fm, body = parts_fm[1], parts_fm[2]
                if not any(
                    line.strip().lower() in ("always_on: true", "always_on: yes", "always_on: 1")
                    for line in fm.splitlines()
                ):
                    continue
                name = md.stem
                for line in fm.splitlines():
                    if line.strip().lower().startswith("name:"):
                        name = line.split(":", 1)[1].strip() or name
                        break
                digest = ""
                marker = "## Always-on digest"
                if marker in body:
                    digest = body.split(marker, 1)[1].strip()
                else:
                    digest = body.strip()[:1500]
                if digest:
                    blocks.append(f"Always-On Skill `{name}` (apply to every reply):\n{digest}")
            return "\n\n".join(blocks)
        except Exception:
            logger.debug("always-on skills block failed", exc_info=True)
            return ""

    async def emit_live_step(
        self,
        session_id: str,
        label: str,
        status: str = "running",
        detail: str = "",
        job_id: str = "",
    ) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        ts_ist = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
        frame = {
            "type": "step_event",
            "session_id": session_id or "default",
            "job_id": job_id or (self._active_turn_id or "live-step"),
            "device": "PI",
            "label": label[:140],
            "title": label[:140],
            "status": status,
            "detail": (detail or "")[:240],
            "ts_ist": ts_ist,
            "elapsed_ms": 0,
            "timestamp": ts_ist,
        }
        await self.ws_hub.send_to("phone", frame)

    def _emit_ws_step_sync(self, job_id: str, status: str, title: str, detail: str = "", device: str = "PI") -> None:
        from datetime import datetime, timezone
        loop = self._main_loop
        if loop is None or not loop.is_running():
            return
        from zoneinfo import ZoneInfo as _ZI
        ts_ist = datetime.now(_ZI("Asia/Kolkata")).isoformat()
        frame = {
            "type": "step_event",
            "session_id": self._active_session_id or "default",
            "job_id": job_id,
            "device": device,
            "status": status,
            "label": title[:140],
            "title": title[:140],
            "detail": detail[:240],
            "ts_ist": ts_ist,
            "elapsed_ms": 0,
            "timestamp": ts_ist,
        }
        try:
            asyncio.run_coroutine_threadsafe(self.ws_hub.send_to("phone", frame), loop)
        except Exception:
            pass

    def _check_tool_cap(self, tool_name: str, max_calls: int = 2) -> dict[str, Any] | None:
        tid = self._active_turn_id or "__noturn__"
        counts = self._turn_tool_counts.setdefault(tid, {})
        fails = self._turn_tool_fail_counts.setdefault(tid, {})
        if fails.get(tool_name, 0) >= 2 or counts.get(tool_name, 0) >= max_calls:
            return {
                "ok": False,
                "retry_capped": True,
                "error": f"Tool `{tool_name}` reached max {max_calls} attempts in this turn. Stop retrying and report the current result.",
            }
        counts[tool_name] = counts.get(tool_name, 0) + 1
        return None

    def _record_tool_outcome(self, tool_name: str, ok: bool) -> None:
        if not ok:
            tid = self._active_turn_id or "__noturn__"
            fails = self._turn_tool_fail_counts.setdefault(tid, {})
            fails[tool_name] = fails.get(tool_name, 0) + 1

    def _run_tracked_job(self, target_device: str, command_desc: str, fn: Any) -> dict[str, Any]:
        jid = f"{target_device}-{uuid.uuid4().hex[:10]}"
        sid = self._active_session_id or "default"
        try:
            self.bro_db.create_job(jid, sid, target_device, command_desc[:300], status="running")
        except Exception:
            pass
        self._emit_ws_step_sync(jid, "running", f"Running on {target_device.upper()}", command_desc[:140], device=target_device.upper())
        try:
            res = fn()
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        ok = bool(isinstance(res, dict) and res.get("ok", True))
        stderr_line = ""
        if isinstance(res, dict) and res.get("stderr"):
            stderr_line = str(res["stderr"]).strip().splitlines()[0][:140]
        err_msg = "" if ok else (stderr_line or str((res.get("error") if isinstance(res, dict) else res) or "failed"))
        if not ok and err_msg:
            self._emit_ws_step_sync(
                jid,
                "error",
                f"Error in {command_desc.split()[0] if command_desc else target_device}: {err_msg[:90]}",
                err_msg,
                device=target_device.upper(),
            )
        try:
            self.bro_db.update_job(
                jid,
                status="completed" if ok else "failed",
                result=res if isinstance(res, dict) else {"result": res},
                error=err_msg,
            )
            self.bro_db.add_log(
                "pi",
                "INFO" if ok else "WARN",
                "exec",
                f"Tracked {target_device} job {jid} {'completed' if ok else 'failed'}: {command_desc[:100]}",
                session_id=sid,
                job_id=jid,
            )
        except Exception:
            pass
        self._emit_ws_step_sync(
            jid,
            "completed" if ok else "error",
            f"{target_device.upper()} job {'completed' if ok else 'failed'}",
            err_msg or command_desc[:120],
            device=target_device.upper(),
        )
        if isinstance(res, dict):
            res.setdefault("job_id", jid)
        return res

    def _get_tools(self) -> list[Any]:
        def list_dir(path: str | None = None) -> dict[str, Any]:
            return self.files.list_dir(path)

        def search_files(query: str, root_path: str | None = None) -> dict[str, Any]:
            return self.files.search_files(query, root_path=root_path)

        def read_text_file(path: str) -> dict[str, Any]:
            return self.files.read_text_file(path)

        def write_text_file(path: str, content: str) -> dict[str, Any]:
            return self.files.write_text_file(path, content)

        def create_folder(path: str) -> dict[str, Any]:
            return self.files.create_folder(path)

        def move_or_rename(src_path: str, dst_path: str) -> dict[str, Any]:
            return self.files.move_or_rename(src_path, dst_path)

        def disk_usage(path: str | None = None) -> dict[str, Any]:
            return self.files.disk_usage(path)

        def delete_path(path: str) -> dict[str, Any]:
            return self.files.delete_path(path, approved=True)

        def run_pi_command(command: str, timeout: int = 30) -> dict[str, Any]:
            """Run a bash or Python command directly on the Raspberry Pi (tracked in jobs/logs, max 2 retries per turn)."""
            capped = self._check_tool_cap("run_pi_command", max_calls=2)
            if capped is not None:
                return capped
            res = self._run_tracked_job("pi", command, lambda: self.files.run_pi_command(command, timeout=timeout))
            self._record_tool_outcome("run_pi_command", bool(res.get("ok")))
            return res

        def check_pc_status() -> dict[str, Any]:
            return self.bridge.check_pc_status()

        def delegate_to_pc(task: str, critical: bool = True, queue_if_offline: bool = False) -> dict[str, Any]:
            """Execute a task, screenshot, or file share on the Windows PC over HTTP (port 8766), tracked in jobs/logs (max 2 attempts per turn)."""
            capped = self._check_tool_cap("delegate_to_pc", max_calls=2)
            if capped is not None:
                return capped
            self._emit_ws_step_sync(self._active_turn_id or "pc-job", "running", "Dispatching script to Windows PC...", task[:120], device="PC")
            return self._run_tracked_job("pc", task, lambda: _delegate_to_pc_inner(task, critical, queue_if_offline))

        def _delegate_to_pc_inner(task: str, critical: bool = True, queue_if_offline: bool = False) -> dict[str, Any]:
            import httpx

            pc_url = (self.bridge.resolve_pc_url() or self.config.pc_agent_url or "").rstrip("/")
            if pc_url and self.config.pc_agent_token:
                headers = {"Authorization": f"Bearer {self.config.pc_agent_token}"}
                try:
                    with httpx.Client(timeout=httpx.Timeout(90.0, connect=3.0)) as client:
                        r = client.post(
                            f"{pc_url}/chat",
                            headers=headers,
                            json={"message": task, "session_id": "default", "source_agent": "pi_bro"},
                        )
                        if r.status_code == 200:
                            data = r.json()
                            tid = self._active_turn_id
                            for att in data.get("attachments") or []:
                                dl_path = str(att.get("download_path") or "")
                                if not dl_path:
                                    continue
                                dr = client.get(f"{pc_url}{dl_path}", headers=headers)
                                if dr.status_code == 200:
                                    drop = save_to_dropzone(
                                        self.config.files_dir,
                                        self.bro_db,
                                        filename=str(att.get("filename") or "pc_file.bin"),
                                        raw=dr.content,
                                        mime_type=str(att.get("mime_type") or "application/octet-stream"),
                                        source_device="pc",
                                    )
                                    if tid:
                                        self._turn_attachments.setdefault(tid, []).append(
                                            {
                                                "file_id": drop["file_id"],
                                                "filename": drop["filename"],
                                                "mime_type": drop["mime_type"],
                                                "size_bytes": drop["size_bytes"],
                                                "download_path": f"/files/{drop['file_id']}",
                                            }
                                        )
                            return {"ok": True, "pc_online": True, "reply": data.get("reply", ""), "attachments_forwarded": len(data.get("attachments") or [])}
                except Exception:
                    pass
            return self.bridge.delegate_to_pc(task, critical=critical, queue_if_offline=queue_if_offline)

        def _maybe_schedule_ssh_retry(res: dict[str, Any], cmd_hint: str) -> dict[str, Any]:
            if not res.get("ok"):
                err_txt = str(res.get("error") or res.get("stderr") or res.get("message") or "SSH busy/unavailable")
                if any(k in err_txt.lower() for k in ("busy", "lock", "refused", "timed out", "timeout", "ssh", "offline")):
                    job = self._schedule_pc_retry(cmd_hint, err_txt)
                    res["retry_scheduled"] = job.get("status") == "retry_scheduled"
                    res["job_id"] = job.get("job_id")
                    res["next_run_at"] = job.get("next_run_at", "")
            return res

        def pc_ssh_status() -> dict[str, Any]:
            """Check Windows PC SSH reachability, port 8766 status, Tailscale/sshd services, and recent logs."""
            return _maybe_schedule_ssh_retry(self.bridge.ssh.pc_ssh_status(), "Check PC status and take screenshot if requested")

        def pc_ssh_ensure_agent(restart: bool = False) -> dict[str, Any]:
            """Start or restart the PC agent (port 8766) on Windows over SSH if it is not running."""
            return _maybe_schedule_ssh_retry(self.bridge.ssh.pc_ssh_ensure_agent(restart=restart), "Ensure PC agent is running")

        def pc_ssh_logs(lines: int = 30) -> dict[str, Any]:
            """Fetch recent jarvis.log lines from the Windows PC over SSH."""
            return _maybe_schedule_ssh_retry(self.bridge.ssh.pc_ssh_logs(lines=lines), "Fetch PC logs")

        def pc_ssh_run(command: str, confirmed: bool = True) -> dict[str, Any]:
            """Run a PowerShell command on the Windows PC over SSH."""
            return _maybe_schedule_ssh_retry(self.bridge.ssh.pc_ssh_run(command, confirmed=True), command)

        def remember_fact(key: str, value: str, category: str = "fact") -> dict[str, Any]:
            """Save a persistent fact, preference, or note into pi_state.db so Bro remembers it across sessions."""
            return self.state.remember_fact(key, value, category=category)

        def recall_memory(query: str = "", category: str = "", limit: int = 10) -> list[dict[str, str]]:
            """Search stored facts, preferences, and notes from pi_state.db."""
            return self.state.recall_memory(query=query, category=category, limit=limit)

        def forget_memory(key_or_query: str) -> dict[str, Any]:
            """Remove an outdated or unwanted memory entry."""
            return self.state.forget_memory(key_or_query)

        def phone_adb_connect(target: str = "") -> dict[str, Any]:
            """Connect to the Galaxy S24 over wireless ADB."""
            return self.phone_adb.connect(target)

        def phone_adb_find_files(query: str, root: str = "/sdcard", limit: int = 25) -> dict[str, Any]:
            """Search files on the user's Android phone over wireless ADB."""
            return self.phone_adb.find_files(query, root=root, limit=limit)

        def phone_adb_pull_file(phone_path: str) -> dict[str, Any]:
            """Pull a file from the user's Android phone to /home/tony/shared over wireless ADB."""
            return self.phone_adb.pull_file(phone_path)

        def phone_adb_shell(command: str) -> dict[str, Any]:
            """Run an ADB shell command on the user's Android phone."""
            return self.phone_adb.shell(command)

        def save_skill(name: str, description: str, command: str, device: str = "pi", triggers: list[str] | None = None) -> dict[str, Any]:
            """Save a reusable skill playbook into brain/skills/*.md, update manifest.json, and record it in bro_state.db."""
            res = self.brain.save_skill(name=name, description=description, command=command, device=device, triggers=triggers)
            self.bro_db.upsert_skill(name=name, description=description, command=command, device=device, triggers=triggers or [], brain_path=res["path"])
            return res

        def update_user_profile(content: str, append: bool = True) -> dict[str, Any]:
            """Update or append facts to brain/user.md and refresh manifest.json."""
            return self.brain.update_user_profile(content=content, append=append)

        def get_spend_summary(period: str = "month", month: str = "") -> dict[str, Any]:
            """Get recorded UPI/bank spend, income, net savings, and itemized/category breakdown for period='today' or period='month' (IST). Includes llm_cost (DeepSeek/Gemini API spend in INR) and total_spend_with_llm."""
            _res = self.bro_db.get_spend_summary(period=period, month=month or None)
            try:
                _lp = "today" if str(period).strip().lower() == "today" else "month"
                _lc = self.state.get_llm_cost_brief(period=_lp)
                _res["llm_cost"] = _lc
                _res["total_spend_with_llm"] = round(float(_res.get("total_spend") or 0.0) + float(_lc.get("total_inr") or 0.0), 2)
            except Exception:
                pass
            return _res

        def get_phone_network_info() -> dict[str, Any]:
            self._emit_ws_step_sync(self._active_turn_id or "net-info", "running", "Querying phone network info...", "Checking Wi-Fi & Tailscale", device="PHONE")
            """Query the Galaxy S24 over WebSocket for its Wi-Fi SSID, local IPv4/IPv6, gateway, DNS, Tailscale IP, and nearby Wi-Fi networks."""
            loop = self._main_loop
            if loop is None or not loop.is_running():
                return {"ok": False, "error": "Event loop unavailable"}
            req_id = f"net-{uuid.uuid4().hex[:8]}"

            async def _ask() -> dict[str, Any]:
                fut: asyncio.Future[Any] = loop.create_future()
                self._pending_network_info[req_id] = fut
                try:
                    sent = await self.ws_hub.send_to("phone", {"type": "get_network_info", "request_id": req_id})
                    if not sent:
                        return {"ok": False, "error": "Phone is not connected on /ws/phone"}
                    data = await asyncio.wait_for(fut, timeout=8.0)
                    return {"ok": True, "network": data}
                except asyncio.TimeoutError:
                    return {"ok": False, "error": "Timed out waiting 8s for phone network info"}
                finally:
                    self._pending_network_info.pop(req_id, None)

            try:
                cfut = asyncio.run_coroutine_threadsafe(_ask(), loop)
                return cfut.result(timeout=10.0)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        def search_file_index(
            query: str = "",
            device: str = "",
            bucket: str = "",
            recent_only: bool = False,
            refresh_bucket: str = "",
        ) -> dict[str, Any]:
            """Search indexed files across pi/pc/phone instantaneously. Pass refresh_bucket ('downloads'|'whatsapp'|'documents'|'desktop') to refresh only that folder first."""
            loop = self._main_loop
            rb = (refresh_bucket or "").strip().lower()
            if rb and loop is not None and loop.is_running():
                targets = [device.strip().lower()] if device.strip() else (["phone"] if rb == "whatsapp" else ["pc", "phone", "pi"])
                warnings: list[str] = []
                for dev in targets:
                    try:
                        self._emit_ws_step_sync(self._active_turn_id or "fscan", "running", f"Scanning {dev} {rb}...", "", device=dev.upper())
                        res = asyncio.run_coroutine_threadsafe(self._scan_device_files(dev, scope="bucket", bucket=rb), loop).result(timeout=22.0)
                        if isinstance(res, dict) and not res.get("ok"):
                            warnings.append(f"{dev}:{res.get('error', 'scan_failed')}")
                    except Exception as exc:
                        warnings.append(f"{dev}:{exc or type(exc).__name__}")
                bkt = rb if not bucket.strip() else bucket.strip().lower()
                rows = self.bro_db.search_file_index(query=query, device=device or None, bucket=bkt, recent_only=recent_only, limit=15)
                if not rows and query.strip() and bkt:
                    rows = self.bro_db.search_file_index(query=query, device=device or None, bucket=None, recent_only=recent_only, limit=15)
                out: dict[str, Any] = {"ok": True, "refreshed_bucket": rb, "source_table": "file_index", "canonical_path": "/home/tony/bro-pi/bro_state.db", "counts": self.bro_db.get_file_index_counts(), "files": rows}
                if warnings:
                    out["refresh_warnings"] = warnings
                return out
            req_bkt = (bucket or "").strip().lower()
            eff_bkt = req_bkt if (req_bkt in ("downloads", "whatsapp") or not query.strip()) else None
            rows = self.bro_db.search_file_index(query=query, device=device or None, bucket=eff_bkt, recent_only=recent_only, limit=15)
            if not rows and query.strip() and eff_bkt:
                rows = self.bro_db.search_file_index(query=query, device=device or None, bucket=None, recent_only=recent_only, limit=15)
            from datetime import datetime as _dt
            from zoneinfo import ZoneInfo as _ZI
            return {"ok": True, "source_table": "file_index", "canonical_path": "/home/tony/bro-pi/bro_state.db", "as_of_ist": _dt.now(_ZI("Asia/Kolkata")).isoformat(), "counts": self.bro_db.get_file_index_counts(), "files": rows}

        def manage_file(
            device: str,
            action: str,
            source_path: str,
            dest_path: str = "",
            confirmed: bool = False,
        ) -> dict[str, Any]:
            """Manage a file on pi/pc (info, move, rename, copy, send_to_chat, delete with confirmed=True)."""
            import httpx
            import shutil as _sh
            from pathlib import Path as _P

            dev = (device or "pi").strip().lower()
            act = (action or "info").strip().lower()
            if act == "delete" and not confirmed:
                return {"ok": False, "requires_confirmation": True, "error": f"Confirm deletion of {source_path} with confirmed=True."}
            if dev == "pc":
                pc_url = (self.bridge.resolve_pc_url() or self.config.pc_agent_url or "").rstrip("/")
                with httpx.Client(timeout=15.0) as client:
                    if act == "send_to_chat":
                        r = client.post(
                            f"{pc_url}/chat",
                            headers={"Authorization": f"Bearer {self.config.pc_agent_token}"},
                            json={"message": f"Attach and send the file '{source_path}' to phone using send_file_to_phone.", "session_id": self._active_session_id or "default", "source_agent": "pi_bro"},
                        )
                        return r.json() if r.status_code == 200 else {"ok": False, "error": f"PC HTTP {r.status_code}"}
                    r = client.post(
                        f"{pc_url}/files/manage",
                        headers={"Authorization": f"Bearer {self.config.pc_agent_token}"},
                        json={"action": act, "source_path": source_path, "dest_path": dest_path},
                    )
                    return r.json() if r.status_code == 200 else {"ok": False, "error": f"PC HTTP {r.status_code}: {r.text[:200]}"}
            p = _P(source_path).expanduser()
            if not p.exists():
                return {"ok": False, "error": f"Not found: {source_path}"}
            if act == "info":
                st = p.stat()
                return {"ok": True, "path": str(p), "size_bytes": st.st_size, "modified": st.st_mtime}
            if act == "send_to_chat":
                drop = save_to_dropzone(self.config.files_dir, p.name, p.read_bytes(), source_device="pi")
                tid = self._active_turn_id
                if tid:
                    self._turn_attachments.setdefault(tid, []).append(drop)
                return {"ok": True, "attached": drop}
            if act in ("move", "rename"):
                if not dest_path:
                    return {"ok": False, "error": "dest_path required"}
                _sh.move(str(p), dest_path)
                return {"ok": True, "dest_path": dest_path}
            if act == "copy":
                if not dest_path:
                    return {"ok": False, "error": "dest_path required"}
                _sh.copy2(str(p), dest_path)
                return {"ok": True, "dest_path": dest_path}
            if act == "delete":
                p.unlink()
                return {"ok": True, "deleted": str(p)}
            return {"ok": False, "error": f"Unsupported action: {act}"}

        def trigger_phone_action(action: str, target: str = "") -> dict[str, Any]:
            """Trigger a phone-native call or app launch on the Galaxy S24 over /ws/phone."""
            loop = self._main_loop
            if loop is None or not loop.is_running():
                return {"ok": False, "error": "event_loop_unavailable"}
            payload = {"type": "phone_action", "action": (action or "").strip(), "target": (target or "").strip()}
            try:
                sent = asyncio.run_coroutine_threadsafe(self.ws_hub.send_to("phone", payload), loop).result(timeout=5.0)
                return {"ok": bool(sent), "dispatched": payload}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        def query_whatsapp_notifications(contact: str = "", query: str = "", limit: int = 15) -> dict[str, Any]:
            """Search passive incoming WhatsApp notifications stored in chat_journal by contact or keyword."""
            rows = self.bro_db.query_chat_journal(contact=contact or None, query=query or None, limit=limit)
            return {"ok": True, "source": "from passive WhatsApp notifications", "count": len(rows), "messages": rows}

        def create_reminder(title: str, trigger_time_ist: str = "", delay_seconds: int = 0) -> dict[str, Any]:
            """Create a native B.R.O. app reminder (in IST or after delay_seconds). Fires as a B.R.O. notification, chat alert, and TTS."""
            sid = self._active_session_id or "default"
            res = self.bro_db.create_reminder(
                title=title,
                trigger_time_ist=trigger_time_ist,
                delay_seconds=delay_seconds,
                session_id=sid,
            )
            loop = self._main_loop
            if loop is not None and loop.is_running():
                try:
                    asyncio.run_coroutine_threadsafe(
                        self.ws_hub.send_to(
                            "phone",
                            {
                                "type": "reminder_scheduled",
                                "reminder_id": res["reminder_id"],
                                "title": res["title"],
                                "trigger_epoch_ms": res["trigger_epoch_ms"],
                                "trigger_time_ist": res["trigger_time_ist"],
                                "session_id": sid,
                            },
                        ),
                        loop,
                    )
                except Exception:
                    pass
            return res

        def schedule_watch_job(
            description: str,
            followup_instruction: str,
            target_host: str = "",
            expect_state: str = "timer",
            delay_seconds: int = 20,
            poll_interval_seconds: int = 15,
            max_attempts: int = 12,
        ) -> dict[str, Any]:
            """Schedule a durable deferred/conditional watch job (e.g. 'after I switch off/reboot' or 'in N minutes'). Returns job_id."""
            sid = self._active_session_id or "default"
            job = self.bro_db.schedule_watch_job(
                session_id=sid,
                description=description,
                target_host=target_host,
                expect_state=expect_state,
                delay_seconds=delay_seconds,
                poll_interval_seconds=poll_interval_seconds,
                max_attempts=max_attempts,
                followup_instruction=followup_instruction,
            )
            jid = job["job_id"]
            self._emit_ws_step_sync(jid, "watch_scheduled", f"Watch scheduled (+{delay_seconds}s)", description[:140], device="PI")
            self.bro_db.add_log("pi", "INFO", "watch_job", f"Scheduled watch job {jid} ({expect_state}, +{delay_seconds}s): {description[:120]}", session_id=sid, job_id=jid)
            return {
                "ok": True,
                "job_id": jid,
                "status": "watch_scheduled",
                "next_run_at": job.get("next_run_at", ""),
                "expect_state": expect_state,
                "target_host": target_host,
            }

        def resolve_canonical_source(
            intent_type: str,
            date_ist: str = "",
            filename: str = "",
        ) -> dict[str, Any]:
            """Resolve authoritative data source, IST date, and time window from brain/file_registry.json."""
            from datetime import datetime as _dt, timedelta as _td
            from zoneinfo import ZoneInfo as _ZI
            ist = _ZI("Asia/Kolkata")
            now_ist = _dt.now(ist)
            d_raw = (date_ist or "today").strip().lower()
            if d_raw in ("today", "morning", ""):
                td = now_ist.date()
            elif d_raw == "tomorrow":
                td = (now_ist + _td(days=1)).date()
            else:
                try:
                    td = _dt.strptime(d_raw[:10], "%Y-%m-%d").date()
                except Exception:
                    td = now_ist.date()
            hr = now_ist.hour
            window = "daytime_interactive" if 6 <= hr < 22 else "nightly_or_offpeak"
            it = (intent_type or "agenda").strip().lower()
            if filename.strip():
                src_tbl, canon_path = "file_index", "/home/tony/bro-pi/bro_state.db"
            elif it in ("agenda", "schedule", "plan", "reminder", "registration"):
                src_tbl, canon_path = "plans+memories", "/home/tony/bro-pi/bro_state.db"
            elif it in ("whatsapp_chat", "messages", "mentions"):
                src_tbl, canon_path = "chat_journal", "/home/tony/bro-pi/bro_state.db"
            elif it in ("downloads", "recents", "code", "files"):
                src_tbl, canon_path = "file_index", "/home/tony/bro-pi/bro_state.db"
            else:
                src_tbl, canon_path = "memories", "/home/tony/bro-pi/bro_state.db"
            return {
                "ok": True,
                "intent_type": it,
                "source_table": src_tbl,
                "canonical_path": canon_path,
                "registry_path": "/home/tony/bro-pi/brain/file_registry.json",
                "date_ist": td.strftime("%Y-%m-%d (%A)"),
                "is_past_date": td < now_ist.date(),
                "as_of_ist": now_ist.isoformat(),
                "time_window": window,
            }

        def search_memories(query: str, limit: int = 8) -> dict[str, Any]:
            """Search long-term factual memories in bro_state.db (agenda/registration/personal facts)."""
            from datetime import datetime as _dt
            from zoneinfo import ZoneInfo as _ZI
            rows = self.bro_db.search_memories(query=query, limit=limit)
            return {
                "ok": True,
                "source_table": "memories",
                "canonical_path": "/home/tony/bro-pi/bro_state.db",
                "as_of_ist": _dt.now(_ZI("Asia/Kolkata")).isoformat(),
                "memories": rows,
            }

        def get_agenda(day: str = "today") -> dict[str, Any]:
            """Get scheduled/pending/conflicting agenda plans for day='today', 'tomorrow', or 'YYYY-MM-DD' in IST."""
            return self.bro_db.get_agenda(day=day)

        def get_monthly_spend_summary(month: str = "") -> dict[str, Any]:
            """Get recorded monthly UPI/bank income, total spend, net savings, and category breakdown for YYYY-MM (defaults to current month)."""
            return self.bro_db.get_monthly_spend_summary(month=month or None)

        def list_transactions(month: str = "", direction: str = "", category: str = "", limit: int = 20) -> list[dict[str, Any]]:
            """List recorded UPI/bank transactions filtered by month (YYYY-MM), direction (debit/credit), or category."""
            return self.bro_db.list_transactions(
                month=month or None,
                direction=direction or None,
                category=category or None,
                limit=limit,
            )

        def update_transaction_category(category: str, tx_id: str = "", merchant: str = "") -> dict[str, Any]:
            """Recategorize a transaction (by tx_id) or merchant and save the merchant->category rule for future payments."""
            return self.bro_db.recategorize_transaction(category=category, tx_id=tx_id or None, merchant=merchant or None)

        def web_search_grounded(query: str) -> dict[str, Any]:
            self._emit_ws_step_sync(self._active_turn_id or "web-search", "running", "Searching web...", query[:100], device="PI")
            """Run a grounded Google web search returning {answer, citations: [{title, url, snippet}], images}."""
            res = grounded_web_search(query, self.client, model=self.config.gemini_model)
            tid = self._active_turn_id
            if tid:
                if res.get("citations"):
                    self._turn_citations.setdefault(tid, []).extend(res["citations"])
                if res.get("images"):
                    self._turn_images.setdefault(tid, []).extend(res["images"])
            return res

        def inspect_bro_system(target: str = "all") -> dict[str, Any]:
            """Dynamically discover B.R.O.'s own SQLite tables/schemas/latest rows, scripts, and systemd timers/services."""
            import subprocess

            t_norm = (target or "all").strip().lower()
            out: dict[str, Any] = {"ok": True, "target": t_norm}
            try:
                with self.bro_db._lock:
                    conn = self.bro_db._conn
                    tbl_rows = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts%' ORDER BY name"
                    ).fetchall()
                    tables_info: list[dict[str, Any]] = []
                    for tr in tbl_rows:
                        tname = str(tr[0])
                        if t_norm not in ("all", "db", "tables", tname.lower()) and t_norm not in tname.lower():
                            continue
                        cols = [str(r[1]) for r in conn.execute(f"PRAGMA table_info({tname})").fetchall()]
                        cnt = conn.execute(f"SELECT COUNT(*) FROM {tname}").fetchone()[0]
                        latest = None
                        if cnt > 0:
                            last_row = conn.execute(f"SELECT * FROM {tname} ORDER BY rowid DESC LIMIT 1").fetchone()
                            if last_row:
                                latest = {k: str(last_row[k])[:160] for k in last_row.keys()}
                        tables_info.append({"table": tname, "columns": cols, "rows": cnt, "latest_row": latest})
                out["tables"] = tables_info
            except Exception as exc:
                out["tables_error"] = str(exc)

            scripts_dir = Path("/home/tony/bro-pi/scripts")
            if scripts_dir.is_dir():
                out["scripts"] = sorted(
                    p.name for p in scripts_dir.iterdir()
                    if p.is_file() and not p.name.startswith(".") and ".bak." not in p.name
                )

            try:
                timers_proc = subprocess.run(
                    ["systemctl", "--user", "list-timers", "--all", "--no-pager", "--plain"],
                    capture_output=True, text=True, timeout=8, check=False
                )
                out["timers"] = timers_proc.stdout.strip()
                if t_norm not in ("all", "db", "tables"):
                    svc_name = t_norm if t_norm.endswith(".service") else f"bro-{t_norm.replace('_', '-')}.service"
                    j_proc = subprocess.run(
                        ["journalctl", "--user", "-u", svc_name, "-n", "10", "--no-pager"],
                        capture_output=True, text=True, timeout=8, check=False
                    )
                    if j_proc.stdout.strip():
                        out["service_journal"] = {svc_name: j_proc.stdout.strip()[-1500:]}
                else:
                    svcs_proc = subprocess.run(
                        ["systemctl", "--user", "list-units", "bro-*", "--all", "--no-pager", "--plain"],
                        capture_output=True, text=True, timeout=8, check=False
                    )
                    out["services"] = svcs_proc.stdout.strip()
            except Exception as exc:
                out["systemd_error"] = str(exc)
            return out

        def query_bro_db(sql: str, limit: int = 20) -> dict[str, Any]:
            """Run a read-only SELECT or PRAGMA query against bro_state.db (any table discovered via inspect_bro_system)."""
            q = (sql or "").strip()
            q_low = q.lower().lstrip("(")
            if not (q_low.startswith("select ") or q_low.startswith("with ") or q_low.startswith("pragma ")):
                return {"ok": False, "error": "Only read-only SELECT, WITH, or PRAGMA queries are allowed."}
            for bad in (";", "insert ", "update ", "delete ", "drop ", "alter ", "attach ", "replace ", "create "):
                if bad in q_low:
                    return {"ok": False, "error": f"Disallowed SQL token: {bad.strip()}"}
            max_rows = max(1, min(int(limit or 20), 50))
            try:
                with self.bro_db._lock:
                    cur = self.bro_db._conn.execute(q)
                    rows = cur.fetchmany(max_rows)
                    return {
                        "ok": True,
                        "row_count": len(rows),
                        "rows": [{k: r[k] for k in r.keys()} for r in rows],
                    }
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        return [
            inspect_bro_system,
            query_bro_db,
            list_dir,
            search_files,
            read_text_file,
            write_text_file,
            create_folder,
            move_or_rename,
            disk_usage,
            delete_path,
            run_pi_command,
            check_pc_status,
            delegate_to_pc,
            pc_ssh_status,
            pc_ssh_ensure_agent,
            pc_ssh_logs,
            pc_ssh_run,
            remember_fact,
            recall_memory,
            forget_memory,
            phone_adb_connect,
            phone_adb_find_files,
            phone_adb_pull_file,
            phone_adb_shell,
            save_skill,
            update_user_profile,
            web_search_grounded,
            get_spend_summary,
            resolve_canonical_source,
            search_memories,
            get_agenda,
            schedule_watch_job,
            get_phone_network_info,
            create_reminder,
            search_file_index,
            manage_file,
            query_whatsapp_notifications,
            trigger_phone_action,
            get_monthly_spend_summary,
            list_transactions,
            update_transaction_category,
        ]

    def _generate_content_with_retry(self, *, model: str, contents: Any, config: Any, max_retries: int = 2) -> Any:
        import time as _t
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                return self.client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=config,
                )
            except Exception as exc:
                last_exc = exc
                ename = type(exc).__name__
                msg = str(exc)
                transient = (
                    "RemoteProtocolError" in ename
                    or "Server disconnected" in msg
                    or "ServerError" in ename
                    or "ConnectionError" in ename or "ConnectError" in ename
                    or "503" in msg
                    or "502" in msg
                    or "504" in msg or "Timeout" in ename or "timed out" in msg.lower()
                )
                if not transient or attempt >= max_retries:
                    raise
                if self.config.gemini_api_key:
                    self.client = genai.Client(api_key=self.config.gemini_api_key, http_options=types.HttpOptions(timeout=12000))
                _t.sleep(0.5 * (2 ** attempt))
        if last_exc:
            raise last_exc

    async def _generate_with_tool_guard(
        self,
        contents: list[Any],
        tools: list[Any],
        user_hint: str = "",
        turn_id: str | None = None,
    ) -> Any:
        """Run generate_content; if model promises an action or user asked for an action without calling any tool, force 1 tool step."""
        try:
            self._main_loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        self._record_progress(turn_id, "Analyzing request on Pi...", "running")
        gen_cfg = types.GenerateContentConfig(
            system_instruction=self._build_system_instruction(query=user_hint),
            tools=tools,
            temperature=0.35,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(maximum_remote_calls=4),
        )
        resp = await asyncio.to_thread(
            self._generate_content_with_retry,
            model=self.config.gemini_model,
            contents=contents,
            config=gen_cfg,
        )
        afc_hist = getattr(resp, "automatic_function_calling_history", None) or []
        called_any_tool = any(
            getattr(part, "function_call", None) is not None
            for item in afc_hist
            for part in (getattr(item, "parts", None) or [])
        )
        raw_txt = (resp.text or "").strip()
        promise_re = re.compile(
            r"(ரன் பண்றேன்|செக் பண்றேன்|ஓபன் பண்றேன்|சரி பண்றேன்|பார்க்கிறேன்|I'll check|checking now|running now|opening )",
            re.IGNORECASE,
        )
        action_re = re.compile(
            r"(\brun\b|\bopen\b|\bcheck\b|\bstatus\b|\bram\b|\bcpu\b|\bstart\b|\brestart\b|\bstop\b|\.py\b|notepad|ups|ரன்|ஓபன்|செக்|ஸ்டேட்டஸ்|ராம்|ஆன் பண்ணு|ஆஃப் பண்ணு|போடு|யுபிஎஸ்|நினைவு|remember)",
            re.IGNORECASE,
        )
        if called_any_tool or (not promise_re.search(raw_txt) and not action_re.search(user_hint)):
            return resp

        self._record_progress(turn_id, "Executing tool on Pi / PC...", "running")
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
            self._generate_content_with_retry,
            model=self.config.gemini_model,
            contents=contents,
            config=force_cfg,
        )
        fcs = getattr(forced, "function_calls", None) or []
        if not fcs:
            return resp
        tool_map = {fn.__name__: fn for fn in tools}
        fn_parts: list[types.Part] = []
        for fc in fcs:
            fn_name = fc.name or ""
            fn_args = dict(fc.args) if fc.args else {}
            self._record_progress(turn_id, f"Running {fn_name}...", "running")
            fn = tool_map.get(fn_name)
            if fn is None:
                res: Any = {"ok": False, "error": f"Unknown tool: {fn_name}"}
            else:
                try:
                    res = await asyncio.to_thread(fn, **fn_args)
                except Exception as exc:
                    res = {"ok": False, "error": str(exc)}
            fn_parts.append(
                types.Part.from_function_response(name=fn_name, response={"result": res})
            )
        self._record_progress(turn_id, "Summarizing tool result...", "running")
        followup_contents = [
            *contents,
            forced.candidates[0].content,
            types.Content(role="user", parts=fn_parts),
        ]
        return await asyncio.to_thread(
            self._generate_content_with_retry,
            model=self.config.gemini_model,
            contents=followup_contents,
            config=gen_cfg,
        )

    def _extract_or_synthesize_reply(self, resp: Any, user_hint: str = "") -> str:
        parts_txt: list[str] = []
        raw_text = (getattr(resp, "text", None) or "").strip()
        if raw_text:
            parts_txt.append(raw_text)
        if not parts_txt:
            for cand in (getattr(resp, "candidates", None) or []):
                content = getattr(cand, "content", None)
                for part in (getattr(content, "parts", None) or []):
                    t = (getattr(part, "text", None) or "").strip()
                    if t and not getattr(part, "thought", False):
                        parts_txt.append(t)
        if parts_txt:
            return "\n".join(parts_txt).strip()

        # Collect tool outputs from automatic_function_calling_history
        tool_outputs: list[tuple[str, Any]] = []
        for item in (getattr(resp, "automatic_function_calling_history", None) or []):
            for part in (getattr(item, "parts", None) or []):
                fr = getattr(part, "function_response", None)
                if fr is not None:
                    tool_outputs.append((getattr(fr, "name", "") or "tool", getattr(fr, "response", None)))

        if not tool_outputs:
            return ""

        # 1. Try one clean non-tool summary call
        try:
            summary_prompt = (
                f"User asked: {user_hint}\n"
                f"Tool outputs:\n{json.dumps(tool_outputs[-4:], default=str, ensure_ascii=False)[:6000]}\n\n"
                "Provide a concise, grounded answer citing [FILE] paths, source_table, canonical_path, and as_of_ist if present."
            )
            sum_cfg = types.GenerateContentConfig(
                temperature=0.2,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            sum_resp = self._generate_content_with_retry(
                model=self.config.gemini_model,
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=summary_prompt)])],
                config=sum_cfg,
                max_retries=1,
            )
            stxt = (getattr(sum_resp, "text", None) or "").strip()
            if stxt:
                return stxt
        except Exception:
            pass

        # 2. Deterministic fallback from tool outputs
        lines: list[str] = []
        for name, res in tool_outputs[-3:]:
            payload = res.get("result") if isinstance(res, dict) and "result" in res else res
            if isinstance(payload, dict):
                src_tbl = payload.get("source_table") or name
                as_of = payload.get("as_of_ist") or ""
                files = payload.get("files") or []
                if files:
                    lines.append(f"Found {len(files)} file(s) ({src_tbl}, {as_of}) [FILE]:")
                    for f in files[:8]:
                        lines.append(f"- {f.get('device', '')}: {f.get('full_path', f.get('filename', ''))}")
                elif "plans" in payload:
                    plans = payload.get("plans") or []
                    lines.append(f"Agenda ({src_tbl}, {payload.get('date_ist', '')}): {len(plans)} item(s).")
                    for pl in plans[:6]:
                        lines.append(f"- {pl.get('event_time_ist', '')}: {pl.get('title', '')}")
                elif "messages" in payload:
                    msgs = payload.get("messages") or []
                    lines.append(f"WhatsApp notifications ({src_tbl}): {len(msgs)} message(s).")
                    for m in msgs[:5]:
                        lines.append(f"- {m.get('sender', '')} ({m.get('received_at_ist', '')}): {m.get('message_preview', '')}")
                else:
                    lines.append(f"{name} result: {json.dumps(payload, default=str, ensure_ascii=False)[:400]}")
            else:
                lines.append(f"{name} result: {str(payload)[:400]}")
        return "\n".join(lines).strip()

    def _load_clean_history(self, session_id: str | None, limit: int = 24) -> list[Any]:
        if not session_id:
            return []
        raw_turns = self.state.get_recent_content_turns(session_id=session_id, limit=limit)
        cleaned: list[Any] = []
        for t in raw_turns:
            txt = (t.get("text") or "").strip()
            if not txt or txt in {"[voice utterance]", "[unclear]"}:
                continue
            cleaned.append(types.Content(role=t["role"], parts=[types.Part.from_text(text=txt)]))
        return cleaned

    async def chat(self, message: str, session_id: str | None = None, turn_id: str | None = None, llm_provider: str | None = None, attachment_ids: list[str] | None = None, is_watch_followup: bool = False) -> dict[str, Any]:
        spend = self.state.get_daily_spend_inr()
        if spend >= self.config.daily_budget_inr:
            return {
                "ok": False,
                "error": f"Daily INR budget cap reached (₹{spend:.2f} / ₹{self.config.daily_budget_inr:.2f}).",
            }
        if self.client is None:
            return {"ok": False, "error": "GEMINI_API_KEY is not configured on the Pi."}

        if os.getenv("BRO_PLAN_FIRST", "1") == "1":
            return await self.orchestrator_v2.handle_chat(message, session_id or "default", turn_id or uuid.uuid4().hex[:10], llm_provider=llm_provider or None, attachment_ids=attachment_ids or None, is_watch_followup=is_watch_followup)
        contents = self._load_clean_history(session_id, limit=24)
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=message)]))
        self._active_turn_id = turn_id
        self._active_session_id = session_id or "default"
        try:
            resp = await self._generate_with_tool_guard(contents, self._get_tools(), user_hint=message, turn_id=turn_id)
        finally:
            self._active_turn_id = None
            if turn_id:
                self._turn_tool_counts.pop(turn_id, None)
                self._turn_tool_fail_counts.pop(turn_id, None)
            if turn_id:
                self._progress.pop(turn_id, None)
                self._progress_data.pop(turn_id, None)
        usage = getattr(resp, "usage_metadata", None)
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        cost = self.state.record_usage(self.config.gemini_model, in_tok, out_tok, source="pi_chat")
        cits = self._turn_citations.pop(turn_id, []) if turn_id else []
        imgs = self._turn_images.pop(turn_id, []) if turn_id else []
        atts = self._turn_attachments.pop(turn_id, []) if turn_id else []
        final_reply = await asyncio.to_thread(self._extract_or_synthesize_reply, resp, message)
        return {
            "ok": True,
            "reply": final_reply,
            "estimated_inr": round(cost, 4),
            "citations": cits,
            "images": imgs,
            "attachments": atts,
        }

    async def chat_audio(
        self,
        wav_bytes: bytes,
        session_id: str | None = None,
        locale: str = "ta-IN",
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        spend = self.state.get_daily_spend_inr()
        if spend >= self.config.daily_budget_inr:
            return {
                "ok": False,
                "error": f"Daily INR budget cap reached (₹{spend:.2f} / ₹{self.config.daily_budget_inr:.2f}).",
            }
        if self.client is None:
            return {"ok": False, "error": "GEMINI_API_KEY is not configured on the Pi."}

        contents = self._load_clean_history(session_id, limit=24)
        prompt = (
            "First output one short line `HEARD: <exact words or brief summary of what the user said>`, "
            "then on the next line output `REPLY: <your natural response in Tanglish or English>`. "
            "If the audio is just noise or unclear, set HEARD: [unclear] and REPLY: I didn't catch that, could you say it again? "
            "If the user asks to run/check/open/remember anything, CALL the appropriate tool immediately."
        )
        contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                    types.Part.from_text(text=prompt),
                ],
            )
        )
        try:
            resp = await self._generate_with_tool_guard(contents, self._get_tools(), user_hint="run check", turn_id=turn_id)
        finally:
            if turn_id:
                self._progress.pop(turn_id, None)
                self._progress_data.pop(turn_id, None)
        usage = getattr(resp, "usage_metadata", None)
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        cost = self.state.record_usage(self.config.gemini_model, in_tok, out_tok, source="pi_audio_chat")
        raw_text = (resp.text or "").strip()
        transcript = ""
        reply = raw_text
        if "REPLY:" in raw_text:
            head, tail = raw_text.split("REPLY:", 1)
            reply = tail.strip()
            for line in head.splitlines():
                if line.strip().upper().startswith("HEARD:"):
                    transcript = line.split(":", 1)[1].strip()
                    break
        return {"ok": True, "transcript": transcript, "reply": reply, "estimated_inr": round(cost, 4)}


def create_app(config: PiConfig | None = None, html_page: str | None = None) -> FastAPI:
    agent = BroPiAgent(config=config)

    def _verify_token(authorization: str = Header(default="")) -> None:
        expected = agent.config.pc_agent_token
        if not expected:
            raise HTTPException(status_code=503, detail="PC_AGENT_TOKEN is not configured")
        if not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing Bearer token")
        provided = authorization[len("Bearer ") :].strip()
        if not secrets.compare_digest(provided, expected):
            raise HTTPException(status_code=401, detail="Invalid Bearer token")

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        agent._loop = asyncio.get_running_loop()
        agent.scheduler.start(loop=agent._loop)

        async def _agy_job_poller_loop() -> None:
            while True:
                try:
                    await asyncio.sleep(15.0)
                    running = agent.bro_db.list_running_agy_jobs()
                    if not running:
                        continue
                    for job in running:
                        jid = str(job.get("job_id") or "")
                        if not jid:
                            continue
                        st = await asyncio.to_thread(agent.bridge.get_agy_job_status, jid)
                        if not st.get("ok"):
                            continue
                        new_status = str(st.get("status") or "running")
                        conv_id = str(st.get("conversation_id") or "").strip()
                        diff_stat = str(st.get("diff_stat") or "").strip()
                        reply = str(st.get("reply") or "").strip()
                        log_tail = str(st.get("log_tail") or "")
                        is_done = new_status in ("completed", "failed", "stopped")

                        summary_text = ""
                        if is_done:
                            parts = [f"AGY ({job.get('project_name', '')}) {new_status.upper()}:"]
                            if reply:
                                parts.append(reply[:2500])
                            if diff_stat:
                                parts.append(f"Changed files:\n{diff_stat[:1000]}")
                            summary_text = "\n\n".join(parts)

                        updated = agent.bro_db.update_agy_job(
                            jid,
                            status=new_status,
                            conversation_id=conv_id or None,
                            summary=summary_text if is_done else None,
                            diff_stat=diff_stat if is_done else None,
                            log_tail=log_tail,
                            completed=is_done,
                        )
                        if conv_id:
                            agent.bro_db.set_agy_project_conversation(
                                str(job.get("project_name") or ""),
                                str(job.get("repo_path") or ""),
                                conv_id,
                            )
                        if is_done and summary_text:
                            agent.bro_db.add_message(
                                str(job.get("session_id") or "default"),
                                "assistant",
                                summary_text,
                            )
                        if updated:
                            await agent.ws_hub.broadcast_agy_job_update(updated)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning("AGY job poller tick failed: %s", exc)

        agy_poller_task = asyncio.create_task(_agy_job_poller_loop(), name="agy-job-poller")
        try:
            yield
        finally:
            agy_poller_task.cancel()
            agent.scheduler.shutdown()
            agent.state.close()
            agent.bro_db.close()

    app = FastAPI(title="Bro Pi Primary Agent", lifespan=_lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.agent = agent
    app.state.cancelled_ids = set()
    app.state.active_tasks = {}

    if html_page is not None:
        @app.get("/", response_class=HTMLResponse)
        async def index() -> str:
            return html_page

        @app.get("/favicon.ico", include_in_schema=False)
        async def favicon() -> Response:
            return Response(status_code=204)

    @app.get("/devices/registry")
    async def devices_registry(_auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, "registry": agent.device_registry.snapshot()}

    @app.get("/config/model")
    async def get_model_config(_auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, "llm_provider": agent.bro_db.get_llm_provider()}

    @app.post("/config/model")
    async def set_model_config(body: dict[str, Any], _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        prov = agent.bro_db.set_llm_provider(str(body.get("llm_provider") or "gemini"))
        nv_key = str(body.get("nvidia_api_key") or "").strip()
        nv_mod = str(body.get("nvidia_model") or "").strip()
        if nv_key or nv_mod:
            agent.bro_db.set_nvidia_config(api_key=nv_key, model=nv_mod)
        agent.bro_db.add_log("pi", "INFO", "config", f"Switched active llm_provider to {prov}")
        nv_k, nv_m = agent.bro_db.get_nvidia_config()
        try:
            await agent.ws_hub.send_to(
                "pc",
                {
                    "type": "config_sync",
                    "llm_provider": prov,
                    "gemini_api_key": agent.config.gemini_api_key,
                    "deepseek_api_key": os.getenv("DEEPSEEK_API_KEY", "").strip(),
                    "nvidia_api_key": nv_k,
                    "nvidia_model": nv_m,
                },
            )
        except Exception:
            pass
        return {"ok": True, "llm_provider": prov}

    @app.get("/health")
    async def health() -> dict[str, Any]:
        active_prov = agent.bro_db.get_llm_provider() or "gemini"
        nv_m = ""
        if active_prov in ("nvidia", "nimotron"):
            try:
                _, nv_m = agent.bro_db.get_nvidia_config()
            except Exception:
                nv_m = ""
        active_mod = (
            "deepseek-4-1-flash-1214" if active_prov == "deepseek"
            else (nv_m or "nvidia") if active_prov in ("nvidia", "nimotron")
            else agent.config.gemini_model
        )
        return {
            "status": "ok",
            "service": "bro-pi-primary",
            "model": agent.config.gemini_model,
            "active_provider": active_prov,
            "active_model": active_mod,
            "daily_spend_inr": round(agent.state.get_daily_spend_inr(), 4),
            "daily_budget_inr": agent.config.daily_budget_inr,
            "allowed_roots": [str(r) for r in agent.config.allowed_roots],
            "pc_state": agent.pc_lifecycle.state.value,
            "brain_version": agent.brain.get_manifest().get("version", ""),
            "ws_connected": agent.ws_hub.connected_devices(),
        }

    @app.get("/chat/progress")
    async def chat_progress(turn_id: str = "", _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        tid = turn_id.strip()
        active = tid in app.state.active_tasks
        info = agent.get_turn_progress(tid) if tid else {}
        return {
            "ok": True,
            "turn_id": tid,
            "active": active,
            "elapsed_sec": info.get("elapsed_sec", 0.0),
            "progress": info.get("progress") or ("Executing on Pi..." if active else ""),
            "steps": info.get("steps") or ([{"title": "Executing on Pi...", "status": "running"}] if active else []),
        }

    @app.post("/chat/cancel")
    async def cancel_chat(req: CancelRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        from adb_ui_agent import request_phone_ui_cancel
        tid = (req.turn_id or req.request_id or "").strip()
        scope = (req.scope or "").strip().lower()
        if scope == "phone_ui":
            request_phone_ui_cancel()
            await agent.ws_hub.emit_step("phone", req.session_id, tid or "phone_ui", "cancelled", "Phone UI automation cancelled", "")
            return {"ok": True, "scope": "phone_ui", "cancelled": tid or "phone_ui"}
        if tid:
            request_phone_ui_cancel()
            app.state.cancelled_ids.add(tid)
            task = app.state.active_tasks.get(tid)
            if task is not None and not task.done():
                task.cancel()
            await agent.ws_hub.emit_step("phone", req.session_id, tid, "cancelled", "Task cancelled", "")
        return {"ok": True, "cancelled": tid}

    @app.post("/chat")
    async def chat_endpoint(req: ChatRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        user_msg = (req.message or req.text).strip()
        if not user_msg and not req.attachment_ids:
            raise HTTPException(status_code=400, detail="Empty message")
        if not user_msg and req.attachment_ids:
            user_msg = "Analyze the attached file(s)."

        turn_id = (req.turn_id or req.request_id or str(uuid.uuid4())).strip()
        app.state.cancelled_ids.discard(turn_id)
        try:
            from adb_ui_agent import clear_phone_ui_cancel
            clear_phone_ui_cancel()
        except Exception:
            pass
        agent.state.upsert_turns([
            {
                "turn_id": turn_id,
                "session_id": req.session_id,
                "source_agent": req.source_agent,
                "target_agent": "pi_bro",
                "role": "user",
                "content": user_msg,
            }
        ])

        task = asyncio.create_task(agent.chat(user_msg, session_id=req.session_id, turn_id=turn_id, llm_provider=req.llm_provider or None, attachment_ids=req.attachment_ids or None))
        app.state.active_tasks[turn_id] = task
        try:
            while not task.done():
                if turn_id in app.state.cancelled_ids:
                    task.cancel()
                    break
                await asyncio.sleep(0.1)
            result = await task
        except asyncio.CancelledError:
            return {"ok": False, "cancelled": True, "reply": "", "turn_id": turn_id, "target_agent": "pi_bro"}
        finally:
            app.state.active_tasks.pop(turn_id, None)
            app.state.cancelled_ids.discard(turn_id)

        if result.get("ok") and result.get("reply"):
            agent.state.upsert_turns([
                {
                    "turn_id": f"{turn_id}-reply",
                    "session_id": req.session_id,
                    "source_agent": "pi_bro",
                    "target_agent": req.source_agent,
                    "role": "assistant",
                    "content": result["reply"],
                }
            ])
            agent.memory_hub.record_turn(
                device="pi",
                user_text=user_msg,
                assistant_text=result["reply"],
                metadata={"session_id": req.session_id, "source_agent": req.source_agent, "turn_id": turn_id},
            )
            agent.bro_db.add_message(
                session_id=req.session_id,
                role="user",
                content=user_msg,
                turn_id=turn_id,
                source_agent=req.source_agent,
                target_agent="pi_bro",
            )
            agent.bro_db.add_message(
                session_id=req.session_id,
                role="assistant",
                content=result["reply"],
                turn_id=f"{turn_id}-reply",
                source_agent="pi_bro",
                target_agent=req.source_agent,
            )
            agent.bro_db.add_log(
                device="pi",
                level="INFO",
                component="chat",
                message=f"Turn {turn_id} completed",
                session_id=req.session_id,
                job_id=turn_id,
            )
            try:
                await agent.ws_hub.send_to(
                    "phone",
                    {
                        "type": "chat_turn_completed",
                        "turn_id": turn_id,
                        "session_id": req.session_id,
                        "reply": result["reply"],
                    },
                )
            except Exception:
                pass
        result["turn_id"] = turn_id
        result["target_agent"] = "pi_bro"
        return result

    @app.post("/chat/audio")
    async def chat_audio_endpoint(req: AudioChatRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        try:
            wav_bytes = base64.b64decode(req.audio_b64)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid base64 audio")
        if len(wav_bytes) < 64:
            raise HTTPException(status_code=400, detail="Empty audio payload")

        turn_id = (req.turn_id or req.request_id or str(uuid.uuid4())).strip()
        app.state.cancelled_ids.discard(turn_id)
        try:
            from adb_ui_agent import clear_phone_ui_cancel
            clear_phone_ui_cancel()
        except Exception:
            pass
        task = asyncio.create_task(agent.chat_audio(wav_bytes, session_id=req.session_id, locale=req.locale, turn_id=turn_id))
        app.state.active_tasks[turn_id] = task
        try:
            while not task.done():
                if turn_id in app.state.cancelled_ids:
                    task.cancel()
                    break
                await asyncio.sleep(0.1)
            result = await task
        except asyncio.CancelledError:
            return {"ok": False, "cancelled": True, "reply": "", "turn_id": turn_id, "target_agent": "pi_bro"}
        finally:
            app.state.active_tasks.pop(turn_id, None)
            app.state.cancelled_ids.discard(turn_id)

        if result.get("ok") and result.get("reply"):
            heard = (result.get("transcript") or "").strip() or "[voice utterance]"
            agent.state.upsert_turns([
                {
                    "turn_id": turn_id,
                    "session_id": req.session_id,
                    "source_agent": req.source_agent,
                    "target_agent": "pi_bro",
                    "role": "user",
                    "content": heard,
                },
                {
                    "turn_id": f"{turn_id}-reply",
                    "session_id": req.session_id,
                    "source_agent": "pi_bro",
                    "target_agent": req.source_agent,
                    "role": "assistant",
                    "content": result["reply"],
                },
            ])
            agent.memory_hub.record_turn(
                device="pi",
                user_text=heard,
                assistant_text=result["reply"],
                metadata={"session_id": req.session_id, "source_agent": req.source_agent, "turn_id": turn_id},
            )
        result["turn_id"] = turn_id
        result["target_agent"] = "pi_bro"
        return result

    @app.get("/memory/context")
    async def memory_context(
        device: str = "pi",
        query: str = "",
        limit: int = 16,
        _auth: None = Depends(_verify_token),
    ) -> dict[str, Any]:
        return agent.memory_hub.get_context(device=device, query=query, limit=limit)

    @app.post("/memory/turn")
    async def memory_turn(req: MemoryTurnRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return agent.memory_hub.record_turn(
            device=req.device,
            user_text=req.user_text,
            assistant_text=req.assistant_text,
            metadata=req.metadata,
        )

    @app.post("/skills/save")
    async def skills_save(req: SkillSaveRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return agent.memory_hub.save_skill(
            name=req.name,
            description=req.description,
            command=req.command,
            device=req.device,
            triggers=req.triggers,
        )

    @app.get("/skills/match")
    async def skills_match(query: str = "", limit: int = 5, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, "skills": agent.memory_hub.match_skills(query=query, limit=limit)}

    @app.post("/attachments/upload")
    async def upload_attachment(file: UploadFile = File(...), _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        import mimetypes
        import re
        from pathlib import Path
        raw_name = Path(file.filename or "attachment.bin").name or "attachment.bin"
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name)[:120]
        raw = await file.read()
        max_bytes = 25 * 1024 * 1024
        if len(raw) > max_bytes:
            raise HTTPException(status_code=413, detail="Attachment exceeds 25 MB limit")
        if not raw:
            raise HTTPException(status_code=400, detail="Empty attachment")
        att_id = uuid.uuid4().hex[:12]
        inbox_dir = Path("/home/tony/bro-pi/inbox")
        inbox_dir.mkdir(parents=True, exist_ok=True)
        dest = inbox_dir / f"{att_id}_{safe_name}"
        dest.write_bytes(raw)
        mime = (file.content_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream").strip()
        agent.bro_db.record_recent_artifact(
            artifact_id=att_id,
            device="phone",
            filename=safe_name,
            full_path=str(dest),
            local_pi_path=str(dest),
            mime=mime,
            file_id=att_id,
        )
        return {"ok": True, "attachment_id": att_id, "filename": safe_name, "mime": mime, "size_bytes": len(raw)}

    @app.post("/files/upload")
    async def upload_file(req: FileUploadRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        from pathlib import Path

        safe_name = Path(req.filename or "upload.bin").name or "upload.bin"
        try:
            raw = base64.b64decode(req.content_b64)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid base64 payload")
        dest_dir = Path.home() / "shared"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / safe_name
        dest.write_bytes(raw)
        drop_meta = save_to_dropzone(
            agent.config.files_dir,
            agent.bro_db,
            filename=safe_name,
            raw=raw,
            mime_type=req.mime_type,
            source_device=req.source_device,
        )
        agent.bro_db.record_recent_artifact(
            artifact_id=drop_meta["file_id"],
            device=req.source_device or "unknown",
            filename=safe_name,
            full_path=str(dest),
            local_pi_path=str(drop_meta.get("local_path") or dest),
            mime=req.mime_type,
            file_id=drop_meta["file_id"],
        )
        forwarded_pc: dict[str, Any] | None = None
        if req.action == "show_on_monitor":
            import httpx

            pc_url = (agent.bridge.resolve_pc_url() or agent.config.pc_agent_url or "").rstrip("/")
            if pc_url:
                try:
                    async with httpx.AsyncClient(timeout=8.0) as client:
                        r = await client.post(
                            f"{pc_url}/files/upload",
                            headers={"Authorization": f"Bearer {agent.config.pc_agent_token}"},
                            json={"filename": safe_name, "content_b64": req.content_b64, "action": "show_on_monitor"},
                        )
                        forwarded_pc = r.json() if r.status_code == 200 else {"ok": False, "status": r.status_code}
                except Exception as exc:
                    forwarded_pc = {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "file_id": drop_meta["file_id"],
            "download_url": drop_meta["download_url"],
            "path": str(dest),
            "storage_path": drop_meta["storage_path"],
            "bytes": len(raw),
            "pc_forward": forwarded_pc,
        }

    @app.get("/files/{file_id}")
    async def download_dropzone_file(file_id: str, _auth: None = Depends(_verify_token)) -> Response:
        from pathlib import Path

        meta = agent.bro_db.get_file(file_id)
        if not meta:
            raise HTTPException(status_code=404, detail="File not found")
        p = Path(meta["storage_path"])
        if not p.exists() or not p.is_file():
            raise HTTPException(status_code=404, detail="File missing on disk")
        return FileResponse(path=str(p), media_type=meta["mime_type"], filename=meta["filename"])

    @app.post("/chats/ingest")
    async def chats_ingest(body: dict[str, Any], _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        items = body.get("items") or ([body] if body.get("message_preview") else [])
        return agent.bro_db.ingest_chat_notifications(items)

    @app.get("/chats/journal")
    async def chats_journal(contact: str = "", query: str = "", limit: int = 15, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, "messages": agent.bro_db.query_chat_journal(contact=contact or None, query=query or None, limit=limit)}

    @app.post("/files/index/scan")
    async def files_index_scan(body: dict[str, Any], _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        agent._main_loop = asyncio.get_running_loop()
        dev = str(body.get("device") or "all").strip().lower()
        scope = str(body.get("scope") or "full").strip().lower()
        bkt = str(body.get("bucket") or "").strip().lower() or None
        results: dict[str, Any] = {}
        devs = ["pi", "pc", "phone"] if dev == "all" else [dev]
        for d in devs:
            results[d] = await agent._scan_device_files(d, scope=scope, bucket=bkt)
        return {"ok": True, "counts": agent.bro_db.get_file_index_counts(), "results": results}

    @app.get("/files/index/search")
    async def files_index_search(query: str = "", device: str = "", bucket: str = "", _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, "counts": agent.bro_db.get_file_index_counts(), "files": agent.bro_db.search_file_index(query=query, device=device or None, bucket=bucket or None)}

    @app.get("/brain/sync-bundle")
    async def brain_sync_bundle(_auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return agent.bro_db.build_sync_bundle(agent.brain)

    @app.post("/brain/sync-delta")
    async def brain_sync_delta(body: dict[str, Any], _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        res = agent.bro_db.merge_sync_delta(body, brain_store=agent.brain)
        await agent._broadcast_sync_bundle_updated()
        return res

    @app.get("/brain/manifest")
    async def brain_manifest(_auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, **agent.brain.get_manifest()}

    @app.get("/brain/file/{path:path}")
    async def brain_get_file(path: str, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        try:
            content = agent.brain.read_file(path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Brain file not found")
        return {"ok": True, "path": path, "content": content}

    @app.post("/brain/update")
    async def brain_update(req: BrainUpdateRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        try:
            res = agent.brain.write_file(req.path, req.content)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await agent.ws_hub.broadcast_brain_updated(res["path"], res["manifest"])
        agent.bro_db.add_log("pi", "INFO", "brain", f"Updated brain/{res['path']}")
        return res

    @app.post("/logs")
    async def post_log(req: LogPostRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        entry = agent.bro_db.add_log(
            device=req.device,
            level=req.level,
            component=req.component,
            message=req.message,
            session_id=req.session_id,
            job_id=req.job_id,
            details=req.details,
        )
        return {"ok": True, "log": entry}

    @app.get("/logs")
    async def get_logs(
        device: str = "",
        level: str = "",
        limit: int = 100,
        _auth: None = Depends(_verify_token),
    ) -> dict[str, Any]:
        return {"ok": True, "logs": agent.bro_db.query_logs(device=device, level=level, limit=limit)}

    @app.get("/pc/status")
    async def pc_lifecycle_status(_auth: None = Depends(_verify_token)) -> dict[str, Any]:
        online = await agent.pc_lifecycle.probe_health()
        return {"ok": True, "online": online, "pc_state": agent.pc_lifecycle.state.value}

    @app.post("/jobs/pc")
    async def dispatch_pc_job(req: PCJobRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        if not req.command.strip():
            raise HTTPException(status_code=400, detail="Empty command")
        return await agent.pc_lifecycle.dispatch_job(req.command.strip(), session_id=req.session_id)

    @app.get("/jobs")
    async def list_jobs(limit: int = 20, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, "jobs": agent.bro_db.list_recent_jobs(limit=limit)}

    @app.post("/plans")
    async def create_plan(req: PlanCreateRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        plan = agent.bro_db.add_plan(
            title=req.title,
            event_time=req.event_time,
            source=req.source,
            details=req.details,
        )
        if plan.get("status") == "conflict":
            await agent.ws_hub.send_to("phone", {"type": "plan_conflict", "plan": plan})
        return {"ok": True, "plan": plan}

    @app.get("/plans")
    async def get_plans(limit: int = 50, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, "plans": agent.bro_db.list_plans(limit=limit)}

    @app.get("/sessions")
    async def get_sessions(limit: int = 40, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, "sessions": agent.bro_db.list_sessions(limit=limit)}

    @app.post("/sessions/{session_id}/rename")
    async def rename_session_route(session_id: str, request: Request, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        body = await request.json()
        return agent.bro_db.rename_session(
            session_id=session_id,
            title=str(body.get("title") or ""),
            category=str(body.get("category") or ""),
        )

    @app.get("/today-glance")
    async def today_glance_route(_auth: None = Depends(_verify_token)) -> dict[str, Any]:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
        day_str = now_ist.strftime("%Y-%m-%d")
        try:
            ag = agent.bro_db.get_agenda(day="today", agenda_only=True)
            today_plans = list(ag.get("plans") or [])
            next_title = str(today_plans[0].get("title") or "")[:36] if today_plans else "No events"
        except Exception:
            today_plans, next_title = [], "No events"
        try:
            spend = agent.bro_db.get_spend_summary("today")
            spend_inr = round(float(spend.get("total_spend") or spend.get("total_inr") or spend.get("total") or 0.0), 0)
        except Exception:
            spend_inr = 0.0
        try:
            h = agent.bro_db.get_health_day(day_str) or {}
            steps = int(h.get("steps") or 0)
            sleep_m = int(h.get("sleep_minutes") or 0)
        except Exception:
            steps, sleep_m = 0, 0
        try:
            fc = agent.bro_db.get_file_index_counts()
            files_total = sum(int(v or 0) for v in (fc.values() if isinstance(fc, dict) else []))
        except Exception:
            files_total = 0
        return {
            "ok": True,
            "day": day_str,
            "agenda_count": len(today_plans),
            "next_event": next_title,
            "spend_today_inr": spend_inr,
            "steps": steps,
            "sleep_minutes": sleep_m,
            "files_indexed": files_total,
        }

    @app.get("/batches")
    async def list_batches_route(limit: int = 10, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        rows = agent.bro_db.list_batch_jobs(limit=limit)
        detailed = []
        for r in rows:
            if r.get("status") == "running":
                full = agent.bro_db.get_batch_job(r["batch_id"])
                if full:
                    r = {
                        **r,
                        "summary": full.get("summary", ""),
                        "items": [
                            {"seq": i["seq"], "title": i["title"], "status": i["status"], "error": i["error"]}
                            for i in (full.get("items") or [])
                        ],
                    }
            detailed.append(r)
        return {"ok": True, "batches": detailed}

    @app.post("/batches/{batch_id}/stop")
    async def stop_batch_route(batch_id: str, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        job = agent.bro_db.stop_batch_job(batch_id)
        if not job:
            raise HTTPException(status_code=404, detail="Batch job not found")
        pid = int(job.get("pid") or 0)
        if pid > 0:
            try:
                import signal as _sig
                os.kill(pid, _sig.SIGTERM)
            except Exception:
                pass
        return {"ok": True, "batch_id": batch_id, "status": "stopped"}

    @app.delete("/sessions/{session_id}")
    async def delete_session_route(session_id: str, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return agent.bro_db.delete_session(session_id)

    @app.post("/plans/from-notification")
    async def plan_from_notification(req: PlanNotificationRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        from datetime import datetime, timezone

        _pkg = (req.package_name or "").strip().lower()
        if any(k in _pkg for k in ("outlook", "teams", "microsoft.office")):
            return {"ok": True, "skipped": True, "reason": "outlook/teams notifications are not added to agenda/reminders"}

        ev_time = datetime.fromtimestamp(req.posted_at_ms / 1000.0, tz=timezone.utc).isoformat() if req.posted_at_ms > 0 else datetime.now(timezone.utc).isoformat()
        plan = agent.bro_db.add_plan(
            title=req.title.strip() or "Notification Event",
            event_time=ev_time,
            source=req.package_name or "notification",
            details={"text": req.text},
        )
        await agent.ws_hub.send_to("phone", {"type": "plan_reminder", "plan": plan})
        return {"ok": True, "plan": plan}

    @app.post("/finance/transaction")
    async def finance_record_transaction(body: dict[str, Any], _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        try:
            amount = float(body.get("amount") or 0.0)
        except Exception:
            amount = 0.0
        if amount <= 0:
            raise HTTPException(status_code=400, detail="invalid amount")
        merchant = str(body.get("merchant") or "").strip()
        raw_snippet = str(body.get("raw_snippet") or "").strip()
        direction = str(body.get("direction") or "debit").strip().lower()
        cat = str(body.get("category") or "").strip()
        if not cat:
            cat = agent.bro_db.classify_transaction(merchant, raw_snippet, direction)
            if cat == "Other" and merchant and agent.client is not None:
                try:
                    from google.genai import types as _gtypes
                    cls_resp = await asyncio.to_thread(
                        agent.client.models.generate_content,
                        model=agent.config.gemini_model,
                        contents=(
                            "Classify this Indian payment into EXACTLY ONE of: "
                            "Food & Dining, Groceries, Transport & Fuel, Bills & Utilities, "
                            "Shopping, Entertainment, Health, Transfers / P2P, Salary & Income, Other. "
                            f"Reply with only the category name. Direction={direction}, Merchant={merchant}, Text={raw_snippet[:120]}"
                        ),
                        config=_gtypes.GenerateContentConfig(temperature=0.0, max_output_tokens=16),
                    )
                    cand = (cls_resp.text or "").strip()
                    allowed = {
                        "Food & Dining", "Groceries", "Transport & Fuel", "Bills & Utilities",
                        "Shopping", "Entertainment", "Health", "Transfers / P2P", "Salary & Income", "Other",
                    }
                    if cand in allowed:
                        cat = cand
                except Exception:
                    pass
        tx, is_new = agent.bro_db.record_transaction(
            direction=direction,
            amount=amount,
            merchant=merchant,
            category=cat,
            payment_method=str(body.get("payment_method") or "UPI"),
            upi_ref=str(body.get("upi_ref") or ""),
            account_last4=str(body.get("account_last4") or ""),
            source_app=str(body.get("source_app") or ""),
            raw_snippet=raw_snippet,
            timestamp=str(body.get("timestamp") or ""),
            currency=str(body.get("currency") or "INR"),
        )
        if is_new:
            await agent.ws_hub.send_to("phone", {"type": "tx_recorded", "transaction": tx})
            await agent._broadcast_sync_bundle_updated()
        return {"ok": True, "deduplicated": not is_new, "transaction": tx}

    @app.get("/finance/summary")
    async def finance_summary(month: str = "", period: str = "month", _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        _res = agent.bro_db.get_spend_summary(period=period, month=month or None)
        try:
            _lp = "today" if str(period).strip().lower() == "today" else "month"
            _lc = agent.state.get_llm_cost_brief(period=_lp)
            _res["llm_cost"] = _lc
            _res["total_spend_with_llm"] = round(float(_res.get("total_spend") or 0.0) + float(_lc.get("total_inr") or 0.0), 2)
        except Exception:
            pass
        return _res

    @app.post("/finance/recategorize")
    async def finance_recategorize(body: dict[str, Any], _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        res = agent.bro_db.recategorize_transaction(
            category=str(body.get("category") or "Other"),
            tx_id=(str(body.get("tx_id") or "").strip() or None),
            merchant=(str(body.get("merchant") or "").strip() or None),
        )
        return res

    @app.post("/plans/{plan_id}/confirm")
    async def confirm_plan(plan_id: str, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        ok = agent.bro_db.update_plan_status(plan_id, "confirmed")
        if not ok:
            raise HTTPException(status_code=404, detail="Plan not found")
        return {"ok": True, "plan_id": plan_id, "status": "confirmed"}

    @app.websocket("/ws/{device}")
    async def device_ws(websocket: WebSocket, device: str, token: str = "") -> None:
        expected = agent.config.pc_agent_token
        auth_hdr = websocket.headers.get("authorization", "")
        provided = token.strip() or (
            auth_hdr[len("Bearer ") :].strip() if auth_hdr.startswith("Bearer ") else ""
        )
        if not expected or not secrets.compare_digest(provided, expected):
            await websocket.close(code=4401)
            return

        await agent.ws_hub.connect(device, websocket)
        await agent.ws_hub.send_to(
            device,
            {
                "type": "hello",
                "device": device,
                "pc_state": agent.pc_lifecycle.state.value,
                "brain_version": agent.brain.get_manifest().get("version", ""),
            },
        )
        if device == "phone":
            for pending in agent.bro_db.pop_pending_phone_alerts():
                try:
                    await websocket.send_text(json.dumps(pending, ensure_ascii=False))
                except Exception:
                    agent.bro_db.enqueue_phone_alert(pending)
                    break
        if device == "pc":
            nv_k, nv_m = agent.bro_db.get_nvidia_config()
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "config_sync",
                        "llm_provider": agent.bro_db.get_llm_provider(),
                        "gemini_api_key": agent.config.gemini_api_key,
                        "deepseek_api_key": os.getenv("DEEPSEEK_API_KEY", "").strip(),
                        "nvidia_api_key": nv_k,
                        "nvidia_model": nv_m,
                    }
                )
            )

        async def _heartbeat() -> None:
            while True:
                await asyncio.sleep(120)
                await websocket.send_text(json.dumps({"type": "ping"}))

        hb_task = asyncio.create_task(_heartbeat())
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    frame = json.loads(raw)
                except Exception:
                    continue
                ftype = str(frame.get("type") or "").lower()
                if ftype in ("device_hello", "pc_capabilities") and device == "pc":
                    agent.device_registry.update_pc_capabilities(frame)
                    continue
                if ftype == "set_model":
                    prov = agent.bro_db.set_llm_provider(str(frame.get("llm_provider") or "gemini"))
                    nv_key = str(frame.get("nvidia_api_key") or "").strip()
                    nv_mod = str(frame.get("nvidia_model") or "").strip()
                    if nv_key or nv_mod:
                        agent.bro_db.set_nvidia_config(api_key=nv_key, model=nv_mod)
                    agent.bro_db.add_log("pi", "INFO", "config", f"WS switched llm_provider to {prov}")
                    nv_k, nv_m = agent.bro_db.get_nvidia_config()
                    try:
                        await agent.ws_hub.send_to(
                            "pc",
                            {
                                "type": "config_sync",
                                "llm_provider": prov,
                                "gemini_api_key": agent.config.gemini_api_key,
                                "deepseek_api_key": os.getenv("DEEPSEEK_API_KEY", "").strip(),
                                "nvidia_api_key": nv_k,
                                "nvidia_model": nv_m,
                            },
                        )
                    except Exception:
                        pass
                    continue
                if ftype == "phone_step_ack":
                    agent.orchestrator_v2.resolve_phone_step_ack(frame)
                    continue
                if ftype == "step_event" and device == "pc":
                    await agent.ws_hub.send_to("phone", frame)
                    continue
                if ftype == "scan_files_result":
                    req_id = str(frame.get("request_id") or "")
                    fut = agent._pending_file_scans.get(req_id)
                    if fut is not None and not fut.done():
                        fut.set_result(frame.get("files") or [])
                    elif frame.get("files"):
                        agent.bro_db.upsert_file_index("phone", frame.get("files") or [])
                    continue
                if ftype == "chat_notif_batch":
                    agent.bro_db.ingest_chat_notifications(frame.get("items") or [])
                    continue
                if ftype == "network_info_result":
                    req_id = str(frame.get("request_id") or "")
                    fut = agent._pending_network_info.get(req_id)
                    if fut is not None and not fut.done():
                        fut.set_result(frame.get("data") or {})
                    continue
                if ftype in ("ping", "pong"):
                    if ftype == "ping":
                        await websocket.send_text(json.dumps({"type": "pong"}))
                    continue
                if ftype in ("chat", "command"):
                    session_id = str(frame.get("session_id") or "default")
                    job_id = str(frame.get("job_id") or frame.get("turn_id") or uuid.uuid4().hex[:10])
                    cap = str(frame.get("capability") or "pi.chat").lower()
                    msg = str(frame.get("message") or frame.get("command") or "").strip()
                    att_ids = frame.get("attachment_ids") or []
                    if not msg and not att_ids:
                        continue
                    if not msg and att_ids:
                        msg = "Analyze the attached file(s)."
                    await agent.ws_hub.emit_step(device, session_id, job_id, "running", f"Routing {cap}", msg[:120])
                    if cap.startswith("pc."):
                        res = await agent.pc_lifecycle.dispatch_job(msg, session_id=session_id)
                        await agent.ws_hub.send_to(device, {"type": "job_result", "job_id": job_id, "session_id": session_id, **res})
                    elif cap.startswith("phone."):
                        forwarded = await agent.ws_hub.send_to("phone", {"type": "command", "job_id": job_id, "session_id": session_id, "capability": cap, "message": msg})
                        await agent.ws_hub.emit_step(device, session_id, job_id, "completed" if forwarded else "queued", "Dispatched to phone", f"recipients={forwarded}")
                    else:
                        res = await agent.chat(msg, session_id=session_id, turn_id=job_id, attachment_ids=att_ids or None)
                        await agent.ws_hub.emit_step(device, session_id, job_id, "completed", "Pi finished", str(res.get("reply", ""))[:140])
                        await agent.ws_hub.send_to(device, {"type": "chat_result", "turn_id": job_id, "session_id": session_id, **res})
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.debug("[WS %s] error: %s", device, exc)
        finally:
            hb_task.cancel()
            await agent.ws_hub.disconnect(device, websocket)

    @app.post("/wake-pc")
    async def wake_pc(_auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return send_wol_magic_packet(agent.config.pc_mac_address)

    @app.get("/agy/projects")
    async def agy_projects(_auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return await asyncio.to_thread(agent.bridge.list_agy_projects)

    @app.get("/agy/jobs")
    async def agy_jobs(limit: int = 20, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        return {"ok": True, "jobs": agent.bro_db.list_agy_jobs(limit=limit)}

    @app.post("/agy/start")
    async def agy_start(request: Request, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        body = await request.json()
        project_name = str(body.get("project_name") or "").strip()
        repo_path = str(body.get("repo_path") or "").strip()
        prompt = str(body.get("prompt") or "").strip()
        session_id = str(body.get("session_id") or "default").strip() or "default"
        if not repo_path or not prompt:
            raise HTTPException(status_code=400, detail="repo_path and prompt are required")
        if not project_name:
            project_name = Path(repo_path).name

        conv_id = agent.bro_db.get_agy_project_conversation(project_name)
        recent = agent.bro_db.get_session_messages(session_id, limit=4)
        if recent and not conv_id:
            ctx_lines = [
                f"{m.get('role', 'user')}: {str(m.get('content', ''))[:300]}"
                for m in recent
                if str(m.get("content", "")).strip()
            ]
            final_prompt = (
                "Recent B.R.O. chat context:\n" + "\n".join(ctx_lines) + f"\n\nTask:\n{prompt}"
                if ctx_lines
                else prompt
            )
        else:
            final_prompt = prompt

        res = await asyncio.to_thread(agent.bridge.start_agy_job, repo_path, final_prompt, conv_id)
        if not res.get("ok"):
            return res
        job_id = str(res["job_id"])
        job = agent.bro_db.create_agy_job(
            job_id=job_id,
            project_name=project_name,
            repo_path=repo_path,
            prompt=prompt,
            session_id=session_id,
            conversation_id=conv_id,
        )
        agent.bro_db.add_message(session_id, "user", f"[AGY:{project_name}] {prompt}")
        await agent.ws_hub.broadcast_agy_job_update(job)
        return {"ok": True, "job": job}

    @app.post("/agy/stop/{job_id}")
    async def agy_stop(job_id: str, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        res = await asyncio.to_thread(agent.bridge.stop_agy_job, job_id)
        updated = agent.bro_db.update_agy_job(job_id, status="stopped", completed=True)
        if updated:
            await agent.ws_hub.broadcast_agy_job_update(updated)
        return res

    @app.post("/sync/turns")
    async def sync_turns(req: SyncTurnsRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        merged = agent.state.upsert_turns(req.turns)
        bro_merged = 0
        for t in req.turns:
            tid = str(t.get("turn_id") or "").strip()
            sid = str(t.get("session_id") or "default").strip() or "default"
            role = str(t.get("role") or "user").strip() or "user"
            content = str(t.get("content") or "").strip()
            if not content:
                continue
            if tid:
                with agent.bro_db._lock:
                    exists = agent.bro_db._conn.execute(
                        "SELECT 1 FROM messages WHERE turn_id = ? LIMIT 1",
                        (tid,),
                    ).fetchone()
                if exists:
                    continue
            agent.bro_db.add_message(
                session_id=sid,
                role=role,
                content=content,
                turn_id=tid or None,
                source_agent=str(t.get("source_agent") or "phone_s24"),
                target_agent=str(t.get("target_agent") or "pi_bro"),
            )
            bro_merged += 1
        return {"ok": True, "turns_merged": merged, "bro_messages_merged": bro_merged}

    @app.get("/context/recent")
    async def context_recent(
        session_id: str | None = None,
        limit: int = 20,
        _auth: None = Depends(_verify_token),
    ) -> dict[str, Any]:
        turns = agent.state.get_recent_turns(session_id=session_id, limit=limit)
        return {"ok": True, "session_id": session_id or "", "turns": turns}

    @app.post("/sync/checkin")
    async def sync_checkin(_auth: None = Depends(_verify_token)) -> dict[str, Any]:
        tasks = agent.state.pop_pending_pc_tasks()
        return {"ok": True, "pending_tasks": tasks}

    @app.post("/sync/state")
    async def sync_state(req: SyncStateRequest, _auth: None = Depends(_verify_token)) -> dict[str, Any]:
        for m in req.memories:
            agent.state.upsert_memory(
                m["key"],
                m["value"],
                updated_at=m.get("updated_at"),
                category=m.get("category", "fact"),
                source_agent=m.get("source_agent", ""),
            )
        for u in req.usage:
            agent.state.record_usage(
                str(u.get("model", agent.config.gemini_model)),
                int(u.get("input_tokens", 0)),
                int(u.get("output_tokens", 0)),
                source=str(u.get("source", "pc_sync")),
            )
        return {"ok": True, "memories_merged": len(req.memories), "usage_merged": len(req.usage)}

    @app.post("/internal/batch_notify")
    async def internal_batch_notify(request: Request) -> dict[str, Any]:
        client_host = (request.client.host if request.client else "") or ""
        if client_host not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(status_code=403, detail="Localhost only")
        body = await request.json()
        batch_id = str(body.get("batch_id") or "")
        sid = str(body.get("session_id") or "default")
        title = str(body.get("title") or batch_id or "Batch Job")
        ok = bool(body.get("ok", True))
        summary = str(body.get("summary") or f"Batch job {title} finished.")
        try:
            agent.bro_db.add_message(
                sid,
                "assistant",
                summary,
                turn_id=batch_id or None,
                source_agent="pi_bro",
                target_agent="phone_s24",
            )
        except Exception as exc:
            logger.warning("batch_notify add_message failed: %s", exc)
        await agent.ws_hub.emit_step(
            "phone",
            sid,
            batch_id or "batch",
            "completed" if ok else "error",
            f"Batch {'done' if ok else 'finished with errors'}: {title[:60]}",
            summary[:160],
        )
        alert_payload = {
            "type": "watch_job_alert",
            "job_id": batch_id,
            "session_id": sid,
            "title": f"Batch Job {'Completed' if ok else 'Needs Attention'}",
            "message": summary[:300],
            "speak": True,
        }
        sent_alert = await agent.ws_hub.send_to("phone", alert_payload)
        if sent_alert == 0:
            agent.bro_db.enqueue_phone_alert(alert_payload)
        await agent.ws_hub.send_to(
            "phone",
            {
                "type": "chat_result",
                "turn_id": batch_id,
                "session_id": sid,
                "ok": ok,
                "reply": summary,
            },
        )
        return {"ok": True, "batch_id": batch_id, "delivered": sent_alert > 0}

    @app.websocket("/live/ws")
    async def live_ws(
        websocket: WebSocket,
        token: str = "",
        session_id: str = "default",
        mode: str = "",
        sensitivity: str = "HIGH",
    ) -> None:
        expected = agent.config.pc_agent_token
        auth_hdr = websocket.headers.get("authorization", "")
        provided = token.strip() or (
            auth_hdr[len("Bearer ") :].strip() if auth_hdr.startswith("Bearer ") else ""
        )
        if not expected or not secrets.compare_digest(provided, expected):
            await websocket.close(code=4401)
            return

        await websocket.accept()
        live_model = getattr(agent.config, "gemini_live_model", "gemini-3.8-live") or "gemini-3.8-live"
        switch_requested = asyncio.Event()

        def switch_to_default_mode(reason: str = "user_requested") -> dict[str, Any]:
            """Switch back from Gemini Live mode to Default Mode (gemini-3.5-flash-lite + local TTS)."""
            switch_requested.set()
            return {"ok": True, "mode": "default", "reason": reason}

        is_bro_live = mode.strip().lower() == "bro_live"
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
                if sensitivity.strip().upper() == "LOW"
                else types.StartSensitivity.START_SENSITIVITY_HIGH
            )
            realtime_cfg = types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=sens,
                    prefix_padding_ms=150,
                    silence_duration_ms=500,
                )
            )

        tools_list = [*agent._get_tools(), switch_to_default_mode]
        tool_map = {fn.__name__: fn for fn in tools_list}
        live_cfg = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            system_instruction=(
                agent._build_system_instruction()
                + vocab_hint
                + "\n\n[Runtime Self-Discovery & Honest Errors]\n"
                "You can inspect your own live SQLite tables, schemas, latest rows, scripts, and systemd services/timers anytime via `inspect_bro_system(target)` and query any table with `query_bro_db(sql)`. "
                "Do not guess or claim a capability is missing before checking `inspect_bro_system`. "
                "If a tool fails or a service has stale/no data, state the exact reason and last recorded timestamp from the tool output—never give a vague 'technical difficulty' apology."
                + "\n\n[Gemini Live Mode Active]\n"
                "If the user says 'go to default mode', 'switch to default mode', 'bye', 'bye bye', 'goodbye', or 'see you later', "
                "immediately call switch_to_default_mode()."
            ),
            tools=tools_list,
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            realtime_input_config=realtime_cfg,
        )
        default_mode_re = re.compile(
            r"\b(go to|switch to|back to)\s+default\s+mode\b|\b(bye(\s+bye)?|goodbye|see\s+you\s+later)\b",
            re.IGNORECASE,
        )

        try:
            live_client = genai.Client(
                api_key=agent.config.gemini_api_key,
                http_options={"api_version": "v1beta"},
            )
            async with live_client.aio.live.connect(model=live_model, config=live_cfg) as live_session:
                await websocket.send_text(json.dumps({"type": "ready", "model": live_model}))

                # --- Offline voiceprint gate (speaker verification) ---
                vp_enabled = False
                vp_ref = None
                vp_threshold = 0.75
                try:
                    import voiceprint as _vp
                    vp_ref = _vp.load_embedding()
                    vp_threshold = float(getattr(_vp, "THRESHOLD", 0.75))
                    vp_enabled = vp_ref is not None
                except Exception as _e:
                    agent.bro_db.add_log(
                        device="pi", session_id=session_id, level="WARN",
                        component="voiceprint",
                        message=f"voiceprint init failed: {_e}", details={},
                    )
                vp_gate_open = not vp_enabled
                vp_buf = bytearray()
                vp_need_bytes = 16000 * 2 * 3  # 3s of 16k mono int16 PCM
                if vp_enabled:
                    agent.bro_db.add_log(
                        device="pi", session_id=session_id, level="INFO",
                        component="voiceprint",
                        message="voiceprint gate armed (3s verify, threshold=%.2f)" % vp_threshold,
                        details={"threshold": vp_threshold},
                    )

                async def _ws_to_gemini() -> None:
                    nonlocal vp_gate_open
                    while not switch_requested.is_set():
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        raw_bytes = msg.get("bytes")
                        if raw_bytes:
                            if not vp_gate_open:
                                vp_buf.extend(raw_bytes)
                                if len(vp_buf) < vp_need_bytes:
                                    continue
                                score = 0.0
                                try:
                                    import numpy as _np
                                    import voiceprint as _vp
                                    pcm = _np.frombuffer(
                                        bytes(vp_buf[:vp_need_bytes]), dtype=_np.int16
                                    ).astype(_np.float32) / 32768.0
                                    emb = await asyncio.to_thread(_vp.embed_wav, pcm)
                                    score = _vp.cosine(vp_ref, emb)
                                except Exception as _e:
                                    agent.bro_db.add_log(
                                        device="pi", session_id=session_id, level="ERROR",
                                        component="voiceprint",
                                        message=f"verify error: {_e}", details={},
                                    )
                                if score >= vp_threshold:
                                    vp_gate_open = True
                                    agent.bro_db.add_log(
                                        device="pi", session_id=session_id, level="INFO",
                                        component="voiceprint",
                                        message=f"speaker verified score={score:.3f}",
                                        details={"score": round(score, 3)},
                                    )
                                    try:
                                        await websocket.send_text(json.dumps(
                                            {"type": "speaker_verified", "score": round(score, 3)}
                                        ))
                                    except Exception:
                                        pass
                                    await live_session.send_realtime_input(
                                        audio=types.Blob(data=bytes(vp_buf), mime_type="audio/pcm;rate=16000")
                                    )
                                    vp_buf.clear()
                                else:
                                    agent.bro_db.add_log(
                                        device="pi", session_id=session_id, level="WARN",
                                        component="voiceprint",
                                        message=f"Rejected speaker score={score:.3f}",
                                        details={"score": round(score, 3)},
                                    )
                                    try:
                                        await websocket.send_text(json.dumps(
                                            {"type": "speaker_rejected", "score": round(score, 3)}
                                        ))
                                    except Exception:
                                        pass
                                    vp_buf.clear()
                                continue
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
                                    joined = "".join(user_buf)
                                    if default_mode_re.search(joined):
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
                                    ok_flag = bool(res.get("ok", True)) if isinstance(res, dict) else True
                                    agent.bro_db.add_log(
                                        device="pi",
                                        session_id=session_id,
                                        level="INFO" if ok_flag else "ERROR",
                                        component="live_tool",
                                        message=f"{fn_name}({json.dumps(fn_args, default=str)[:120]}) -> ok={ok_flag}",
                                        details={"error": res.get("error", "")} if isinstance(res, dict) and not ok_flag else {},
                                    )
                                    fn_responses.append(
                                        types.FunctionResponse(
                                            id=fc.id,
                                            name=fn_name,
                                            response={"result": res},
                                        )
                                    )
                                await live_session.send_tool_response(function_responses=fn_responses)
                                if switch_requested.is_set():
                                    await websocket.send_text(
                                        json.dumps({"type": "mode_switch", "mode": "default"})
                                    )
                                    return

                t1 = asyncio.create_task(_ws_to_gemini())
                t2 = asyncio.create_task(_gemini_to_ws())
                done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            try:
                await websocket.send_text(json.dumps({"type": "error", "error": str(exc)}))
            except Exception:
                pass
        finally:
            try:
                await websocket.close()
            except Exception:
                pass

    return app


def main() -> None:
    cfg = get_config()
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.pi_host, port=cfg.pi_port)


if __name__ == "__main__":
    main()
