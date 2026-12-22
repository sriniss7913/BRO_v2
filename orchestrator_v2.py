"""Phase 1: Live Device Capability Registry & Strict Two-Phase Plan-First Orchestrator."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from google.genai import types
from deepseek_client import DeepSeekClient, DeepSeekConfigError, NvidiaNimClient, build_user_multimodal_content
from document_reader import extract_file_for_llm
from adb_ui_agent import ensure_adb_connected, get_adb_target, run_adb_xml_loop, run_adb_vision_loop

import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
try:
    from failure_to_skill import (
        record_failure as _fts_record_failure,
        record_fix as _fts_record_fix,
        build_playbook_block as _fts_playbook_block,
        render_skill_md as _fts_render_skill_md,
    )
except Exception:  # pragma: no cover
    _fts_record_failure = None  # type: ignore
    _fts_record_fix = None  # type: ignore
    _fts_playbook_block = None  # type: ignore
    _fts_render_skill_md = None  # type: ignore

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


class DeviceRegistry:
    """Real-time capability registry for phone_s24, pi_bro, and pc_worker."""

    def __init__(self, ws_hub: Any, pc_lifecycle: Any, config: Any = None, bro_db: Any = None) -> None:
        self.ws_hub = ws_hub
        self.pc_lifecycle = pc_lifecycle
        self.config = config
        self.bro_db = bro_db
        self.pc_session_type: str = "unknown"
        self.pc_apps: list[str] = []
        self.pc_projects: list[str] = []
        self.pc_device_manifest: dict[str, Any] = {}
        self.pc_last_hello_ts: float = 0.0

    def update_pc_capabilities(self, payload: dict[str, Any]) -> None:
        st = str(payload.get("session_type") or "").strip()
        if st:
            self.pc_session_type = st
        apps = payload.get("apps")
        if isinstance(apps, list):
            self.pc_apps = [str(a) for a in apps[:80]]
        projs = payload.get("projects")
        if isinstance(projs, list):
            self.pc_projects = [str(p) for p in projs[:30]]
        dm = payload.get("device_manifest")
        if isinstance(dm, dict):
            self.pc_device_manifest = dm
        self.pc_last_hello_ts = time.time()
        logger.info(
            "[Registry] PC capabilities updated: session_type=%s apps=%d projects=%d",
            self.pc_session_type,
            len(self.pc_apps),
            len(self.pc_projects),
        )

    def snapshot(self, active_provider: str | None = None) -> dict[str, Any]:
        conns = self.ws_hub.connected_devices()
        phone_online = conns.get("phone", 0) > 0
        pc_ws_online = conns.get("pc", 0) > 0
        pc_state = getattr(getattr(self.pc_lifecycle, "state", None), "value", "UNKNOWN")
        prov = (active_provider or (self.bro_db.get_llm_provider() if self.bro_db else "gemini") or "gemini").strip().lower()
        if prov == "on_device":
            prov = "gemini"
        gemini_model = getattr(self.config, "gemini_model", "gemini-3.5-flash-lite") if self.config else "gemini-3.5-flash-lite"
        pc_paths = self.pc_device_manifest.get("paths") if isinstance(self.pc_device_manifest.get("paths"), dict) else {}
        pc_max_steps = int(self.pc_device_manifest.get("max_tool_steps") or 12)
        merged_paths = {
            "pi_bro_repo": "/home/tony/bro-pi",
            "pc_worker_repo": pc_paths.get("pc_worker_repo", "F:\\BRO\\jarvis-pc"),
            "pc_downloads": pc_paths.get("Downloads", "C:\\Users\\srini\\Downloads"),
            "pc_desktop": pc_paths.get("Desktop", "C:\\Users\\srini\\Desktop"),
            "pc_shared_files": pc_paths.get("shared_files", "F:\\BRO\\shared_files"),
            "android_repo": "F:\\BRO\\bro-android-repo",
            "phone_downloads": "/sdcard/Download",
            "phone_drop_dir": "/sdcard/Download/BRO",
        }
        runtime_config = {
            "active_llm_provider": prov,
            "active_model_id": (
                "deepseek-4-1-flash-1214" if prov == "deepseek"
                else (self.bro_db.get_nvidia_config()[1] if prov in ("nvidia", "nimotron") and self.bro_db else "meta/llama-3.3-70b-instruct")
                if prov in ("nvidia", "nimotron") else gemini_model
            ),
            "active_endpoint": (
                "https://inference.verda.com/v1" if prov == "deepseek"
                else "https://integrate.api.nvidia.com/v1" if prov in ("nvidia", "nimotron")
                else "https://generativelanguage.googleapis.com"
            ),
            "supports_vision": True,
            "pi_max_tool_steps": 25,
            "pc_max_tool_steps": pc_max_steps,
            "known_paths": merged_paths,
        }
        return {
            "runtime_config": runtime_config,
            "phone_s24": {
                "online": phone_online,
                "capabilities": [
                    "read_notifications",
                    "whatsapp_ui_read_reply",
                    "accessibility_app_control",
                    "tailscale_check_open",
                    "local_gallery",
                    "mic_audio_whisper",
                ],
            },
            "pi_bro": {
                "online": True,
                "capabilities": [
                    "ups_servo_control",
                    "reminders_and_watch_jobs",
                    "finance_db",
                    "passive_whatsapp_journal",
                    "cached_file_index",
                    "pdf_ocr",
                    "memory_rules_update",
                    "get_agenda",
                    "web_search",
                    "push_file_to_phone",
                    "run_pi_command",
                    "read_document",
                    "analyze_image",
                    "list_phone_files",
                ],
            },
            "pc_worker": {
                "online": pc_ws_online or pc_state in ("READY", "BUSY"),
                "pc_state": pc_state,
                "session_type": self.pc_session_type,
                "device_manifest": self.pc_device_manifest,
                "capabilities": [
                    "launch_desktop_apps",
                    "pc_screenshots",
                    "pc_file_ops",
                    "shutdown_pc",
                    "read_document",
                ],
                "discovered_apps": self.pc_apps[:40],
                "discovered_projects": self.pc_projects[:20],
            },
        }


class PlanFirstOrchestrator:
    """Two-phase planner + strict per-device dispatcher with single-flight locking."""

    def __init__(self, agent: Any, registry: DeviceRegistry) -> None:
        self.agent = agent
        self.registry = registry
        if getattr(self.registry, "config", None) is None:
            self.registry.config = getattr(agent, "config", None)
        if getattr(self.registry, "bro_db", None) is None:
            self.registry.bro_db = getattr(agent, "bro_db", None)
        self.deepseek = DeepSeekClient()
        self._device_locks: dict[str, asyncio.Lock] = {
            "phone_s24": asyncio.Lock(),
            "pi_bro": asyncio.Lock(),
            "pc_worker": asyncio.Lock(),
        }
        self._ups_last_run_ts: float = 0.0
        self._device_lock_since: dict[str, float] = {}
        self._pending_phone_steps: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._active_provider: str = "gemini"
        self._turn_doc_images: dict[str, list[dict[str, str]]] = {}
        self._is_watch_followup_turn: dict[str, bool] = {}

    def resolve_phone_step_ack(self, frame: dict[str, Any]) -> bool:
        req_id = str(frame.get("request_id") or "").strip()
        fut = self._pending_phone_steps.get(req_id)
        if fut is not None and not fut.done():
            fut.set_result({
                "status": str(frame.get("status") or "ok"),
                "data": frame.get("data"),
                "error_code": frame.get("error_code"),
                "completed": bool(frame.get("completed", frame.get("status") == "ok")),
                "last_package": str(frame.get("last_package") or ""),
                "last_node_count": int(frame.get("last_node_count") or 0),
                "needs_vision_fallback": bool(frame.get("needs_vision_fallback", False)),
                "failed_action": str(frame.get("failed_action") or ""),
            })
            return True
        return False

    @staticmethod
    def _err(
        error_type: str,
        detail: str,
        *,
        http_status: int | None = None,
        retryable: bool = False,
        hint: str = "",
        error_code: str | None = None,
    ) -> dict[str, Any]:
        return {
            "status": "error",
            "ok": False,
            "error_type": error_type,
            "http_status": http_status,
            "retryable": retryable,
            "detail": detail,
            "hint": hint,
            "error_code": error_code or error_type.lower(),
            "data": detail,
        }

    async def _pc_http(self, method: str, path: str, json_body: dict[str, Any] | None = None, timeout: float = 30.0, device: str | None = None) -> dict[str, Any]:
        pc_url = ""
        try:
            pc_url = await asyncio.to_thread(self.agent.bridge.resolve_pc_url, device)
        except Exception:
            pc_url = ""
        if not pc_url:
            pc_url = (self.agent.config.pc_agent_url or "").rstrip("/")
        tok = (self.agent.config.pc_agent_token or "").strip()
        if not pc_url or not tok:
            return self._err("DEVICE_OFFLINE", "PC URL or Bearer token missing.", retryable=False, hint="Configure PC_AGENT_URL and PC_AGENT_TOKEN.")
        headers = {"Authorization": f"Bearer {tok}"}
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                if method.upper() == "GET":
                    r = await client.get(f"{pc_url}{path}", headers=headers)
                else:
                    r = await client.post(f"{pc_url}{path}", headers=headers, json=json_body or {})
                if r.status_code == 401:
                    return self._err("CONTRACT_ERROR", "PC returned HTTP 401 Unauthorized.", http_status=401, retryable=False, hint="Check PC_AGENT_TOKEN.", error_code="pc_unauthorized")
                if r.status_code == 404:
                    return self._err("INVALID_PATH", f"PC returned HTTP 404: {r.text[:250]}", http_status=404, retryable=False, hint="Verify exact Windows path from pc_worker device_manifest.", error_code="pc_http_404")
                if r.status_code in (400, 422):
                    return self._err("CONTRACT_ERROR", f"PC returned HTTP {r.status_code}: {r.text[:250]}", http_status=r.status_code, retryable=False, hint="Check required parameters or supported_file_actions.", error_code=f"pc_http_{r.status_code}")
                if r.status_code >= 500:
                    return self._err("TOOL_EXECUTION_ERROR", f"PC returned HTTP {r.status_code}: {r.text[:250]}", http_status=r.status_code, retryable=True, hint="PC is online; server tool failed.", error_code=f"pc_http_{r.status_code}")
                return {"status": "ok", "ok": True, "data": r.json(), "error_code": None}
        except (httpx.ReadTimeout, httpx.TimeoutException) as exc:
            return self._err("EXECUTION_TIMEOUT", f"PC is online but timed out after {timeout}s on {path}: {exc}", retryable=True, hint="Increase timeout or simplify step.", error_code="pc_timeout")
        except (httpx.ConnectError, OSError) as exc:
            return self._err("DEVICE_OFFLINE", f"PC unreachable at {pc_url}: {exc}", retryable=True, hint="Check PC power/Tailscale.", error_code="pc_unreachable")
        except Exception as exc:
            return self._err("TOOL_EXECUTION_ERROR", str(exc), retryable=False, error_code="pc_error")

    def _llm_for_provider(self, provider: str) -> DeepSeekClient:
        """Return the OpenAI-compatible client for the active provider (deepseek | nvidia/nimotron)."""
        prov = (provider or "gemini").strip().lower()
        if prov in ("nvidia", "nimotron"):
            nv_key, nv_mod = self.agent.bro_db.get_nvidia_config()
            return NvidiaNimClient(api_key=nv_key, model_id=nv_mod)
        return self.deepseek

    async def _plan_turn(self, message: str, session_id: str) -> dict[str, Any]:
        """Phase 1A: Zero-tool-call structured JSON planner."""
        history = self.agent._load_clean_history(session_id, limit=6)
        hist_text = []
        for item in history:
            role = getattr(item, "role", "user")
            parts = [getattr(p, "text", "") for p in (getattr(item, "parts", None) or []) if getattr(p, "text", None)]
            if parts:
                hist_text.append(f"{role}: {' '.join(parts)[:240]}")

        reg = self.registry.snapshot(active_provider=self._active_provider)
        recent_arts = self.agent.bro_db.get_recent_artifacts(limit=5, session_id=session_id)
        ctx_3tier = self.agent.memory_manager.build_context(session_id or "default", message)
        user_md = str(ctx_3tier.get("user_md") or "").strip()
        rolling_sum = str(ctx_3tier.get("rolling_summary") or "").strip()
        mems = self.agent.state.list_memories()[:15]
        mem_block = "\n".join(f"- {m['key']}: {m['value']}" for m in mems)
        now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST (%A)")
        planner_prompt = f"""You are the B.R.O. Phase-1A Planner. Output ONLY valid JSON matching the schema below. Do NOT execute tools.

Current Time: {now_ist}
Live Device Registry & MODEL_PROFILE:
{json.dumps(reg, ensure_ascii=False)}

User Profile & Persistent Rules (brain/user.md):
{user_md or "(none)"}

Long-Term Memories (bro_state.db):
{mem_block or "(none)"}

Session Summary:
{rolling_sum or "(none)"}

Recent Artifacts (resolve "that last screenshot", "that receipt", "the file you just sent" directly from here without re-taking/re-searching):
{json.dumps(recent_arts, ensure_ascii=False)}

Recent Context (last 6 turns):
{chr(10).join(hist_text) if hist_text else "(none)"}

User Request:
{message}

Routing Rules:
1. Explicit Rule-Save Gate for brain/user.md:
   - ONLY set "rule_action": "add" when the user gives an EXPLICIT persistent preference/directive ("always", "from now on", "save this rule", "remember to always", "இனிமேல்", "எப்பவும்", "rule-ஆ save பண்ணு").
   - One-off turn cancellations or corrections ("don't take a screenshot", "stop", "skip that", "don't do that right now") MUST set "is_persistent_rule": false, "rule_action": "none", and ONLY apply to this turn.
   - Deleting/removing a saved rule ("delete that rule", "remove the saved rule"): set "is_persistent_rule": true, "rule_action": "delete", "rule_text": "<keyword or rule>", "steps": [].
2. Assign each step strictly to the right device:
   - "pi_bro": reminders ("create_reminder"), watch jobs ("schedule_watch_job"), agenda ("get_agenda"), finance ("get_spend_summary"), health ("get_health_summary"), passive WhatsApp journal ("query_whatsapp_notifications"), cached user-doc file index ("search_file_index"), direct Pi shell/code inspection ("run_pi_command"), PDF OCR ("pdf_ocr"), document reading ("read_document"), image/screenshot vision analysis ("analyze_image"), phone file listing via ADB ("list_phone_files"), UPS wake ("ups_servo_control"), web search ("web_search"), push file to phone ("push_file_to_phone"), or pure conversational Q&A / runtime_config ("answer_directly").
   - "phone_s24": ONLY live UI actions: WhatsApp UI read/reply ("whatsapp_ui_read_reply"), notifications ("read_notifications"), opening/controlling phone apps end-to-end ("accessibility_app_control"). For read-only app lookups (e.g. searching RedBus routes/timings, checking settings), instruct phone_s24 to complete the ENTIRE search and read results in one step—NEVER pause to ask permission on read-only navigation/typing/searching; only pause for irreversible/financial actions (payment, checkout, deleting data, sending money). NEVER use phone_s24 for listing/reading phone files!
   - "pc_worker": launching Windows desktop apps ("launch_desktop_apps"), taking PC screenshots ("pc_screenshots"), Windows file ops ("pc_file_ops" with action "list_dir" or "read_preview"), reading PC documents ("read_document"), PC shutdown ("shutdown_pc").
3. Vision on Pi (DeepSeek `supports_vision: true`): For ANY screenshot or image analysis request (including "take a PC screenshot and describe what's on screen"), Step 1 (if new screenshot needed) = `pc_worker` `pc_screenshots`, Step 2 = `pi_bro` `analyze_image` (`depends_on: [1]`, or directly Step 1 `pi_bro` `analyze_image` using `recent_artifacts`). NEVER delegate image analysis to `pc_worker`.
4. Phone Files via ADB: For checking, listing, or reading files on Galaxy S24 (`/sdcard/Download`, `/sdcard/Download/BRO`), ALWAYS use `pi_bro` `list_phone_files` or `read_document` (deterministic ADB), NEVER `phone_s24` UI automation.
5. Runtime Config / Active Model / Max Tool Steps / Settings: Answer directly from `runtime_config` using `pi_bro` `answer_directly` (NEVER search `memories` or `search_file_index`).
6. Direct Code Inspection & Affirmative Follow-Ups: Inspect `/home/tony/bro-pi` with `pi_bro` `run_pi_command`, and immediately execute proposed commands on affirmative user replies.
7. PC Files & Downloads: Use `pc_worker` `pc_file_ops` with `"action": "list_dir"` and exact path from `runtime_config.known_paths` (e.g. `pc_downloads` = `C:\\Users\\srini\\Downloads` or `pc_worker_repo` = `F:\\BRO\\jarvis-pc`), or `read_document` for reading `.pdf`/`.docx`/`.xlsx`/`.pptx`.

Required JSON Schema:
{{
  "intent_summary": "string",
  "is_persistent_rule": false,
  "rule_action": "add | delete | none",
  "rule_text": null,
  "direct_reply": "string or null (ONLY fill this with the final natural reply in Tamil/English when NO tools are needed, i.e., action is answer_directly; otherwise null)",
  "steps": [
    {{
      "id": 1,
      "device": "phone_s24 | pi_bro | pc_worker",
      "action": "string",
      "params": {{}},
      "depends_on": []
    }}
  ]
}}"""

        provider = (self._active_provider or "gemini").strip().lower()
        if provider in ("deepseek", "nvidia", "nimotron"):
            raw = await asyncio.to_thread(
                self._llm_for_provider(provider).chat_text,
                [{"role": "user", "content": planner_prompt}],
                thinking=True,
                reasoning_effort="low",
                max_tokens=4096,
                temperature=0.1,
                response_format=DeepSeekClient.strict_planner_schema(),
            )
        else:
            cfg = types.GenerateContentConfig(
                temperature=0.1,
                response_mime_type="application/json",
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            resp = await asyncio.to_thread(
                self.agent._generate_content_with_retry,
                model=self.agent.config.gemini_model,
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=planner_prompt)])],
                config=cfg,
            )
            raw = (getattr(resp, "text", None) or "").strip()
        if raw.startswith("```"):
            raw = raw.strip("`")
            if raw.lower().startswith("json"):
                raw = raw[4:].strip()
        try:
            plan = json.loads(raw)
            if isinstance(plan, dict):
                for st in (plan.get("steps") or []):
                    if isinstance(st, dict) and "params_json" in st and "params" not in st:
                        try:
                            st["params"] = json.loads(st.get("params_json") or "{}")
                        except Exception:
                            st["params"] = {}
                return plan
        except Exception as exc:
            logger.warning("[Planner] JSON parse failed (%s): %s", exc, raw[:200])
        return {
            "intent_summary": message[:120],
            "is_persistent_rule": False,
            "rule_action": "none",
            "rule_text": None,
            "steps": [{"id": 1, "device": "pi_bro", "action": "answer_directly", "params": {"query": message}, "depends_on": []}],
        }

    async def _replan_turn(self, message: str, session_id: str, trace: list[dict[str, Any]], round_num: int) -> dict[str, Any]:
        """Closed-loop re-planner: inspects prior step outputs/errors and emits recovery or verification steps."""
        reg = self.registry.snapshot(active_provider=self._active_provider)
        trace_str = json.dumps(trace, default=str, ensure_ascii=False)[:4500]
        replan_prompt = f"""You are the B.R.O. Closed-Loop Validator & Sub-Planner (attempt {round_num}/4; 5 total rounds max).
First VALIDATE whether the Original User Request is completely satisfied and verified by the Execution Trace So Far.
- If YES (the exact goal is achieved and verified), return `"steps": []` immediately.
- If NO (e.g., an error occurred, only inspection/PRAGMA ran without executing the actual action, a mutation wasn't verified, or the wrong DB path was used), emit 1-3 concrete subplan steps using a different/corrected approach.
- IMPORTANT: The ONLY Pi SQLite database is `/home/tony/bro-pi/bro_state.db` (never `bro.db`).
Output ONLY valid JSON matching the exact Planner schema.

Original User Request:
{message}

Live Device Registry & MODEL_PROFILE:
{json.dumps(reg, ensure_ascii=False)}

Execution Trace So Far (Steps + Actual Results/Errors):
{trace_str}

Instructions:
1. Inspect why the previous step failed, errored, or returned empty results.
2. Emit 1-3 concrete recovery/verification steps to fix it:
   - If an SQLite/Python command failed (`no such column`, syntax error), inspect `PRAGMA table_info(...)` or use `python3 << 'EOF'` heredoc via `pi_bro` `run_pi_command` with real columns (`plans`: `plan_id, title, event_time, source, status, conflict_with, details_json, reminded, created_at`; `memories`: `id, key, value, category, source_agent, updated_at`).
   - If an invented action failed (`CONTRACT_ERROR`), switch to a real supported action (`run_pi_command`, `pc_file_ops`, `search_file_index`, `adb_ui_agent`, etc.).
   - If `search_file_index` returned `count: 0`, run a targeted `refresh_bucket` or `run_pi_command` / `pc_file_ops` live scan.
   - If a mutation (`DELETE`/`UPDATE`) ran, include a verification query if needed.
3. If the user's goal is now satisfied OR the same blocker cannot be resolved after trying alternatives, return `"steps": []`.

Required JSON Schema:
{{
  "intent_summary": "string",
  "is_persistent_rule": false,
  "rule_action": "none",
  "rule_text": null,
  "steps": [
    {{
      "id": 1,
      "device": "phone_s24 | pi_bro | pc_worker",
      "action": "string",
      "params": {{}},
      "depends_on": []
    }}
  ]
}}"""
        provider = (self._active_provider or "gemini").strip().lower()
        try:
            if provider in ("deepseek", "nvidia", "nimotron"):
                raw = await asyncio.to_thread(
                    self._llm_for_provider(provider).chat_text,
                    [{"role": "user", "content": replan_prompt}],
                    thinking=True,
                    reasoning_effort="low",
                    max_tokens=4096,
                    temperature=0.1,
                    response_format=DeepSeekClient.strict_planner_schema(),
                )
            else:
                cfg = types.GenerateContentConfig(
                    temperature=0.1,
                    response_mime_type="application/json",
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                )
                resp = await asyncio.to_thread(
                    self.agent._generate_content_with_retry,
                    model=self.agent.config.gemini_model,
                    contents=[types.Content(role="user", parts=[types.Part.from_text(text=replan_prompt)])],
                    config=cfg,
                )
                raw = (getattr(resp, "text", None) or "").strip()
            if raw.startswith("```"):
                raw = raw.strip("`")
                if raw.lower().startswith("json"):
                    raw = raw[4:].strip()
            plan = json.loads(raw)
            if isinstance(plan, dict):
                for st in (plan.get("steps") or []):
                    if isinstance(st, dict) and "params_json" in st and "params" not in st:
                        try:
                            st["params"] = json.loads(st.get("params_json") or "{}")
                        except Exception:
                            st["params"] = {}
                return plan
        except Exception as exc:
            logger.warning("[RePlanner] round %d failed: %s", round_num, exc)
        return {"intent_summary": "done", "is_persistent_rule": False, "rule_action": "none", "rule_text": None, "steps": []}

    async def _send_ws_phone_step(self, action: str, params: dict[str, Any], session_id: str, timeout: float = 75.0) -> dict[str, Any]:
        if self.agent.ws_hub.connected_devices().get("phone", 0) <= 0:
            return self._err("DEVICE_OFFLINE", "Galaxy S24 is not connected to /ws/phone.", retryable=True, error_code="phone_offline")
        req_id = f"pstep-{uuid.uuid4().hex[:10]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_phone_steps[req_id] = fut
        try:
            sent = await self.agent.ws_hub.send_to("phone", {
                "type": "phone_step",
                "request_id": req_id,
                "session_id": session_id,
                "action": action,
                "params": params,
            })
            if not sent:
                return self._err("DEVICE_OFFLINE", "Failed to send step to phone_s24.", retryable=True, error_code="phone_ws_send_failed")
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return self._err("EXECUTION_TIMEOUT", f"phone_s24 did not ACK within {int(timeout)}s.", retryable=True, error_code="phone_step_timeout")
        finally:
            self._pending_phone_steps.pop(req_id, None)

    async def _dispatch_phone_step(self, step: dict[str, Any], session_id: str, original_msg: str = "") -> dict[str, Any]:
        action = str(step.get("action") or "").strip().lower()
        params = dict(step.get("params") or {})
        if action in ("read_notifications", "local_gallery"):
            return await self._send_ws_phone_step(action, params, session_id, timeout=45.0)

        goal = str(params.get("goal") or params.get("instruction") or params.get("query") or original_msg or action).strip()
        if params and goal == original_msg and action != "accessibility_app_control":
            goal = f"{original_msg} (action={action}, params={json.dumps(params, ensure_ascii=False)})"

        # Tier 1: Pi-side ADB + UIAutomator XML loop
        await self.agent.ws_hub.emit_step("phone", session_id, "ui-cascade", "running", "Tier 1: ADB + UIAutomator XML", goal[:120])
        t1 = await asyncio.to_thread(run_adb_xml_loop, goal, self.deepseek, max_steps=10)
        if t1.get("ok") and t1.get("completed"):
            await self.agent.ws_hub.emit_step("phone", session_id, "ui-cascade", "completed", "Tier 1 ADB XML completed", str(t1.get("reply", ""))[:140])
            return {"status": "ok", "ok": True, "data": t1, "error_code": None}

        # Tier 2: Native Android Accessibility (PhoneDirectGeminiAgent.runDeepSeekUiAgent)
        prior_t1 = json.dumps({"tier1_reason": t1.get("reason"), "history": (t1.get("history") or [])[-5:]}, ensure_ascii=False)
        params["prior_context"] = prior_t1
        await self.agent.ws_hub.emit_step("phone", session_id, "ui-cascade", "running", "Tier 2: Native Android Accessibility", f"Escalated from Tier 1 ({t1.get('reason')})")
        t2 = await self._send_ws_phone_step(action, params, session_id, timeout=75.0)
        if t2.get("status") == "ok" and t2.get("completed") and not t2.get("needs_vision_fallback"):
            await self.agent.ws_hub.emit_step("phone", session_id, "ui-cascade", "completed", "Tier 2 Accessibility completed", str(t2.get("data", ""))[:140])
            return t2

        # Tier 3: Pi-side ADB Screencap + DeepSeek Vision loop
        prior_ctx = f"Tier1({t1.get('reason')}): {(t1.get('history') or [])[-4:]} | Tier2(pkg={t2.get('last_package')}, nodes={t2.get('last_node_count')}, failed={t2.get('failed_action')}): {str(t2.get('data', ''))[:400]}"
        await self.agent.ws_hub.emit_step("phone", session_id, "ui-cascade", "running", "Tier 3: ADB Screencap + DeepSeek Vision", "Escalated from Tier 2")
        t3 = await asyncio.to_thread(run_adb_vision_loop, goal, self.deepseek, prior_ctx, max_steps=8)
        if t3.get("ok") and t3.get("completed"):
            await self.agent.ws_hub.emit_step("phone", session_id, "ui-cascade", "completed", "Tier 3 Vision completed", str(t3.get("reply", ""))[:140])
            return {"status": "ok", "ok": True, "data": t3, "error_code": None}

        return self._err(
            "TOOL_EXECUTION_ERROR",
            f"All 3 phone UI tiers failed. Tier1={t1.get('reason')}; Tier2={t2.get('failed_action') or t2.get('error_code')}; Tier3={t3.get('reason')}",
            retryable=True,
            hint="Verify screen is unlocked and target app is reachable.",
        )

    async def _dispatch_pc_step(self, step: dict[str, Any], session_id: str, turn_id: str) -> dict[str, Any]:
        action = str(step.get("action") or "").strip().lower()
        params = step.get("params") or {}
        dev_hint = str(params.get("device") or params.get("target_device") or "").strip().lower() or None

        async def _pc(method: str, path: str, json_body: dict[str, Any] | None = None, timeout: float = 30.0) -> dict[str, Any]:
            return await self._pc_http(method, path, json_body, timeout=timeout, device=dev_hint)

        health_res = await _pc("GET", "/health", timeout=5.0)
        if health_res.get("status") != "ok":
            return health_res
        hdata = health_res.get("data") or {}
        live_session = str(hdata.get("session_type") or self.registry.pc_session_type or "unknown")
        self.registry.pc_session_type = live_session
        if isinstance(hdata.get("device_manifest"), dict):
            self.registry.pc_device_manifest = hdata["device_manifest"]

        gui_actions = {"launch_desktop_apps", "pc_screenshots", "open_app", "screenshot", "gui_action"}
        if action in gui_actions and live_session == "service_session_0":
            return {
                "status": "error",
                "error_code": "session_0_locked",
                "data": "PC worker is running in Windows Service Session 0; GUI actions require interactive Session 1.",
            }

        if action in ("pc_edit", "edit_file"):
            fpath = str(params.get("path") or params.get("file_path") or "").strip()
            if not fpath:
                return {"status": "error", "error_code": "missing_path", "data": "path is required for pc_edit."}
            payload = {
                "path": fpath,
                "target": params.get("target"),
                "replacement": params.get("replacement"),
                "new_content": params.get("new_content"),
            }
            return await _pc("POST", "/files/edit", payload, timeout=30.0)

        if action in ("read_document", "read_file"):
            fpath = str(params.get("path") or params.get("source_path") or "").strip()
            if not fpath:
                return {"status": "error", "error_code": "missing_path", "data": "path is required for read_document."}
            res = await _pc(
                "POST",
                "/files/read_document",
                {
                    "path": fpath,
                    "force_vision": bool(params.get("force_vision", False)),
                    "max_image_pages": int(params.get("max_image_pages", 6)),
                },
                timeout=45.0,
            )
            if res.get("status") == "ok" and isinstance(res.get("data"), dict):
                d = dict(res["data"])
                imgs = d.pop("images_b64", []) or []
                if imgs and turn_id:
                    self._turn_doc_images.setdefault(turn_id, []).extend(imgs[:6])
                d["image_count"] = len(imgs)
                res["data"] = d
            return res

        if action in ("pc_file_ops", "file_manage"):
            payload = dict(params)
            sub_action = str(payload.get("action") or "list_dir").strip().lower()
            if sub_action in ("list", "dir", "ls"):
                sub_action = "list_dir"
            elif sub_action in ("inspect", "read", ""):
                sub_action = "read_preview"
            payload["action"] = sub_action
            src_path = str(payload.get("source_path") or payload.get("path") or "").strip()
            if not src_path:
                hint_blob = json.dumps(payload, ensure_ascii=False).lower()
                pc_paths = self.registry.pc_device_manifest.get("paths") if isinstance(self.registry.pc_device_manifest.get("paths"), dict) else {}
                if "download" in hint_blob:
                    src_path = pc_paths.get("Downloads", r"C:\Users\srini\Downloads")
                elif "desktop" in hint_blob:
                    src_path = pc_paths.get("Desktop", r"C:\Users\srini\Desktop")
                elif any(k in hint_blob for k in ("bro", "jarvis", "agent", "config", "model", "repo")) or sub_action == "read_preview":
                    src_path = pc_paths.get("pc_worker_repo", r"F:\BRO\jarvis-pc")
                else:
                    return self._err("CONTRACT_ERROR", "source_path is required for /files/manage.", http_status=400, hint="Supply source_path from runtime_config.known_paths.")
            payload["source_path"] = src_path
            return await _pc("POST", "/files/manage", payload, timeout=20.0)
        if action in ("files_scan", "scan_files"):
            return await _pc("POST", "/files/scan", params, timeout=25.0)

        prompt_text = params.get("instruction") or params.get("command") or params.get("app") or json.dumps({"action": action, "params": params})
        if action in ("launch_desktop_apps", "open_app"):
            app_name = params.get("app") or params.get("app_name") or prompt_text
            prompt_text = f"Launch desktop application '{app_name}' using the discovered app registry and report exact status."
        elif action in ("pc_screenshots", "screenshot"):
            prompt_text = "Take a desktop screenshot right now, upload it via send_file_to_phone / tonypi files/upload, and return the file_id."

        res = await _pc(
            "POST",
            "/chat",
            {"message": str(prompt_text), "session_id": session_id, "turn_id": turn_id, "source_agent": "pi_bro", "llm_provider": self._active_provider},
            timeout=35.0,
        )
        if res.get("status") == "ok" and isinstance(res.get("data"), dict):
            atts = res["data"].get("attachments") or []
            if atts and turn_id:
                self.agent._turn_attachments.setdefault(turn_id, []).extend(atts)
        return res

    async def _dispatch_pi_step(self, step: dict[str, Any], session_id: str, turn_id: str, original_msg: str) -> dict[str, Any]:
        action = str(step.get("action") or "").strip().lower()
        params = step.get("params") or {}
        try:
            if action in ("create_reminder", "reminder", "reminders_and_watch_jobs"):
                title = str(params.get("title") or params.get("message") or original_msg)[:140]
                delay_s = int(params.get("delay_seconds") or 0)
                trig = str(params.get("trigger_time_ist") or "")
                if not delay_s and not trig:
                    delay_s = 60
                res = self.agent.bro_db.create_reminder(title=title, trigger_time_ist=trig, delay_seconds=delay_s, session_id=session_id)
                await self.agent.ws_hub.send_to("phone", {"type": "reminder_scheduled", **res})
                return {"status": "ok", "data": res, "error_code": None}

            if action == "schedule_watch_job":
                if self._is_watch_followup_turn.get(turn_id):
                    return self._err(
                        "CONTRACT_ERROR",
                        "Watch-job recursion blocked: schedule_watch_job cannot be called inside a watch follow-up turn.",
                        retryable=False,
                    )
                exp_state = str(params.get("expect_state") or "").strip().lower()
                raw_host = str(params.get("target_host") or "").strip()
                if not exp_state:
                    exp_state = "online" if raw_host else "timer"
                if exp_state == "timer":
                    raw_host = ""
                followup_txt = str(
                    params.get("followup_instruction")
                    or params.get("task")
                    or params.get("message")
                    or params.get("description")
                    or ""
                ).strip()
                if followup_txt.lower().startswith("schedule a watch job"):
                    followup_txt = str(params.get("task") or params.get("message") or "Report watch job completion.").strip()
                job = self.agent.bro_db.schedule_watch_job(
                    session_id=session_id,
                    description=str(params.get("description") or followup_txt or original_msg),
                    target_host=raw_host,
                    expect_state=exp_state,
                    delay_seconds=int(params.get("delay_seconds") or 20),
                    poll_interval_seconds=int(params.get("poll_interval_seconds") or 15),
                    max_attempts=int(params.get("max_attempts") or 12),
                    followup_instruction=followup_txt,
                )
                return {"status": "ok", "data": job, "error_code": None}

            if action == "ups_servo_control":
                now = time.time()
                # Durable cooldown: persisted to disk so a service restart cannot reset it.
                ts_file = Path("/home/tony/bro-pi/.ups_last_run_ts")
                last_ts = self._ups_last_run_ts
                try:
                    if ts_file.exists():
                        last_ts = max(last_ts, float(ts_file.read_text().strip() or 0))
                except Exception:
                    pass
                if now - last_ts < 90.0:
                    rem = int(90 - (now - last_ts))
                    return {"status": "error", "error_code": "ups_cooldown_active", "data": f"ups_on.py cooldown active ({rem}s remaining)."}
                h = await self._pc_http("GET", "/health", timeout=3.0)
                if h.get("status") == "ok":
                    return {"status": "ok", "data": {"already_online": True, "pc_health": h.get("data")}, "error_code": None}
                self._ups_last_run_ts = now
                try:
                    ts_file.write_text(str(now))
                except Exception:
                    pass
                proc = await asyncio.to_thread(
                    subprocess.run,
                    ["sudo", "-n", "python3", "/home/tony/ups_on.py"],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if proc.returncode != 0:
                    return {
                        "status": "error",
                        "data": (proc.stdout or proc.stderr).strip(),
                        "error_code": "ups_script_failed",
                    }
                # After one press, wait for the PC to boot before allowing another press.
                # Poll up to 60s (stays inside the 90s pi_bro step timeout); the 90s
                # durable cooldown still blocks any re-press until it expires.
                pc_online = False
                waited = 0
                while waited < 60:
                    await asyncio.sleep(5)
                    waited += 5
                    h2 = await self._pc_http("GET", "/health", timeout=3.0)
                    if h2.get("status") == "ok":
                        pc_online = True
                        break
                return {
                    "status": "ok",
                    "data": {
                        "servo_pressed": True,
                        "pc_online": pc_online,
                        "waited_seconds": waited,
                        "note": "PC is online." if pc_online else "PC still offline after wait; another press allowed once 90s cooldown expires.",
                        "output": (proc.stdout or "").strip(),
                    },
                    "error_code": None,
                }

            if action in ("get_agenda", "agenda"):
                day = str(params.get("day") or params.get("date_ist") or "today")
                return {"status": "ok", "data": self.agent.bro_db.get_agenda(day=day), "error_code": None}

            if action in ("finance_db", "get_spend_summary", "spend"):
                period = str(params.get("period") or "today")
                _res = self.agent.bro_db.get_spend_summary(period=period)
                try:
                    _lp = "today" if period.strip().lower() == "today" else "month"
                    _lc = self.agent.state.get_llm_cost_brief(period=_lp)
                    _res["llm_cost"] = _lc
                    _res["total_spend_with_llm"] = round(float(_res.get("total_spend") or 0.0) + float(_lc.get("total_inr") or 0.0), 2)
                except Exception:
                    pass
                return {"status": "ok", "data": _res, "error_code": None}

            if action in ("get_llm_cost", "llm_cost", "llm_spend", "model_cost"):
                period = str(params.get("period") or "today")
                return {"status": "ok", "data": self.agent.state.get_llm_cost_summary(period=period), "error_code": None}

            if action in ("get_health_summary", "health_summary", "health"):
                days = int(params.get("days") or 7)
                day = params.get("day")
                if day:
                    d = str(day)
                    if d == "today":
                        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
                        d = _dt.now(_tz(_td(hours=5, minutes=30))).strftime("%Y-%m-%d")
                    elif d == "yesterday":
                        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
                        d = (_dt.now(_tz(_td(hours=5, minutes=30))) - _td(days=1)).strftime("%Y-%m-%d")
                    row = self.agent.bro_db.get_health_day(d)
                    return {"status": "ok", "data": {"source_table": "health_daily", "day": d, "item": row}, "error_code": None}
                return {"status": "ok", "data": self.agent.bro_db.get_health_summary(days=days), "error_code": None}

            if action in ("passive_whatsapp_journal", "query_whatsapp_notifications"):
                rows = self.agent.bro_db.query_chat_journal(
                    contact=params.get("contact") or None,
                    query=params.get("query") or None,
                    limit=int(params.get("limit") or 15),
                )
                return {"status": "ok", "data": {"source": "passive_whatsapp_notifications", "messages": rows}, "error_code": None}

            if action in ("cached_file_index", "search_file_index"):
                q = str(params.get("query") or "")
                bkt = params.get("bucket") or None
                dev = params.get("device") or None
                rows = self.agent.bro_db.search_file_index(query=q, device=dev, bucket=bkt, recent_only=bool(params.get("recent_only", False)), limit=15)
                return {"status": "ok", "data": {"source_table": "file_index", "files": rows}, "error_code": None}

            if action == "pdf_ocr":
                fpath = Path(str(params.get("path") or ""))
                if not fpath.exists():
                    return {"status": "error", "error_code": "file_not_found", "data": f"PDF not found: {fpath}"}
                txt = self._extract_pdf_with_ocr_fallback(fpath)
                return {"status": "ok", "data": {"path": str(fpath), "text": txt[:6000]}, "error_code": None}

            if action == "push_file_to_phone":
                import hashlib as _hl, mimetypes as _mt, shutil as _sh
                local_p = str(params.get("path") or params.get("local_path") or "").strip()
                src_p = Path(local_p)
                if not local_p or not src_p.exists() or not src_p.is_file():
                    return self._err("INVALID_PATH", f"File not found on Pi: {local_p}", http_status=404)
                fid = uuid.uuid4().hex[:12]
                files_root = Path("/srv/bro/files")
                files_root.mkdir(parents=True, exist_ok=True)
                dest_p = files_root / f"{fid}_{src_p.name}"
                await asyncio.to_thread(_sh.copy2, src_p, dest_p)
                raw_b = await asyncio.to_thread(dest_p.read_bytes)
                sha = _hl.sha256(raw_b).hexdigest()
                mime = _mt.guess_type(src_p.name)[0] or "application/octet-stream"
                self.agent.bro_db.register_file(
                    file_id=fid,
                    filename=src_p.name,
                    mime_type=mime,
                    size_bytes=len(raw_b),
                    storage_path=str(dest_p),
                    source_device="pi",
                    sha256=sha,
                )
                att_entry = {
                    "file_id": fid,
                    "filename": src_p.name,
                    "mime_type": mime,
                    "size_bytes": len(raw_b),
                    "download_path": f"/files/{fid}",
                }
                if turn_id:
                    self.agent._turn_attachments.setdefault(turn_id, []).append(att_entry)
                adb_res = await asyncio.to_thread(self.agent.phone_adb.push_file_verified, local_p)
                return {"status": "ok", "data": {"attachment": att_entry, "adb_push": adb_res}, "error_code": None}

            if action == "web_search":
                q = str(params.get("query") or original_msg)
                from pc_lifecycle import grounded_web_search
                res = await asyncio.to_thread(grounded_web_search, q, self.agent.client, self.agent.config.gemini_model)
                if turn_id:
                    if res.get("citations"):
                        self.agent._turn_citations.setdefault(turn_id, []).extend(res["citations"])
                    if res.get("images"):
                        self.agent._turn_images.setdefault(turn_id, []).extend(res["images"])
                return {"status": "ok", "data": res, "error_code": None}

            if action == "memory_rules_update":
                rule = str(params.get("rule") or original_msg).strip()
                cur = self.agent.brain.read_file("user.md") or ""
                if rule and rule not in cur:
                    res = self.agent.brain.write_file("user.md", cur.rstrip() + f"\n- {rule}\n")
                    await self.agent.ws_hub.broadcast_brain_updated(res["path"], res["manifest"])
                return {"status": "ok", "data": {"saved_rule": rule}, "error_code": None}

            if action == "read_document":
                fpath = str(params.get("path") or params.get("source_path") or "").strip()
                if not fpath:
                    return {"status": "error", "error_code": "missing_path", "data": "path is required for read_document."}
                local_path = Path(fpath)
                if fpath.startswith("/sdcard/") or fpath.startswith("/storage/"):
                    await asyncio.to_thread(ensure_adb_connected)
                    inbox_dir = Path("/home/tony/bro-pi/inbox")
                    inbox_dir.mkdir(parents=True, exist_ok=True)
                    dest = inbox_dir / f"adb_{uuid.uuid4().hex[:8]}_{Path(fpath).name}"
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        ["adb", "-s", get_adb_target(), "pull", fpath, str(dest)],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if proc.returncode != 0 or not dest.exists():
                        return {"status": "error", "error_code": "adb_pull_failed", "data": (proc.stderr or proc.stdout).strip()[:300]}
                    local_path = dest
                extracted = await asyncio.to_thread(
                    extract_file_for_llm,
                    local_path,
                    int(params.get("max_image_pages", 6)),
                    bool(params.get("force_vision", False)),
                )
                imgs = extracted.pop("images_b64", []) or []
                if imgs and turn_id:
                    self._turn_doc_images.setdefault(turn_id, []).extend(imgs[:6])
                extracted["image_count"] = len(imgs)
                self.agent.bro_db.record_recent_artifact(
                    artifact_id=f"doc-{uuid.uuid4().hex[:8]}",
                    device="phone" if fpath.startswith("/sdcard") else "pi",
                    filename=extracted.get("filename", local_path.name),
                    full_path=fpath,
                    local_pi_path=str(local_path),
                    session_id=session_id,
                )
                return {"status": "ok", "data": extracted, "error_code": None}

            if action in ("analyze_image", "vision_analyze"):
                fpath = str(params.get("path") or params.get("source_path") or "").strip()
                fid = str(params.get("file_id") or "").strip()
                if not fpath and not fid and turn_id:
                    atts = self.agent._turn_attachments.get(turn_id) or []
                    if atts and isinstance(atts[-1], dict):
                        fid = str(atts[-1].get("file_id") or "").strip()
                if not fpath and fid:
                    row = self.agent.bro_db.get_file(fid)
                    if row and row.get("local_path"):
                        fpath = str(row["local_path"])
                if not fpath:
                    arts = self.agent.bro_db.get_recent_artifacts(limit=5, session_id=session_id)
                    for a in arts:
                        lp = str(a.get("local_pi_path") or a.get("full_path") or "")
                        if lp and Path(lp).exists():
                            fpath = lp
                            break
                if not fpath or not Path(fpath).exists():
                    return self._err("INVALID_PATH", f"Image not found for analysis: {fpath or fid or 'none'}", http_status=404, hint="Take a screenshot or upload an image first.")
                extracted = await asyncio.to_thread(extract_file_for_llm, fpath, 6, True)
                imgs = extracted.pop("images_b64", []) or []
                if imgs and turn_id:
                    self._turn_doc_images.setdefault(turn_id, []).extend(imgs[:6])
                extracted["image_count"] = len(imgs)
                extracted["resolved_path"] = fpath
                return {"status": "ok", "ok": True, "data": extracted, "error_code": None}

            if action == "list_phone_files":
                await asyncio.to_thread(ensure_adb_connected)
                folder = str(params.get("path") or params.get("folder") or "/sdcard/Download").strip()
                proc = await asyncio.to_thread(
                    subprocess.run,
                    ["adb", "-s", get_adb_target(), "shell", f"ls -lt {folder} | head -n 40"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if proc.returncode != 0:
                    return self._err("DEVICE_OFFLINE", (proc.stderr or proc.stdout).strip()[:300], retryable=True, hint="Check Galaxy S24 wireless ADB connection.")
                return {"status": "ok", "ok": True, "data": {"folder": folder, "listing": (proc.stdout or "").strip()}, "error_code": None}

            if action == "run_pi_command":
                cmd = str(params.get("command") or params.get("cmd") or "").strip()
                if not cmd:
                    return {"status": "error", "error_code": "missing_command", "data": "command is required for run_pi_command."}
                def _run_shell(c: str):
                    import os as _os, signal as _sig
                    p = subprocess.Popen(
                        c, shell=True, cwd="/home/tony/bro-pi",
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                        start_new_session=True,
                    )
                    try:
                        o, e = p.communicate(timeout=120)
                        return p.returncode, o or "", e or "", False
                    except subprocess.TimeoutExpired:
                        try:
                            _os.killpg(_os.getpgid(p.pid), _sig.SIGKILL)
                        except Exception:
                            try:
                                p.kill()
                            except Exception:
                                pass
                        try:
                            o, e = p.communicate(timeout=5)
                        except Exception:
                            o, e = "", ""
                        return -9, o or "", e or "", True
                rc, so, se, timed_out = await asyncio.to_thread(_run_shell, cmd)
                out_txt = (so + ("\n" + se if se else "")).strip()[:6000]
                if timed_out:
                    return {
                        "status": "error",
                        "error_code": "pi_command_timeout",
                        "data": {"command": cmd, "returncode": rc, "output": out_txt, "timed_out": True},
                        "hint": "Command exceeded 60s and was killed. Re-run it with run_pi_background(command=...) and poll with poll_pi_background(bg_id=...).",
                    }
                return {
                    "status": "ok" if rc == 0 else "error",
                    "data": {"command": cmd, "returncode": rc, "output": out_txt},
                    "error_code": None if rc == 0 else "pi_command_failed",
                }

            if action == "run_pi_background":
                cmd = str(params.get("command") or params.get("cmd") or "").strip()
                if not cmd:
                    return {"status": "error", "error_code": "missing_command", "data": "command is required for run_pi_background."}
                bg_id = uuid.uuid4().hex[:8]
                log_path = f"/tmp/bro_bg_{bg_id}.log"
                pid_path = f"/tmp/bro_bg_{bg_id}.pid"
                def _spawn(c: str, lp: str, pp: str):
                    lf = open(lp, "w")
                    pr = subprocess.Popen(
                        c, shell=True, cwd="/home/tony/bro-pi",
                        stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    Path(pp).write_text(str(pr.pid))
                    return pr.pid
                try:
                    pid = await asyncio.to_thread(_spawn, cmd, log_path, pid_path)
                except Exception as exc:
                    return {"status": "error", "error_code": "bg_spawn_failed", "data": str(exc)}
                return {
                    "status": "ok",
                    "data": {
                        "bg_id": bg_id, "pid": pid, "log_path": log_path,
                        "note": "Started detached. Poll with poll_pi_background(bg_id=...) until running=false, then read log_tail.",
                    },
                    "error_code": None,
                }

            if action == "poll_pi_background":
                bg_id = str(params.get("bg_id") or "").strip()
                if bg_id.startswith("bro_bg_"):
                    bg_id = bg_id[len("bro_bg_"):]
                if bg_id.endswith(".log"):
                    bg_id = bg_id[:-4]
                log_path = f"/tmp/bro_bg_{bg_id}.log"
                pid_path = f"/tmp/bro_bg_{bg_id}.pid"
                if not bg_id or not Path(log_path).exists():
                    return {"status": "error", "error_code": "unknown_bg_id", "data": f"No background job log at {log_path}"}
                def _poll(lp: str, pp: str):
                    import os as _os
                    running = False
                    try:
                        pid = int(Path(pp).read_text().strip())
                        st = Path(f"/proc/{pid}/stat").read_text()
                        state = st.rsplit(")", 1)[1].split()[0]
                        running = state != "Z"
                    except Exception:
                        running = False
                    tail = subprocess.run(["tail", "-c", "4000", lp], capture_output=True, text=True).stdout
                    return running, tail
                running, tail = await asyncio.to_thread(_poll, log_path, pid_path)
                return {
                    "status": "ok",
                    "data": {"bg_id": bg_id, "running": running, "log_tail": tail[-4000:]},
                    "error_code": None,
                }

            if action == "start_batch_job":
                title = str(params.get("title") or "Batch Job").strip()[:300]
                goal = str(params.get("goal") or original_msg or title).strip()[:2000]
                raw_items = params.get("items")
                if not isinstance(raw_items, list) or not raw_items:
                    return {"status": "error", "error_code": "missing_items", "data": "items (non-empty list of {title, command}) is required for start_batch_job."}
                norm_items: list[dict[str, Any]] = []
                for idx, it in enumerate(raw_items, 1):
                    if isinstance(it, dict):
                        cmd_str = str(it.get("command") or it.get("cmd") or "").strip()
                        if cmd_str:
                            norm_items.append({
                                "title": str(it.get("title") or f"Item {idx}").strip(),
                                "command": cmd_str,
                                "verify_cmd": str(it.get("verify_cmd") or "").strip(),
                            })
                    elif isinstance(it, str) and it.strip():
                        norm_items.append({"title": f"Item {idx}", "command": it.strip(), "verify_cmd": ""})
                if not norm_items:
                    return {"status": "error", "error_code": "empty_items", "data": "Each item must include a non-empty command."}
                verify_cmd = str(params.get("verify_cmd") or "").strip()
                workdir = str(params.get("workdir") or "/home/tony/bro-pi").strip() or "/home/tony/bro-pi"
                device = str(params.get("device") or "pi").strip() or "pi"
                batch_id = f"batch_{uuid.uuid4().hex[:8]}"
                log_path = f"/tmp/bro_{batch_id}.log"
                self.agent.bro_db.create_batch_job(
                    batch_id=batch_id,
                    session_id=session_id,
                    title=title,
                    goal=goal,
                    items=norm_items,
                    verify_cmd=verify_cmd,
                    workdir=workdir,
                    device=device,
                    log_path=log_path,
                )
                worker_py = "/home/tony/bro-pi/scripts/batch_worker.py"
                if not Path(worker_py).exists():
                    worker_py = str(Path(__file__).resolve().parent / "scripts" / "batch_worker.py")
                def _spawn_batch(wp: str, bid: str, lp: str) -> int:
                    lf = open(lp, "w")
                    pr = subprocess.Popen(
                        ["python3", wp, "--batch-id", bid],
                        cwd="/home/tony/bro-pi" if Path("/home/tony/bro-pi").exists() else str(Path(__file__).resolve().parent),
                        stdout=lf,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    return pr.pid
                try:
                    pid = await asyncio.to_thread(_spawn_batch, worker_py, batch_id, log_path)
                    self.agent.bro_db.set_batch_job_pid(batch_id, pid)
                except Exception as exc:
                    self.agent.bro_db.finish_batch_job(batch_id, "failed", f"Spawn failed: {exc}")
                    return {"status": "error", "error_code": "batch_spawn_failed", "data": str(exc)}
                return {
                    "status": "ok",
                    "data": {
                        "batch_id": batch_id,
                        "pid": pid,
                        "total_items": len(norm_items),
                        "log_path": log_path,
                        "note": "Checkpointed batch worker started in background. User will be notified automatically when all items finish.",
                    },
                    "error_code": None,
                }

            if action == "get_batch_status":
                bid = str(params.get("batch_id") or "").strip()
                if not bid:
                    jobs = self.agent.bro_db.list_batch_jobs(limit=10)
                    return {"status": "ok", "data": {"recent_batches": jobs}, "error_code": None}
                job = self.agent.bro_db.get_batch_job(bid)
                if not job:
                    return {"status": "error", "error_code": "unknown_batch_id", "data": f"No batch job found with id={bid}"}
                compact_items = [
                    {"seq": i["seq"], "title": i["title"], "status": i["status"], "attempts": i["attempts"], "error": i["error"]}
                    for i in (job.get("items") or [])
                ]
                return {
                    "status": "ok",
                    "data": {
                        "batch_id": job["batch_id"],
                        "title": job["title"],
                        "status": job["status"],
                        "total_items": job["total_items"],
                        "done_items": job["done_items"],
                        "failed_items": job["failed_items"],
                        "summary": job["summary"],
                        "log_path": job["log_path"],
                        "items": compact_items,
                    },
                    "error_code": None,
                }

            if action == "stop_batch_job":
                bid = str(params.get("batch_id") or "").strip()
                if not bid:
                    return {"status": "error", "error_code": "missing_batch_id", "data": "batch_id is required for stop_batch_job."}
                job = self.agent.bro_db.stop_batch_job(bid)
                if not job:
                    return {"status": "error", "error_code": "unknown_batch_id", "data": f"No batch job found with id={bid}"}
                pid = int(job.get("pid") or 0)
                if pid > 0:
                    try:
                        import os as _os, signal as _sig
                        _os.kill(pid, _sig.SIGTERM)
                    except Exception:
                        pass
                return {"status": "ok", "data": {"batch_id": bid, "status": "stopped"}, "error_code": None}

            if action == "list_mcp_tools":
                import mcp_host
                srv = str(params.get("server") or "").strip()
                if not srv:
                    return {"status": "ok", "data": {"servers": mcp_host.list_servers()}, "error_code": None}
                res = await asyncio.to_thread(mcp_host.list_tools, srv)
                return {"status": "ok" if res.get("ok") else "error", "data": res, "error_code": None if res.get("ok") else "mcp_list_failed"}

            if action == "call_mcp_tool":
                import mcp_host
                srv = str(params.get("server") or "").strip()
                tool = str(params.get("tool") or "").strip()
                args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                if not srv or not tool:
                    return {"status": "error", "error_code": "missing_mcp_args", "data": "server and tool are required for call_mcp_tool."}
                res = await asyncio.to_thread(mcp_host.call_tool, srv, tool, args)
                return {"status": "ok" if res.get("ok") else "error", "data": res, "error_code": None if res.get("ok") else "mcp_call_failed"}

            if action == "install_mcp_server":
                import mcp_host
                name = str(params.get("name") or "").strip()
                cmd = str(params.get("command") or "").strip()
                args = params.get("args") if isinstance(params.get("args"), list) else []
                env = params.get("env") if isinstance(params.get("env"), dict) else None
                res = await asyncio.to_thread(mcp_host.register_server, name, cmd, args, env)
                return {"status": "ok" if res.get("ok") else "error", "data": res, "error_code": None if res.get("ok") else "mcp_install_failed"}

            if action == "push_file_to_pc":
                import base64 as _b64
                fpath = str(params.get("path") or params.get("source_path") or "").strip()
                if not fpath:
                    return {"status": "error", "error_code": "missing_path", "data": "path is required for push_file_to_pc."}
                local_path = Path(fpath)
                if fpath.startswith("/sdcard/") or fpath.startswith("/storage/"):
                    await asyncio.to_thread(ensure_adb_connected)
                    inbox_dir = Path("/home/tony/bro-pi/inbox")
                    inbox_dir.mkdir(parents=True, exist_ok=True)
                    dest = inbox_dir / f"adb_{uuid.uuid4().hex[:8]}_{Path(fpath).name}"
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        ["adb", "-s", get_adb_target(), "pull", fpath, str(dest)],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if proc.returncode != 0 or not dest.exists():
                        return {"status": "error", "error_code": "adb_pull_failed", "data": (proc.stderr or proc.stdout).strip()[:300]}
                    local_path = dest
                if not local_path.exists() or not local_path.is_file():
                    return self._err("INVALID_PATH", f"File not found on Pi: {local_path}", http_status=404)
                raw_bytes = await asyncio.to_thread(local_path.read_bytes)
                show = bool(params.get("show_on_monitor", True))
                target_dir = str(params.get("target_dir") or "").strip().lower()
                pc_res = await self._pc_http(
                    "POST",
                    "/files/upload",
                    {
                        "filename": local_path.name,
                        "content_b64": _b64.b64encode(raw_bytes).decode("ascii"),
                        "action": "show_on_monitor" if show else "save",
                        "target_dir": target_dir,
                    },
                    timeout=30.0,
                )
                return pc_res

            if action == "answer_directly":
                reg_now = self.registry.snapshot(active_provider=self._active_provider)
                return {
                    "status": "ok",
                    "data": {
                        "runtime_config": reg_now.get("runtime_config"),
                        "query": params.get("query") or original_msg,
                    },
                    "error_code": None,
                }

            if action in ("search_memories", "recall_memory", "memory_search", "conversational_qa"):
                mems = self.agent.bro_db.search_memories(original_msg, limit=5)
                return {"status": "ok", "data": {"memories": mems, "query": params.get("query") or original_msg}, "error_code": None}
            return self._err(
                "CONTRACT_ERROR",
                f"Unsupported pi_bro action '{action}'.",
                retryable=True,
                hint="Re-plan using a valid pi_bro action such as run_pi_command (sqlite3/python3), get_agenda, or create_reminder.",
            )
        except Exception as exc:
            return {"status": "error", "error_code": "pi_step_exception", "data": str(exc)}

    def _extract_pdf_with_ocr_fallback(self, fpath: Path) -> str:
        extracted = ""
        try:
            from pypdf import PdfReader
            reader = PdfReader(str(fpath))
            extracted = "\n".join((page.extract_text() or "") for page in reader.pages).strip()
        except Exception:
            extracted = ""
        if extracted:
            return extracted
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            prefix = str(Path(tmpdir) / "page")
            subprocess.run(["pdftoppm", "-png", "-r", "200", str(fpath), prefix], check=False, timeout=45)
            ocr_parts = []
            for img in sorted(Path(tmpdir).glob("page-*.png")):
                proc = subprocess.run(["tesseract", str(img), "stdout"], capture_output=True, text=True, check=False, timeout=25)
                if proc.stdout.strip():
                    ocr_parts.append(proc.stdout.strip())
            return "\n".join(ocr_parts).strip()

    async def _fts_note_outcome(self, tool_name: str, args: Any, res: Any) -> None:
        """Failure-to-skill loop: log tool failures, capture the working fix, and auto-write a skill playbook."""
        if _fts_record_failure is None or not isinstance(res, dict):
            return
        try:
            if res.get("status") == "ok":
                fixed = _fts_record_fix(tool_name, args)
                if fixed:
                    slug, md = _fts_render_skill_md(fixed)
                    w = self.agent.brain.write_file(f"skills/{slug}.md", md)
                    await self.agent.ws_hub.broadcast_brain_updated(w["path"], w["manifest"])
            else:
                _fts_record_failure(
                    tool_name,
                    res.get("error_code") or res.get("error_type") or "error",
                    res.get("data") if res.get("data") is not None else res.get("error"),
                    args=args,
                    hint=res.get("hint"),
                )
        except Exception:
            logger.debug("failure_to_skill note failed", exc_info=True)

    async def _execute_step(self, step: dict[str, Any], session_id: str, turn_id: str, original_msg: str) -> dict[str, Any]:
        device = str(step.get("device") or "pi_bro").strip().lower()
        if device not in self._device_locks:
            return {"status": "error", "error_code": "unknown_device", "data": f"Unknown device '{device}'."}
        lock = self._device_locks[device]
        step_timeout = {"phone_s24": 120.0, "pc_worker": 90.0, "pi_bro": 90.0}.get(device, 90.0)
        stale_after = step_timeout + 15.0
        if lock.locked():
            held = time.time() - self._device_lock_since.get(device, time.time())
            if held > stale_after:
                logger.warning("Stale single-flight lock on %s held %.0fs - force-releasing.", device, held)
                lock = asyncio.Lock()
                self._device_locks[device] = lock
                self._device_lock_since.pop(device, None)
        # Wait for any in-flight step to finish instead of failing immediately.
        # Wait slightly longer than the stale threshold so a stuck lock is force-released first.
        wait_timeout = stale_after + 10.0
        try:
            await asyncio.wait_for(lock.acquire(), timeout=wait_timeout)
        except asyncio.TimeoutError:
            return {"status": "error", "error_code": "device_busy_single_flight", "data": f"{device} still busy after {int(wait_timeout)}s wait."}
        self._device_lock_since[device] = time.time()
        try:
                await self.agent.ws_hub.emit_step("phone", session_id, turn_id, "running", f"{device}: {step.get('action', '')}", "")
                if device == "phone_s24":
                    coro = self._dispatch_phone_step(step, session_id, original_msg)
                elif device == "pc_worker":
                    coro = self._dispatch_pc_step(step, session_id, turn_id)
                else:
                    coro = self._dispatch_pi_step(step, session_id, turn_id, original_msg)
                try:
                    res = await asyncio.wait_for(coro, timeout=step_timeout)
                except asyncio.TimeoutError:
                    res = self._err(
                        "EXECUTION_TIMEOUT",
                        f"{device} step '{step.get('action', '')}' exceeded {int(step_timeout)}s - lock released.",
                        retryable=True,
                        error_code="step_timeout",
                    )
                st = "completed" if res.get("status") == "ok" else "error"
                await self.agent.ws_hub.emit_step("phone", session_id, turn_id, st, f"{device}: {step.get('action', '')}", str(res.get("error_code") or "ok"))
                return res
        finally:
            if self._device_locks.get(device) is lock:
                self._device_lock_since.pop(device, None)
            lock.release()

    async def _handle_attached_turn(
        self,
        message: str,
        attachment_ids: list[str],
        provider: str,
        session_id: str = "default",
    ) -> dict[str, Any]:
        inbox_dir = Path("/home/tony/bro-pi/inbox")
        extracted_blocks: list[str] = []
        all_images: list[dict[str, str]] = []
        for att_id in attachment_ids[:6]:
            safe_id = "".join(c for c in str(att_id) if c.isalnum() or c in "-_")
            matches = sorted(inbox_dir.glob(f"{safe_id}_*")) if safe_id else []
            if not matches:
                extracted_blocks.append(f"[Missing attachment: {att_id}]")
                continue
            doc = await asyncio.to_thread(extract_file_for_llm, matches[0], 6, False)
            fname = doc.get("filename", matches[0].name)
            kind = doc.get("kind", "file")
            txt = (doc.get("text") or "").strip()
            meta = doc.get("meta") or {}
            extracted_blocks.append(
                f"=== Attachment: {fname} (kind={kind}, pages={meta.get('pages', 1)}, truncated={meta.get('truncated', False)}) ===\n{txt[:45000]}"
            )
            for im in (doc.get("images_b64") or []):
                if len(all_images) < 6:
                    all_images.append(im)

        prompt_txt = (
            f"User Question: {message or 'Analyze and summarize the attached file(s).'}\n\n"
            + "\n\n".join(extracted_blocks)
        )
        sys_inst = self.agent._build_system_instruction(query=message, session_id=session_id)
        try:
            if provider == "deepseek":
                user_content = build_user_multimodal_content(prompt_txt, all_images)
                reply = await asyncio.to_thread(
                    self.deepseek.chat_text,
                    [
                        {"role": "system", "content": sys_inst},
                        {"role": "user", "content": user_content},
                    ],
                    thinking=False,
                    reasoning_effort=None,
                    temperature=0.25,
                    stream=bool(all_images),
                )
            else:
                import base64
                parts = [types.Part.from_text(text=prompt_txt)]
                for im in all_images:
                    parts.append(types.Part.from_bytes(data=base64.b64decode(im["b64"]), mime_type=im.get("mime") or "image/jpeg"))
                cfg = types.GenerateContentConfig(
                    system_instruction=sys_inst,
                    temperature=0.25,
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                )
                resp = await asyncio.to_thread(
                    self.agent._generate_content_with_retry,
                    model=self.agent.config.gemini_model,
                    contents=[types.Content(role="user", parts=parts)],
                    config=cfg,
                )
                reply = (getattr(resp, "text", None) or "").strip()
        except Exception as exc:
            return {"ok": False, "reply": "", "error": f"Multimodal attachment analysis failed: {exc}"}

        return {
            "ok": True,
            "reply": reply or "Processed attachment, but model returned empty text.",
            "estimated_inr": 0.0,
            "citations": [],
            "images": [],
            "attachments": [],
            "plan": {"intent_summary": "direct_attachment_analysis", "steps": []},
        }

    @staticmethod
    def _unified_tools_schema() -> list[dict[str, Any]]:
        def _fn(name: str, desc: str, props: dict[str, Any], req: list[str] | None = None) -> dict[str, Any]:
            return {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": {
                        "type": "object",
                        "properties": props,
                        "required": req or [],
                    },
                },
            }
        return [
            _fn("run_pi_command", "Run a shell/sqlite3/python3 command on tonypi (/home/tony/bro-pi). Use for bro_state.db SQLite queries/updates/deletes, file checks, or Pi tasks.", {"command": {"type": "string"}}, ["command"]),
            _fn("run_pi_background", "Start a long-running Pi command (tsc, build, scan, batch script) detached in the background. Returns bg_id + log_path. Use this instead of run_pi_command when the command may take more than ~30s.", {"command": {"type": "string"}}, ["command"]),
            _fn("poll_pi_background", "Poll a background Pi job started with run_pi_background. Returns running (bool) and log_tail.", {"bg_id": {"type": "string"}}, ["bg_id"]),
            _fn(
                "start_batch_job",
                "Start a SQLite-checkpointed background batch worker for multi-item/multi-file/multi-step tasks (3+ items or >60s). Runs each item sequentially with retries, optional per-item/final verify_cmd, and auto-notifies the user on completion.",
                {
                    "title": {"type": "string"},
                    "goal": {"type": "string"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "command": {"type": "string"},
                                "verify_cmd": {"type": "string"},
                            },
                            "required": ["title", "command"],
                        },
                    },
                    "verify_cmd": {"type": "string", "description": "Optional final verification command after all items complete"},
                    "workdir": {"type": "string", "description": "Working directory for commands (default /home/tony/bro-pi)"},
                },
                ["title", "items"],
            ),
            _fn("get_batch_status", "Get status, item progress, and summary of a batch job (or omit batch_id to list recent batches).", {"batch_id": {"type": "string"}}),
            _fn("stop_batch_job", "Stop a running batch job cleanly.", {"batch_id": {"type": "string"}}, ["batch_id"]),
            _fn("get_agenda", "Get agenda/plans from bro_state.db for a given day.", {"day": {"type": "string", "description": "today | tomorrow | YYYY-MM-DD"}}, ["day"]),
            _fn("create_reminder", "Create a reminder in bro_state.db.", {"title": {"type": "string"}, "trigger_time_ist": {"type": "string", "description": "YYYY-MM-DD HH:MM"}, "delay_seconds": {"type": "integer"}}, ["title"]),
            _fn("schedule_watch_job", "Schedule a durable watch/timer job for deferred/conditional checks.", {"description": {"type": "string"}, "target_host": {"type": "string"}, "expect_state": {"type": "string", "description": "timer | online | offline"}, "delay_seconds": {"type": "integer"}, "followup_instruction": {"type": "string"}}, ["description", "followup_instruction"]),
            _fn("get_spend_summary", "Get UPI/bank spend summary for today or month.", {"period": {"type": "string", "description": "today | month"}}, ["period"]),
            _fn("get_llm_cost", "Get LLM API cost (DeepSeek/Gemini) in INR from usage_ledger for today, month, week, or a YYYY-MM-DD date.", {"period": {"type": "string", "description": "today | month | week | YYYY-MM-DD"}}, ["period"]),
            _fn("get_health_summary", "Get health_daily summary (steps, sleep, screen time) for recent days or one day.", {"days": {"type": "integer", "description": "number of recent days (default 7)"}, "day": {"type": "string", "description": "today | yesterday | YYYY-MM-DD (optional)"}}),
            _fn("query_whatsapp_notifications", "Query passive WhatsApp notifications from chat_journal.", {"sender": {"type": "string"}, "query": {"type": "string"}, "limit": {"type": "integer"}}),
            _fn("search_file_index", "Search indexed files across pi, pc, phone; pass refresh_bucket='downloads'|'whatsapp' for live folder refresh.", {"query": {"type": "string"}, "device": {"type": "string"}, "bucket": {"type": "string"}, "refresh_bucket": {"type": "string"}}),
            _fn("read_document", "Extract text/images from PDF, DOCX, XLSX, PPTX, or code/text files (including /sdcard/... via ADB).", {"path": {"type": "string"}}, ["path"]),
            _fn("analyze_image", "Analyze a screenshot or image file using vision.", {"path": {"type": "string"}, "file_id": {"type": "string"}}),
            _fn("list_phone_files", "List files on Galaxy S24 via ADB.", {"path": {"type": "string"}}, ["path"]),
            _fn("web_search", "Run a grounded web search.", {"query": {"type": "string"}}, ["query"]),
            _fn("ups_servo_control", "Toggle/turn on Pi UPS power relay for PC.", {}),
            _fn("get_phone_network_info", "Get Galaxy S24 Wi-Fi/Tailscale IP and network info.", {}),
            _fn("phone_action", "Execute live UI action on Galaxy S24 (accessibility_app_control, whatsapp_ui_read_reply, read_notifications).", {"action": {"type": "string"}, "goal": {"type": "string"}}, ["action", "goal"]),
            _fn("push_file_to_pc", "Upload a file/screenshot from Pi (or /sdcard/... via ADB) to Windows PC and optionally open it on the PC monitor.", {"path": {"type": "string"}, "show_on_monitor": {"type": "boolean"}, "target_dir": {"type": "string", "description": "'' or 'desktop'"}}, ["path"]),
            _fn("pc_edit", "Guarded PC file edit (F:\\BRO\\jarvis-pc or BRO_Workspace): creates .bak, applies edit, runs py_compile for .py, and rolls back automatically on failure.", {"path": {"type": "string"}, "target": {"type": "string"}, "replacement": {"type": "string"}, "new_content": {"type": "string"}}, ["path"]),
            _fn("pc_action", "Execute action on Windows PC worker OR laptop worker (launch_desktop_apps, pc_screenshots, pc_file_ops, read_document, pc_edit, shutdown_pc). Optional device='pc' (stark desktop) or 'laptop' (srini laptop); default auto-picks whichever is online.", {"action": {"type": "string"}, "params": {"type": "object"}, "device": {"type": "string", "description": "'pc' | 'laptop' | '' (auto)"}}, ["action"]),
            _fn("push_file_to_phone", "Send a Pi file (e.g. /home/tony/ups_on.py or /home/tony/shared/...) directly as an attachment into the phone chat.", {"path": {"type": "string"}}, ["path"]),
            _fn("save_skill", "Save or update a reusable skill playbook in brain/skills/<name>.md and broadcast brain_updated.", {"name": {"type": "string"}, "description": {"type": "string"}, "triggers": {"type": "array", "items": {"type": "string"}}, "instructions": {"type": "string"}}, ["name", "description", "instructions"]),
            _fn("manage_user_rule", "Add or delete a persistent rule in brain/user.md ONLY when explicitly requested.", {"rule_action": {"type": "string", "enum": ["add", "delete"]}, "rule_text": {"type": "string"}}, ["rule_action", "rule_text"]),
            _fn("list_mcp_tools", "List installed Claude/AGY-compatible MCP servers (omit server) or list the tools of one server from mcp_servers.json.", {"server": {"type": "string"}}),
            _fn("call_mcp_tool", "Invoke a tool on an installed stdio MCP server configured in mcp_servers.json.", {"server": {"type": "string"}, "tool": {"type": "string"}, "arguments": {"type": "object"}}, ["server", "tool"]),
            _fn("install_mcp_server", "Persistently register a Claude/AGY-compatible stdio MCP server into /home/tony/bro-pi/mcp_servers.json (clone/install repo dependencies via run_pi_command first if given a GitHub URL).", {"name": {"type": "string"}, "command": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}}, "env": {"type": "object"}}, ["name", "command"]),
        ]

    async def _run_unified_deepseek_loop(
        self,
        message: str,
        session_id: str,
        turn_id: str,
        max_steps: int = 25,
        provider: str = "deepseek",
    ) -> dict[str, Any]:
        """Single-model closed-loop tool-calling harness (Read -> Plan -> Execute -> Observe/Validate -> Retry)."""
        history = self.agent._load_clean_history(session_id, limit=6)
        hist_msgs: list[dict[str, Any]] = []
        for item in history:
            role = getattr(item, "role", "user")
            r_mapped = "assistant" if role in ("model", "assistant") else "user"
            parts = [getattr(p, "text", "") for p in (getattr(item, "parts", None) or []) if getattr(p, "text", None)]
            txt = " ".join(parts).strip()
            if txt:
                hist_msgs.append({"role": r_mapped, "content": txt[:600]})

        reg = self.registry.snapshot(active_provider="deepseek")
        recent_arts = self.agent.bro_db.get_recent_artifacts(limit=5, session_id=session_id)
        now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST (%A)")
        sys_inst = self.agent._build_system_instruction(query=message, session_id=session_id)
        try:
            _pb = _fts_playbook_block() if _fts_playbook_block else ""
        except Exception:
            _pb = ""
        _fts_playbook_section = ("\n" + _pb + "\n") if _pb else ""
        sys_prompt = f"""{sys_inst}

[UNIFIED CLOSED-LOOP HARNESS]
Current Time: {now_ist}
Live Device Registry & MODEL_PROFILE:
{json.dumps(reg, ensure_ascii=False)}
Recent Artifacts:
{json.dumps(recent_arts, ensure_ascii=False)}
{_fts_playbook_section}

Operating Rules:
1. You are in a closed-loop tool-calling harness (max {max_steps} steps). Observe every tool result directly before answering.
2. For bro_state.db SQLite queries/updates/deletes, the ONLY Pi DB is `/home/tony/bro-pi/bro_state.db` (`plans`: `plan_id, title, event_time, source, status, conflict_with, details_json, reminded, created_at`; `memories`: `id, key, value, category, source_agent, updated_at`).
3. If a tool fails (SQLite error, syntax error, empty search), inspect (`PRAGMA table_info`, `ls`, `refresh_bucket`), fix your command (use `python3 << 'EOF'` heredoc for complex scripts), and re-verify before replying.
4. NEVER claim an action succeeded unless the tool returned `status == "ok"` and verified the change.
5. NEVER stop mid-task or reply "I will check X next" / "அடுத்து X-ல பார்க்கிறேன்" — finish ALL tool calls in this turn before replying.
6. Keep final voice/chat replies concise, natural, and in the user's language (Tamil or English).
7. Long-running commands (tsc, builds, scans, batch scripts > ~30s): use `run_pi_background` then `poll_pi_background` instead of `run_pi_command`.
8. MULTI-ITEM / MULTI-STEP JOBS (auto-batch rule): Whenever a request involves processing, auditing, editing, or fixing 3 or more items/files/endpoints/pages OR will clearly exceed ~60s across multiple turns, DO NOT ask 'start பண்ணட்டுமா?' and DO NOT try to cram everything into one turn. Immediately decompose it into concrete item commands and call `start_batch_job(title, goal, items, verify_cmd, workdir)` right away, then tell the user it is running in the background and will auto-notify them upon completion."""

        convo: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        convo.extend(hist_msgs)
        convo.append({"role": "user", "content": message})

        llm_wrapper: DeepSeekClient = self._llm_for_provider(provider)
        client = llm_wrapper._get_client()
        tools = self._unified_tools_schema()
        step_results: dict[int, dict[str, Any]] = {}
        err_counts: dict[str, int] = {}
        import re
        step_seq = 0
        final_reply = ""
        promise_nudges = 0
        promise_re = re.compile(
            r"(i will check|i'll check|let me check|next i will|checking now|will check next|next turn|அடுத்து\b|அடுத்த turn|நிலுவை|தேடுறேன்|பார்க்கிறேன்|செக் பண்றேன்|இன்னும் incomplete|இன்னும் முடியல|இன்னும் முடியவில்லை|remaining work|still pending)",
            re.IGNORECASE,
        )
        claim_re = re.compile(
            r"(பண்ணிட்டேன்|ஆயிடுச்சு|ஆகிடுச்சு|முடிஞ்சிடுச்சு|முடிந்தது|சேவ் ஆயிடுச்சு|commit\s*ஆயிடுச்சு|"
            r"schedule\s*பண்ணிட்டேன்|fix\s*பண்ணிட்டேன்|start\s*ஆயிடுச்சு|"
            r"\b(done|completed|committed|fixed|scheduled|started|saved|created|updated|deleted|deployed|pushed|applied|installed|restarted)\b)",
            re.IGNORECASE,
        )
        claim_nudges = 0
        perm_nudges = 0
        perm_re = re.compile(
            r"(பண்ணட்டுமா|செய்யட்டுமா|தொடரட்டுமா|ஆரம்பிக்கட்டுமா|start\s*பண்ணட்டுமா|"
            r"shall\s+i\b|should\s+i\b|want\s+me\s+to|do\s+you\s+want\s+me|"
            r"ok\s*va\??|சொல்லுங்க)",
            re.IGNORECASE,
        )
        import difflib as _difflib
        _norm_txt = lambda t: " ".join(str(t or "").lower().split())
        said_replies: list[str] = [m.get("content", "") for m in hist_msgs if m.get("role") == "assistant" and m.get("content")][-2:]
        dup_nudges = 0

        def _any_ok_step() -> bool:
            return any(
                not (isinstance(r, dict) and r.get("status") != "ok")
                for r in step_results.values()
            )

        current_status = ["Analyzing your request now"]
        _hb_stop = asyncio.Event()

        async def _status_heartbeat() -> None:
            while not _hb_stop.is_set():
                try:
                    await asyncio.wait_for(_hb_stop.wait(), timeout=45.0)
                    return
                except asyncio.TimeoutError:
                    if _hb_stop.is_set():
                        return
                    try:
                        await self.agent.emit_live_step(
                            session_id,
                            current_status[0],
                            status="running",
                            detail="Still working (45s update)",
                            job_id=f"{turn_id}:hb",
                        )
                        if not _hb_stop.is_set():
                            await self.agent.ws_hub.send_to(
                                "phone",
                                {
                                    "type": "status_speak",
                                    "session_id": session_id,
                                    "turn_id": turn_id,
                                    "message": current_status[0],
                                    "speak": True,
                                },
                            )
                    except Exception:
                        pass

        _hb_task = asyncio.create_task(_status_heartbeat())

        for round_idx in range(max_steps):
            kwargs: dict[str, Any] = {
                "model": llm_wrapper.MODEL_ID,
                "messages": convo,
                "tools": tools,
                "max_tokens": 4096,
                "temperature": 0.2,
            }
            if provider != "nvidia":
                kwargs["reasoning_effort"] = "low"
                kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
            resp = await asyncio.to_thread(client.chat.completions.create, **kwargs)
            try:
                _u = getattr(resp, "usage", None)
                if _u is not None:
                    _in = int(getattr(_u, "prompt_tokens", 0) or 0)
                    _out = int(getattr(_u, "completion_tokens", 0) or 0)
                    _cached = int(getattr(_u, "prompt_cache_hit_tokens", 0) or 0)
                    if not _cached:
                        _det = getattr(_u, "prompt_tokens_details", None)
                        _cached = int(getattr(_det, "cached_tokens", 0) or 0) if _det is not None else 0
                    if _in or _out:
                        self.agent.state.record_usage(
                            llm_wrapper.MODEL_ID,
                            _in,
                            _out,
                            source=f"hub_{provider}",
                            cached_tokens=_cached,
                            provider=provider,
                        )
            except Exception:
                pass
            msg = resp.choices[0].message
            tool_calls = getattr(msg, "tool_calls", None) or []
            if not tool_calls:
                draft = (getattr(msg, "content", None) or "").strip()
                if draft and dup_nudges < 2 and round_idx < max_steps - 1:
                    _d = _norm_txt(draft)
                    _is_dup = any(
                        _difflib.SequenceMatcher(None, _d, _norm_txt(prev)).ratio() >= 0.90
                        for prev in said_replies if prev
                    )
                    if _is_dup:
                        dup_nudges += 1
                        convo.append({"role": "assistant", "content": draft})
                        convo.append({
                            "role": "user",
                            "content": "You already gave this exact reply earlier. Do NOT repeat it. Take a DIFFERENT approach: run a new tool call that makes real progress, or report a concrete new blocker with the exact error text.",
                        })
                        continue
                if promise_nudges < 2 and round_idx < max_steps - 1 and draft and promise_re.search(draft):
                    promise_nudges += 1
                    convo.append({"role": "assistant", "content": draft})
                    convo.append({
                        "role": "user",
                        "content": "Do NOT stop or say 'I will check next'. Execute the next tool call RIGHT NOW and only reply once you have the verified final answer.",
                    })
                    continue
                if draft and "DSML" in draft and round_idx < max_steps - 1:
                    convo.append({"role": "assistant", "content": "Attempted invalid XML tool call."})
                    convo.append({
                        "role": "user",
                        "content": "Do NOT output raw DSML/XML tool tags in text. Call the proper JSON tool function (e.g. phone_action, run_pi_command, search_file_index) directly.",
                    })
                    continue
                if (not _any_ok_step()) and claim_nudges < 2 and round_idx < max_steps - 1 and draft and claim_re.search(draft):
                    claim_nudges += 1
                    convo.append({"role": "assistant", "content": draft})
                    convo.append({
                        "role": "user",
                        "content": "STOP: you made ZERO tool calls this turn, so NOTHING was actually executed. You must NOT claim any action succeeded. Either call the required tool(s) NOW, or reply honestly that nothing was executed yet.",
                    })
                    continue
                if perm_nudges < 2 and round_idx < max_steps - 1 and draft and perm_re.search(draft):
                    perm_nudges += 1
                    convo.append({"role": "assistant", "content": draft})
                    convo.append({
                        "role": "user",
                        "content": "Do NOT ask the user for permission to continue. The user already told you to proceed. Call the next tool RIGHT NOW and finish the work; only ask for confirmation for irreversible/financial actions (payment, checkout, deleting data, sending money).",
                    })
                    continue
                if draft:
                    said_replies.append(draft)
                final_reply = draft
                break

            assistant_entry: dict[str, Any] = {
                "role": "assistant",
                "content": getattr(msg, "content", None) or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in tool_calls
                ],
            }
            rc = getattr(msg, "reasoning_content", None)
            if rc is not None:
                assistant_entry["reasoning_content"] = rc
            convo.append(assistant_entry)

            for tc in tool_calls:
                step_seq += 1
                tname = tc.function.name
                try:
                    targs = json.loads(tc.function.arguments or "{}")
                except Exception:
                    targs = {}

                rc_snippet = " ".join(str(rc or "").split())[:140]
                arg_preview = ", ".join(f"{k}={str(v)[:40]}" for k, v in (targs or {}).items())[:120]
                step_detail = f"{rc_snippet} ({arg_preview})" if rc_snippet and arg_preview else (rc_snippet or arg_preview)
                step_job_id = f"{turn_id}:{step_seq}"
                _tool_labels = {
                    "run_pi_command": "Running Pi shell command",
                    "run_pi_background": "Starting background Pi command",
                    "poll_pi_background": "Checking background job log",
                    "start_batch_job": "Launching checkpointed batch worker",
                    "get_batch_status": "Checking batch job progress",
                    "stop_batch_job": "Stopping running batch job",
                    "get_agenda": "Reading today's agenda plans",
                    "create_reminder": "Saving new reminder now",
                    "schedule_watch_job": "Scheduling watch follow-up job",
                    "get_spend_summary": "Summarizing recent spend records",
                    "get_llm_cost": "Checking LLM API cost",
                    "get_health_summary": "Checking daily health stats",
                    "query_whatsapp_notifications": "Searching WhatsApp notification log",
                    "search_file_index": "Searching indexed device files",
                    "read_document": "Reading attached document text",
                    "analyze_image": "Analyzing image with vision",
                    "list_phone_files": "Listing Galaxy S24 folder",
                    "web_search": "Searching the web now",
                    "ups_servo_control": "Toggling Pi UPS relay",
                    "get_phone_network_info": "Checking phone network status",
                    "phone_action": "Controlling Galaxy S24 screen",
                    "push_file_to_pc": "Sending file to Windows PC",
                    "pc_edit": "Editing file on Windows PC",
                    "pc_action": "Running Windows PC action",
                    "push_file_to_phone": "Sending file to Galaxy S24",
                    "save_skill": "Saving reusable brain skill",
                    "manage_user_rule": "Updating persistent user rule",
                    "list_mcp_tools": "Listing installed MCP tools",
                    "call_mcp_tool": "Running external MCP tool",
                    "install_mcp_server": "Installing new MCP server",
                }
                short_status = _tool_labels.get(tname, f"Executing {tname.replace('_', ' ')}")
                current_status[0] = short_status
                try:
                    await self.agent.emit_live_step(session_id, short_status, status="running", detail=step_detail, job_id=step_job_id)
                except Exception:
                    pass

                if tname == "save_skill":
                    import re as _re
                    raw_name = str(targs.get("name") or "custom_skill").strip().lower()
                    slug = _re.sub(r"[^a-z0-9_]+", "_", raw_name).strip("_") or "custom_skill"
                    desc = str(targs.get("description") or slug).strip()
                    trigs = targs.get("triggers") if isinstance(targs.get("triggers"), list) else []
                    inst = str(targs.get("instructions") or "").strip()
                    trig_yaml = "\n".join(f"  - {str(x).strip()}" for x in trigs if str(x).strip()) or f"  - {slug.replace('_', ' ')}"
                    md = f"---\nname: {slug}\ndescription: {desc}\ndevice: pi\ntriggers:\n{trig_yaml}\n---\n# {slug}\n{inst}\n"
                    res_w = self.agent.brain.write_file(f"skills/{slug}.md", md)
                    await self.agent.ws_hub.broadcast_brain_updated(res_w["path"], res_w["manifest"])
                    tres = {"status": "ok", "data": {"saved_skill": f"skills/{slug}.md", "sha256": res_w.get("sha256")}}
                elif tname == "manage_user_rule":
                    ra = str(targs.get("rule_action") or "none").lower()
                    rt = str(targs.get("rule_text") or "").strip()
                    cur = self.agent.brain.read_file("user.md") or ""
                    if ra == "add" and rt and rt not in cur:
                        res_w = self.agent.brain.write_file("user.md", cur.rstrip() + f"\n- {rt}\n")
                        await self.agent.ws_hub.broadcast_brain_updated(res_w["path"], res_w["manifest"])
                        tres = {"status": "ok", "data": {"added_rule": rt}}
                    elif ra == "delete" and rt:
                        kept = [ln for ln in cur.splitlines() if rt.lower() not in ln.lower()]
                        res_w = self.agent.brain.write_file("user.md", "\n".join(kept).rstrip() + "\n")
                        await self.agent.ws_hub.broadcast_brain_updated(res_w["path"], res_w["manifest"])
                        tres = {"status": "ok", "data": {"deleted_matching": rt}}
                    else:
                        tres = {"status": "ok", "data": {"noop": True}}
                else:
                    if tname == "phone_action":
                        dev = "phone_s24"
                        act = str(targs.get("action") or "accessibility_app_control")
                        prm = {"goal": targs.get("goal") or message}
                    elif tname == "pc_action":
                        dev = "pc_worker"
                        act = str(targs.get("action") or "pc_file_ops")
                        prm = dict(targs.get("params")) if isinstance(targs.get("params"), dict) else {}
                        if targs.get("device"):
                            prm["device"] = str(targs.get("device"))
                    else:
                        dev = "pi_bro"
                        act = tname
                        prm = targs
                    tres = await self._execute_step(
                        {"id": step_seq, "device": dev, "action": act, "params": prm},
                        session_id,
                        turn_id,
                        message,
                    )

                step_results[step_seq] = tres
                step_ok = not (isinstance(tres, dict) and tres.get("status") != "ok")
                done_detail = ""
                if isinstance(tres, dict):
                    done_detail = str(tres.get("error_code") or tres.get("message") or tres.get("data") or "")[:140]
                try:
                    await self.agent.emit_live_step(
                        session_id,
                        f"Step {step_seq}: {tname}",
                        status="completed" if step_ok else "error",
                        detail=done_detail or ("Done" if step_ok else "Failed"),
                        job_id=step_job_id,
                    )
                except Exception:
                    pass
                await self._fts_note_outcome(tname, targs, tres)
                if isinstance(tres, dict) and tres.get("status") != "ok":
                    sig = f"{tname}:{tres.get('error_code')}:{str(tres.get('data'))[:80]}"
                    err_counts[sig] = err_counts.get(sig, 0) + 1
                    if err_counts[sig] >= 2:
                        tres = dict(tres)
                        tres["SAME_ERROR_BREAKER"] = "This exact error occurred twice. Try a completely different approach or stop and report the exact blocker."

                convo.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(tres, default=str, ensure_ascii=False)[:6000],
                })

        doc_images = self._turn_doc_images.pop(turn_id, []) if turn_id else []
        if not final_reply or doc_images:
            # Final tool-less summary (and multimodal vision pass if images were extracted)
            summary_user = message if not doc_images else f"Based on the tool results and attached image(s), answer: {message}"
            if doc_images:
                convo.append({"role": "user", "content": build_user_multimodal_content(summary_user, doc_images)})
            else:
                convo.append({"role": "user", "content": "Provide the final concise response now based strictly on the verified tool results above."})
            final_reply = await asyncio.to_thread(
                llm_wrapper.chat_text,
                convo,
                thinking=False,
                reasoning_effort=None,
                temperature=0.3,
                stream=bool(doc_images),
            )
            if not (final_reply or "").strip() and step_results and getattr(self.agent, "client", None):
                try:
                    compact_steps = json.dumps(step_results, default=str, ensure_ascii=False)[:8000]
                    gem_prompt = (
                        f"User request: {message}\n\n"
                        f"Executed tool results (JSON):\n{compact_steps}\n\n"
                        "Write a concise 2-4 bullet human summary (in the user's language) stating what succeeded and any exact blocker/error. "
                        "Do NOT print 'Step 1', 'Step 2', raw stdout, or JSON."
                    )
                    gem_resp = await asyncio.to_thread(
                        self.agent._generate_content_with_retry,
                        model=self.agent.config.gemini_model,
                        contents=gem_prompt,
                    )
                    gem_txt = (getattr(gem_resp, "text", None) or "").strip()
                    if gem_txt:
                        final_reply = gem_txt
                except Exception as exc:
                    logger.warning("Gemini fallback summary failed: %s", exc)

        _hb_stop.set()
        _hb_task.cancel()
        if turn_id:
            self._is_watch_followup_turn.pop(turn_id, None)
        cits = self.agent._turn_citations.pop(turn_id, []) if turn_id else []
        imgs = self.agent._turn_images.pop(turn_id, []) if turn_id else []
        atts = self.agent._turn_attachments.pop(turn_id, []) if turn_id else []
        if (not _any_ok_step()) and final_reply and claim_re.search(final_reply):
            final_reply = "⚠️ No tool was executed this turn — nothing was actually changed.\n\n" + final_reply
        if final_reply and ("DSML" in final_reply):
            import re as _re
            final_reply = _re.sub(r"<[｜|]DSML[｜|].*$", "", final_reply, flags=_re.DOTALL).strip()
        try:
            self.agent.bro_db.auto_title_session(session_id, message, final_reply)
        except Exception:
            pass
        return {
            "ok": True,
            "reply": final_reply or self._format_safe_fallback_reply(step_results),
            "estimated_inr": 0.0,
            "citations": cits,
            "images": imgs,
            "attachments": atts,
            "step_results": step_results,
        }

    async def handle_chat(self, message: str, session_id: str, turn_id: str, llm_provider: str | None = None, attachment_ids: list[str] | None = None, is_watch_followup: bool = False) -> dict[str, Any]:
        provider = (llm_provider or self.agent.bro_db.get_llm_provider() or "gemini").strip().lower()
        if provider == "on_device":
            provider = "gemini"
        if provider == "nimotron":
            provider = "nvidia"
        self._active_provider = provider
        if attachment_ids:
            return await self._handle_attached_turn(message, attachment_ids, provider, session_id=session_id)
        if not is_watch_followup:
            import re as _gre
            _clean = _gre.sub(r"[^a-zA-Z\s\u0B80-\u0BFF]", "", (message or "")).strip().lower()
            _clean = " ".join(_clean.split())
            _instant_replies = {
                "hi": "Hi Srini! How can I help?",
                "hii": "Hi Srini! How can I help?",
                "hello": "Hello Srini! How can I help?",
                "hey": "Hey Srini! What do you need?",
                "hey bro": "Hey Srini! Ready when you are.",
                "hi bro": "Hi Srini! Ready when you are.",
                "vanakkam": "வணக்கம் ஸ்ரீனி! என்ன உதவி வேணும்?",
                "good morning": "Good morning Srini! What's on your list today?",
                "good afternoon": "Good afternoon Srini! How can I help?",
                "good evening": "Good evening Srini! How can I help?",
                "good night": "Good night Srini! Rest well.",
                "thanks": "Anytime, Srini!",
                "thank you": "Anytime, Srini!",
                "nandri": "எப்போதும் உதவ ரெடி, ஸ்ரீனி!",
                "bye": "Bye Srini! Ping me anytime.",
                "bye bye": "Bye Srini! Catch you later.",
                "see you": "See you later, Srini!",
            }
            if _clean in _instant_replies:
                return {
                    "ok": True,
                    "reply": _instant_replies[_clean],
                    "estimated_inr": 0.0,
                    "citations": [],
                    "images": [],
                    "attachments": [],
                    "step_results": {},
                }
        if turn_id and is_watch_followup:
            self._is_watch_followup_turn[turn_id] = True
        if provider in ("deepseek", "nvidia"):
            try:
                return await self._run_unified_deepseek_loop(message, session_id, turn_id, provider=provider)
            except DeepSeekConfigError as exc:
                return {"ok": False, "reply": "", "error": str(exc)}
            except Exception as exc:
                if "AuthenticationError" in type(exc).__name__ or "401" in str(exc):
                    return {"ok": False, "reply": "", "error": f"{provider.upper()} API authentication failed (401): {exc}"}
                raise
        try:
            plan = await self._plan_turn(message, session_id)
        except DeepSeekConfigError as exc:
            return {"ok": False, "reply": "", "error": str(exc)}
        except Exception as exc:
            if "AuthenticationError" in type(exc).__name__ or "401" in str(exc):
                return {"ok": False, "reply": "", "error": f"DeepSeek API authentication failed (401): {exc}"}
            raise
        rule_action = str(plan.get("rule_action") or ("add" if plan.get("is_persistent_rule") else "none")).strip().lower()
        if rule_action == "add":
            msg_low = message.lower()
            explicit_kw = any(k in msg_low for k in ("always", "from now on", "save this rule", "save rule", "remember to always", "இனிமேல்", "எப்பவும்", "rule", "ரூல்"))
            one_off_cancel = any(k in msg_low for k in ("right now", "this time", "don't take", "stop", "skip", "வேண்டாம்")) and not explicit_kw
            if not explicit_kw or one_off_cancel:
                rule_action = "none"
        if (plan.get("is_persistent_rule") or rule_action in ("add", "delete")) and rule_action != "none" and plan.get("rule_text"):
            rule = str(plan["rule_text"]).strip()
            cur = self.agent.brain.read_file("user.md") or ""
            if rule_action == "delete":
                protected_prefixes = (
                    "- Name:", "- Primary Devices:", "- Phone:", "- Hub:",
                    "- Workstation:", "- Languages:", "- Preferences:",
                    "- Keep voice", "- Never invent",
                )
                stop_words = {"the", "rule", "saved", "delete", "remove", "dont", "don't", "respond", "reply", "always", "only", "that", "from", "user"}
                kws = [w.strip(".,'\"`:;!?").lower() for w in rule.split() if len(w.strip(".,'\"`:;!?")) >= 3 and w.strip(".,'\"`:;!?").lower() not in stop_words]
                kept: list[str] = []
                removed: list[str] = []
                for ln in cur.splitlines():
                    s = ln.strip()
                    if s.startswith("- ") and not any(s.startswith(p) for p in protected_prefixes):
                        low = s.lower()
                        if rule.lower() in low or (kws and any(k in low for k in kws)):
                            removed.append(s[2:].strip())
                            continue
                    kept.append(ln)
                if removed:
                    res = self.agent.brain.write_file("user.md", "\n".join(kept).rstrip() + "\n")
                    await self.agent.ws_hub.broadcast_brain_updated(res["path"], res["manifest"])
                    reply_msg = f"Deleted rule(s) from `brain/user.md`: {'; '.join(removed)}"
                else:
                    reply_msg = f"No matching custom rule found in `brain/user.md` for: {rule}"
                return {
                    "ok": True,
                    "reply": reply_msg,
                    "estimated_inr": 0.0,
                    "citations": [],
                    "images": [],
                    "attachments": [],
                    "plan": plan,
                }
            if rule and rule not in cur:
                res = self.agent.brain.write_file("user.md", cur.rstrip() + f"\n- {rule}\n")
                await self.agent.ws_hub.broadcast_brain_updated(res["path"], res["manifest"])
            return {
                "ok": True,
                "reply": f"Saved rule to `brain/user.md`: {rule}",
                "estimated_inr": 0.0,
                "citations": [],
                "images": [],
                "attachments": [],
                "plan": plan,
            }

        async def _run_steps_batch(batch_steps: list[dict[str, Any]], offset: int = 0) -> dict[int, dict[str, Any]]:
            batch_res: dict[int, dict[str, Any]] = {}
            for idx, step in enumerate(batch_steps):
                raw_sid = int(step.get("id") or (idx + 1))
                sid = offset + raw_sid
                deps = step.get("depends_on") or []
                dep_failed = [d for d in deps if batch_res.get(offset + int(d), {}).get("status") != "ok"]
                if dep_failed:
                    batch_res[sid] = {"status": "error", "error_code": "dependency_failed", "data": f"Skipped because step(s) {dep_failed} failed."}
                    continue
                batch_res[sid] = await self._execute_step(step, session_id, turn_id, message)
                await self._fts_note_outcome(str(step.get("action") or "unknown"), step.get("params"), batch_res[sid])
            return batch_res

        _fast_read_actions = {
            "answer_directly", "get_agenda", "get_spend_summary", "get_llm_cost", "get_health_summary",
            "query_whatsapp_notifications", "create_reminder",
            "schedule_watch_job", "ups_servo_control",
            "get_phone_network_info", "web_search",
        }

        def _needs_validate_or_replan(
            batch_res: dict[int, dict[str, Any]],
            batch_steps: list[dict[str, Any]],
            round_num: int,
        ) -> bool:
            if not batch_steps or not batch_res:
                return False
            # Replan only when a step actually failed (and the device is not offline)
            for r in batch_res.values():
                if isinstance(r, dict) and r.get("status") != "ok":
                    return r.get("error_type") != "DEVICE_OFFLINE"
            return False

        steps = plan.get("steps") or []
        direct_reply = str(plan.get("direct_reply") or "").strip()
        is_direct_only = (
            bool(direct_reply)
            and (
                not steps
                or (len(steps) == 1 and str(steps[0].get("action") or "") == "answer_directly")
            )
        )
        if is_direct_only:
            if turn_id:
                self._is_watch_followup_turn.pop(turn_id, None)
            return {
                "ok": True,
                "reply": direct_reply,
                "estimated_inr": 0.0,
                "citations": [],
                "images": [],
                "attachments": [],
                "plan": plan,
                "step_results": {},
            }

        results: dict[int, dict[str, Any]] = await _run_steps_batch(steps, offset=0)
        trace: list[dict[str, Any]] = [{"round": 1, "steps": steps, "results": results}]

        max_replan_rounds = 2  # 1 initial + up to 2 recovery rounds = 3 total attempts (fits 70s client timeout)
        for r_idx in range(1, max_replan_rounds + 1):
            last_round = trace[-1]
            if not _needs_validate_or_replan(last_round["results"], last_round["steps"], r_idx):
                break
            try:
                await self.agent.emit_live_step(
                    session_id,
                    f"Re-planning after step issue (attempt {r_idx}/{max_replan_rounds})...",
                    status="running",
                )
            except Exception:
                pass
            replan = await self._replan_turn(message, session_id, trace, r_idx)
            next_steps = replan.get("steps") or []
            if not next_steps:
                break
            offset = r_idx * 100
            next_res = await _run_steps_batch(next_steps, offset=offset)
            results.update(next_res)
            trace.append({"round": r_idx + 1, "steps": next_steps, "results": next_res})

        runtime_cfg = self.registry.snapshot(active_provider=provider).get("runtime_config", {})
        summary_prompt = f"""User Request: {message}
Runtime Config: {json.dumps(runtime_cfg, ensure_ascii=False)}
Plan: {json.dumps(plan, ensure_ascii=False)}
Step Results (Truth ACKs): {json.dumps(results, default=str, ensure_ascii=False)[:7000]}

Write a concise, honest, natural reply in the user's language (Tamil or English).
Rules:
- Report ONLY facts present in Runtime Config or Step Results.
- If the user asked about the active model, provider, max tool steps, or settings, answer directly from Runtime Config.
- NEVER tell the user a device is offline or ask them to turn on PC/UPS UNLESS `error_type == "DEVICE_OFFLINE"`.
- For `EXECUTION_TIMEOUT`, `INVALID_PATH`, or `CONTRACT_ERROR`, explain the exact cause and next step clearly (the device IS online).
- NEVER say 'I will check X next' or 'அடுத்து X-ல பார்க்கிறேன்' — there is NO background continuation after this reply. Summarize only what was already checked and found.
- NEVER ask the user for permission to continue a read-only search/lookup or a code-edit batch (e.g. 'தொடர்ந்து சர்ச் பண்ணட்டுமா?', 'start பண்ணட்டுமா?'). Only ask confirmation for irreversible/financial actions."""
        cfg = types.GenerateContentConfig(
            system_instruction=self.agent._build_system_instruction(query=message, session_id=session_id),
            temperature=0.3,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        doc_images = self._turn_doc_images.pop(turn_id, []) if turn_id else []
        try:
            if provider == "deepseek":
                user_msg_content = build_user_multimodal_content(summary_prompt, doc_images)
                reply = await asyncio.to_thread(
                    self.deepseek.chat_text,
                    [
                        {"role": "system", "content": self.agent._build_system_instruction(query=message, session_id=session_id)},
                        {"role": "user", "content": user_msg_content},
                    ],
                    thinking=False,
                    reasoning_effort=None,
                    temperature=0.3,
                    stream=bool(doc_images),
                )
            else:
                import base64
                parts = [types.Part.from_text(text=summary_prompt)]
                for im in doc_images:
                    parts.append(types.Part.from_bytes(data=base64.b64decode(im["b64"]), mime_type=im.get("mime") or "image/jpeg"))
                resp = await asyncio.to_thread(
                    self.agent._generate_content_with_retry,
                    model=self.agent.config.gemini_model,
                    contents=[types.Content(role="user", parts=parts)],
                    config=cfg,
                )
                reply = (getattr(resp, "text", None) or "").strip()
        except Exception as exc:
            logger.warning("FINAL_SUMMARY_FAILED: %s: %s", type(exc).__name__, exc)
            reply = ""

        if not reply:
            logger.warning("FINAL_SUMMARY_EMPTY -> using _format_safe_fallback_reply (steps=%d)", len(results))
            reply = self._format_safe_fallback_reply(results)

        if turn_id:
            self._is_watch_followup_turn.pop(turn_id, None)
        cits = self.agent._turn_citations.pop(turn_id, []) if turn_id else []
        imgs = self.agent._turn_images.pop(turn_id, []) if turn_id else []
        atts = self.agent._turn_attachments.pop(turn_id, []) if turn_id else []
        return {
            "ok": True,
            "reply": reply,
            "estimated_inr": 0.0,
            "citations": cits,
            "images": imgs,
            "attachments": atts,
            "plan": plan,
            "step_results": results,
        }

    @staticmethod
    def _format_safe_fallback_reply(results: dict[int, dict[str, Any]]) -> str:
        """Return only the last meaningful result or blocker without dumping Step 1/Step 2 lines."""
        if not results:
            return "No steps were executed. Please try rephrasing your request."
        last_ok = ""
        last_err = ""
        for _, res in results.items():
            if not isinstance(res, dict):
                continue
            status = str(res.get("status") or "unknown")
            err = str(res.get("error_code") or "").strip()
            data = res.get("data")
            if isinstance(data, dict):
                snippet = str(data.get("output") or data.get("reply") or data.get("note") or data.get("error") or "").strip()
            else:
                snippet = str(data or "").strip()
            if snippet.startswith("{") or snippet.startswith("[") or "```" in snippet:
                snippet = ""
            snippet = " ".join(snippet.split())[:220]
            if status == "ok" and snippet:
                last_ok = snippet
            elif status != "ok":
                reason = err or "failed"
                last_err = f"{reason}: {snippet}" if snippet else reason
        if last_ok:
            return last_ok
        if last_err:
            return f"Blocked ({last_err})"
        return "Task finished, but no summary text was generated."
