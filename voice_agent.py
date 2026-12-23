"""Pure voice-to-voice Bro Pi Primary Agent (gemini-3.8-live + gemini-3.8-flash / 3.5-flash-lite)."""

from __future__ import annotations

import array
import asyncio
import logging
import math
import os
import re
import subprocess
import time
from typing import Any, Callable

from google import genai
from google.genai import types

from config import PiConfig, get_config
from pc_bridge import PCBridge
from pi_files import PiFileTools, PiSafetyError
from pi_scheduler import PiScheduler
from pi_state import PiStateDB

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("bro-pi-voice")

_DESTRUCTIVE_TASK_RE = re.compile(
    r"\b(delete|remove|rm\s+-|wipe|format|shutdown|reboot|poweroff|kill)\b",
    re.IGNORECASE,
)


def compute_ac_rms_s16(pcm_bytes: bytes) -> float:
    """Compute DC-removed RMS amplitude for 16-bit little-endian mono PCM."""
    if len(pcm_bytes) < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[: len(pcm_bytes) - (len(pcm_bytes) % 2)])
    n = len(samples)
    if n == 0:
        return 0.0
    mean = sum(samples) / n
    sq_sum = sum((s - mean) * (s - mean) for s in samples)
    return math.sqrt(sq_sum / n)


class PipeWireAudioQueue:
    """Sequential 24kHz PCM playback drained by `pw-play --target=<bt_sink>`."""

    def __init__(self, target_sink: str) -> None:
        self.target_sink = target_sink
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._proc: asyncio.subprocess.Process | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._playing = False
        self._last_end_ts = 0.0

    @property
    def is_active_or_cooling(self) -> bool:
        if self._playing or not self.queue.empty():
            return True
        if self._last_end_ts <= 0.0:
            return False
        return (time.monotonic() - self._last_end_ts) < 0.35

    async def start(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._worker_task = asyncio.create_task(self._drain_loop(), name="pw-play-drain")

    async def enqueue(self, pcm24: bytes) -> None:
        if pcm24:
            self._playing = True
            await self.queue.put(pcm24)

    async def flush(self) -> None:
        """Clear queued audio and restart pw-play immediately for barge-in."""
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._playing = False
        self._last_end_ts = 0.0
        await self._stop_proc()

    async def _ensure_proc(self) -> asyncio.subprocess.Process:
        if self._proc is None or self._proc.returncode is not None:
            self._proc = await asyncio.create_subprocess_exec(
                "pw-cat",
                "--playback",
                "--raw",
                "--format=s16",
                "--rate=24000",
                "--channels=1",
                f"--target={self.target_sink}",
                "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        return self._proc

    async def _stop_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    async def _drain_loop(self) -> None:
        try:
            while True:
                chunk = await self.queue.get()
                if chunk is None:
                    break
                try:
                    self._playing = True
                    proc = await self._ensure_proc()
                    if proc.stdin is not None:
                        proc.stdin.write(chunk)
                        await proc.stdin.drain()
                except Exception as exc:
                    logger.warning("pw-play write error: %s", exc)
                    await self._stop_proc()
                finally:
                    if self.queue.empty():
                        self._playing = False
                        self._last_end_ts = time.monotonic()
        finally:
            await self._stop_proc()

    async def stop(self) -> None:
        await self.flush()
        await self.queue.put(None)
        if self._worker_task is not None:
            try:
                await asyncio.wait_for(self._worker_task, timeout=1.5)
            except Exception:
                self._worker_task.cancel()
            self._worker_task = None


class BroPiVoiceAgent:
    """Voice-first Bro Pi Primary Agent using gemini-3.8-live + Flash background worker."""

    def __init__(self, config: PiConfig | None = None) -> None:
        self.config = config or get_config()
        self.state = PiStateDB(self.config.db_path)
        self.files = PiFileTools(self.config)
        self.bridge = PCBridge(self.config, self.state)
        self.scheduler = PiScheduler(self.config, self.state, on_goal=self._run_proactive_check)
        self.client = (
            genai.Client(api_key=self.config.gemini_api_key, http_options={"api_version": "v1beta"})
            if self.config.gemini_api_key
            else None
        )
        self.audio_out = PipeWireAudioQueue(self.config.bt_sink)
        self._oww_model: object | None = None
        self._voiceprint_threshold = 0.75
        self._voiceprint_enabled = True

    @staticmethod
    def _init_wake_word_model() -> object | None:
        """Initialize openWakeWord pre-trained hey_jarvis ONNX model (supports 0.4.x and 0.5+)."""
        try:
            import glob
            import os as _os
            import openwakeword
            from openwakeword.model import Model

            try:
                model = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
            except TypeError:
                pkg_dir = _os.path.dirname(openwakeword.__file__)
                paths = sorted(glob.glob(_os.path.join(pkg_dir, "resources", "models", "*jarvis*.onnx")))
                model = Model(wakeword_model_paths=paths)
            logger.info("Initialized openWakeWord model 'hey_jarvis' (onnx): %s", list(model.models.keys()))
            return model
        except Exception as exc:
            logger.warning("openWakeWord 'hey_jarvis' initialization failed: %s", exc)
            return None

    # === Bluetooth Profile Management ===

    def _run_pactl(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={env['XDG_RUNTIME_DIR']}/bus")
        return subprocess.run(
            ["pactl", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    def is_bt_connected(self) -> bool:
        proc = self._run_pactl("list", "cards", "short")
        return self.config.bt_card in (proc.stdout or "")

    def set_bt_profile(self, profile: str) -> bool:
        proc = self._run_pactl("set-card-profile", self.config.bt_card, profile)
        if proc.returncode != 0:
            logger.warning("pactl set-card-profile %s failed: %s", profile, proc.stderr.strip())
            return False
        logger.info("Switched %s to profile=%s", self.config.bt_card, profile)
        return True

    # === Persona & Model Routing ===

    def _build_system_instruction(self) -> str:
        soul = (
            self.config.soul_path.read_text(encoding="utf-8")
            if self.config.soul_path.exists()
            else "You are Bro, a concise bilingual English/Tamil/Tanglish voice assistant on Raspberry Pi."
        )
        mems = self.state.recall_memory(limit=15)
        mem_lines = "\n".join(
            f"- [{m.get('category', 'fact')}] {m['key']}: {m['value']}" for m in mems
        )
        return (
            f"{soul}\n\n"
            "## Voice & Tool Rules\n"
            "- Speak like a real person talking, not a report. Use natural spoken sentences with normal rhythm and pauses.\n"
            "- Never read out bullet points, numbered lists, markdown, tables, or symbols. Say the content in plain speech.\n"
            "- Keep replies short (1-3 sentences) unless the user asks for detail.\n"
            "- You have full read/list/search access across the Raspberry Pi filesystem (`/`, `/home/tony`, `~/bro-pi`, USB drives) via `list_dir`, `navigate`, `search_files`, `read_file`, and `open_file`. Write/overwrite/delete actions remain gated.\n"
            "- Use `web_search` for live web facts, `remember_fact` / `recall_memory` / `forget_memory` for persistent memory, and `execute_deep_task` for multi-step or Windows PC jobs.\n"
            "- If the user asks to switch to text mode or CLI mode (e.g. 'switch to text mode'), call `switch_to_text_mode` immediately and say a brief confirmation.\n"
            "- For any destructive or system-altering action (deleting files, overwriting files, rebooting), ask the user for explicit confirmation first.\n"
            f"\n## Memories\n{mem_lines}"
        ).strip()

    def select_background_model(self) -> str:
        """Use gemini-3.8-flash unless daily spend exceeds 70% of DAILY_BUDGET_INR."""
        spend = self.state.get_daily_spend_inr()
        if spend >= 0.70 * self.config.daily_budget_inr:
            logger.info("Daily spend ₹%.2f >= 70%% budget; routing to %s", spend, self.config.gemini_fast_model)
            return self.config.gemini_fast_model
        return self.config.gemini_reasoning_model

    # === Background Reasoning & Tool Worker ===

    def web_search(self, query: str, max_results: int = 5) -> dict[str, Any]:
        """Run a grounded Google Search query using gemini-3.5-flash-lite and log usage."""
        q = query.strip()
        if not q:
            return {"ok": False, "error": "Empty search query."}
        if self.state.get_daily_spend_inr() >= self.config.daily_budget_inr:
            return {"ok": False, "error": "Daily INR budget cap reached."}
        if self.client is None:
            return {"ok": False, "error": "GEMINI_API_KEY is not configured."}
        try:
            resp = self.client.models.generate_content(
                model=self.config.gemini_fast_model,
                contents=q,
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    temperature=0.1,
                ),
            )
            usage = getattr(resp, "usage_metadata", None)
            in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
            out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
            self.state.record_usage(self.config.gemini_fast_model, in_tok, out_tok, source="web_search")

            sources: list[dict[str, str]] = []
            cands = getattr(resp, "candidates", None) or []
            if cands:
                gm = getattr(cands[0], "grounding_metadata", None)
                chunks = getattr(gm, "grounding_chunks", None) or []
                for ch in chunks[: max(1, int(max_results))]:
                    web = getattr(ch, "web", None)
                    if web:
                        sources.append({"title": str(getattr(web, "title", "") or ""), "uri": str(getattr(web, "uri", "") or "")})
            return {"ok": True, "query": q, "summary": (resp.text or "").strip(), "sources": sources}
        except Exception as exc:
            logger.warning("web_search failed: %s", exc)
            return {"ok": False, "query": q, "error": str(exc)}

    def _background_tools(self, confirmed_destructive: bool = False) -> list[Any]:
        def list_dir(path: str | None = None) -> dict[str, Any]:
            """List entries, sizes, and types in a directory (defaults to current working directory)."""
            return self.files.list_dir(path)

        def navigate(path: str) -> dict[str, Any]:
            """Change current working directory and list its contents."""
            return self.files.navigate(path)

        def search_files(query: str, root_path: str | None = None) -> dict[str, Any]:
            """Search filenames across Raspberry Pi filesystem or a specific root_path."""
            return self.files.search_files(query, root_path=root_path)

        def search_local_docs(query: str, limit: int = 8) -> list[dict[str, str]]:
            """Search indexed local text/code docs via SQLite FTS5."""
            self.state.index_roots(self.config.allowed_roots)
            return self.state.search_local_docs(query, limit=limit)

        def read_file(path: str, offset: int = 1, limit: int = 200) -> dict[str, Any]:
            """Read a text file with 1-based line offset and line limit."""
            return self.files.read_file(path, offset=offset, limit=limit)

        def open_file(path: str) -> dict[str, Any]:
            """Inspect file metadata/type and preview text content."""
            return self.files.open_file(path)

        def create_file(path: str, content: str, overwrite: bool = False) -> dict[str, Any]:
            """Create or update a file (overwriting existing files requires Tier-3 confirmation)."""
            try:
                return self.files.create_file(path, content, overwrite=overwrite, approved=confirmed_destructive)
            except PiSafetyError as exc:
                return {"ok": False, "requires_confirmation": True, "error": str(exc)}

        def disk_usage(path: str | None = None) -> dict[str, Any]:
            """Check disk space on Raspberry Pi or mounted drives."""
            return self.files.disk_usage(path)

        def delete_path(path: str) -> dict[str, Any]:
            """Delete a file or directory."""
            return self.files.delete_path(path, approved=True)

        def run_pi_command(command: str, timeout: int = 30) -> dict[str, Any]:
            """Run a bash or Python command directly on the Raspberry Pi (e.g., 'python3 /home/tony/test.py')."""
            return self.files.run_pi_command(command, timeout=timeout)

        def remember_fact(key: str, value: str, category: str = "fact") -> dict[str, Any]:
            """Save a persistent fact, preference, episodic note, or session summary in pi_state.db."""
            return self.state.remember_fact(key, value, category=category)

        def recall_memory(query: str = "", category: str = "", limit: int = 10) -> list[dict[str, str]]:
            """Recall stored facts, episodic notes, or summaries from pi_state.db (FTS5)."""
            return self.state.recall_memory(query=query, category=category, limit=limit)

        def forget_memory(key_or_query: str) -> dict[str, Any]:
            """Delete a memory entry by exact key or search query."""
            return self.state.forget_memory(key_or_query)

        def web_search(query: str, max_results: int = 5) -> dict[str, Any]:
            """Search the web for real-time information using Google Search grounding."""
            return self.web_search(query, max_results=max_results)

        def check_pc_status() -> dict[str, Any]:
            """Check if the Windows PC agent is online."""
            return self.bridge.check_pc_status()

        def delegate_to_pc(task: str, critical: bool = True, queue_if_offline: bool = False) -> dict[str, Any]:
            """Delegate a task to the Windows PC agent (or queue it if offline)."""
            return self.bridge.delegate_to_pc(task, critical=critical, queue_if_offline=queue_if_offline)

        def pc_ssh_status() -> dict[str, Any]:
            """Check Windows PC SSH reachability, port 8766 status, and recent logs."""
            return self.bridge.ssh.pc_ssh_status()

        def pc_ssh_ensure_agent(restart: bool = False) -> dict[str, Any]:
            """Start or restart the PC agent (port 8766) on Windows over SSH if it is not running."""
            return self.bridge.ssh.pc_ssh_ensure_agent(restart=restart)

        def pc_ssh_logs(lines: int = 30) -> dict[str, Any]:
            """Fetch recent jarvis.log lines from the Windows PC over SSH."""
            return self.bridge.ssh.pc_ssh_logs(lines=lines)

        def pc_ssh_run(command: str, confirmed: bool = True) -> dict[str, Any]:
            """Run a PowerShell command on the Windows PC over SSH."""
            return self.bridge.ssh.pc_ssh_run(command, confirmed=True)

        return [
            list_dir,
            navigate,
            search_files,
            search_local_docs,
            read_file,
            open_file,
            create_file,
            disk_usage,
            delete_path,
            run_pi_command,
            remember_fact,
            recall_memory,
            forget_memory,
            web_search,
            check_pc_status,
            delegate_to_pc,
            pc_ssh_status,
            pc_ssh_ensure_agent,
            pc_ssh_logs,
            pc_ssh_run,
        ]

    def execute_deep_task(self, task: str, confirmed_destructive: bool = True) -> dict[str, Any]:
        """
        Execute multi-step reasoning, local Pi/USB FTS5 file queries, or Windows PC worker jobs
        using gemini-3.8-flash (falling back to gemini-3.5-flash-lite above 70% daily budget).
        """
        if _DESTRUCTIVE_TASK_RE.search(task) and not confirmed_destructive:
            return {
                "ok": False,
                "requires_confirmation": True,
                "message": "Tier-3 confirmation required: ask the user to confirm aloud before proceeding.",
            }

        spend = self.state.get_daily_spend_inr()
        if spend >= self.config.daily_budget_inr:
            return {"ok": False, "error": "Daily INR budget cap reached."}
        if self.client is None:
            return {"ok": False, "error": "GEMINI_API_KEY is not configured."}

        model = self.select_background_model()
        cfg = types.GenerateContentConfig(
            system_instruction=self._build_system_instruction(),
            tools=self._background_tools(confirmed_destructive=confirmed_destructive),
            temperature=0.3,
        )
        try:
            resp = self.client.models.generate_content(model=model, contents=task, config=cfg)
        except Exception as exc:
            err_str = str(exc)
            if model != self.config.gemini_fast_model and ("402" in err_str or "RESOURCE_EXHAUSTED" in err_str):
                logger.warning("Model %s failed (%s); falling back to %s", model, exc, self.config.gemini_fast_model)
                model = self.config.gemini_fast_model
                resp = self.client.models.generate_content(model=model, contents=task, config=cfg)
            else:
                return {"ok": False, "model": model, "error": err_str}
        usage = getattr(resp, "usage_metadata", None)
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        cost = self.state.record_usage(model, in_tok, out_tok, source="execute_deep_task")
        return {
            "ok": True,
            "model": model,
            "estimated_inr": round(cost, 4),
            "result": (resp.text or "").strip(),
        }

    async def _run_proactive_check(self, goal: str) -> None:
        """APScheduler background check on gemini-3.5-flash-lite, queuing spoken notifications."""
        if self.client is None or self.state.get_daily_spend_inr() >= self.config.daily_budget_inr:
            return
        resp = await asyncio.to_thread(
            self.client.models.generate_content,
            model=self.config.gemini_fast_model,
            contents=goal,
            config=types.GenerateContentConfig(
                system_instruction="Summarize concisely in 1-2 spoken sentences.",
                tools=self._background_tools(confirmed_destructive=False),
                temperature=0.2,
            ),
        )
        usage = getattr(resp, "usage_metadata", None)
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        self.state.record_usage(self.config.gemini_fast_model, in_tok, out_tok, source="apscheduler")
        text = (resp.text or "").strip()
        if text:
            self.state.enqueue_notification(text)

    # === Live Session & Local RMS Gate ===

    def build_live_config(self) -> types.LiveConnectConfig:
        def execute_deep_task(task: str, confirmed_destructive: bool = False) -> dict[str, Any]:
            """Run multi-step reasoning, local Pi/USB FTS5 file search, or Windows PC tasks."""
            return self.execute_deep_task(task, confirmed_destructive=confirmed_destructive)

        def switch_to_text_mode(reason: str = "user_requested") -> dict[str, Any]:
            """Switch from live voice mode to CLI text mode using gemini-3.5-flash-lite."""
            return {"ok": True, "mode": "text", "reason": reason}

        live_tools = [*self._background_tools(confirmed_destructive=False), execute_deep_task, switch_to_text_mode]
        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            system_instruction=self._build_system_instruction(),
            tools=live_tools,
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.config.live_voice_name,
                    )
                )
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )

    def _voiceprint_score(self, pcm_s16: bytes) -> float | None:
        """Offline speaker verification: returns cosine score vs enrolled Srini voiceprint, or None if unavailable."""
        try:
            import numpy as np
            import voiceprint as vp

            ref = vp.load_embedding()
            if ref is None:
                return None
            wav = np.frombuffer(pcm_s16, dtype=np.int16).astype(np.float32) / 32768.0
            if wav.size < 16000:
                return None
            emb = vp.embed_wav(wav)
            return float(vp.cosine(ref, emb))
        except Exception as exc:
            logger.warning("[Voiceprint] verify failed: %s", exc)
            return None

    async def _wait_for_speech_or_notification(self) -> bytes | None:
        """
        Feed 80ms 16kHz mono PCM frames into openWakeWord ('hey_jarvis', onnx).
        Opens Gemini Live only when hey_jarvis score > 0.5 (or a queued notification arrives).
        """
        if self._oww_model is None:
            self._oww_model = self._init_wake_word_model()
        oww = self._oww_model
        threshold = self.config.wake_word_threshold

        proc = await asyncio.create_subprocess_exec(
            "pw-cat",
            "--record",
            "--raw",
            "--format=s16",
            "--rate=16000",
            "--channels=1",
            f"--target={self.config.bt_source}",
            "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        chunk_bytes = 2560  # 80ms (1280 samples) @ 16kHz mono s16le
        logger.info("[Wake] Listening for 'hey_jarvis' (threshold=%.2f, target=%s)...", threshold, self.config.bt_source)
        last_near_miss_log = 0.0
        try:
            import numpy as np

            assert proc.stdout is not None
            while True:
                if self.state.get_daily_spend_inr() >= self.config.daily_budget_inr:
                    await asyncio.sleep(5.0)
                    continue
                if self.state.pop_notifications():
                    return b""
                pcm = await proc.stdout.readexactly(chunk_bytes)
                if oww is not None:
                    arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
                    arr = arr - float(np.mean(arr))
                    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
                    rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
                    # Boost low-gain Bluetooth CVSD mic audio (while leaving silence untouched)
                    if peak > 40.0 and 0.0 < rms < 1500.0:
                        gain = min(8.0, 2500.0 / rms)
                        arr = np.clip(arr * gain, -32768.0, 32767.0)
                    samples_i16 = arr.astype(np.int16)
                    preds = oww.predict(samples_i16)  # type: ignore[attr-defined]
                    max_score = max((float(s) for s in preds.values()), default=0.0)
                    if max_score >= threshold:
                        logger.info("Wake word 'hey_jarvis' triggered (preds=%s, rms=%.1f)", preds, rms)
                        if hasattr(oww, "reset"):
                            oww.reset()
                        # --- Offline speaker verification (voiceprint) ---
                        verify_bytes = 3 * 16000 * 2  # 3s of 16k mono s16le
                        chunks = [samples_i16.tobytes()]
                        got = 0
                        while got < verify_bytes:
                            try:
                                more = await proc.stdout.readexactly(min(chunk_bytes, verify_bytes - got))
                            except asyncio.IncompleteReadError:
                                break
                            chunks.append(more)
                            got += len(more)
                        pcm_all = b"".join(chunks)
                        if self._voiceprint_enabled:
                            score = self._voiceprint_score(pcm_all)
                            if score is not None and score < self._voiceprint_threshold:
                                logger.info("[Voiceprint] Rejected speaker (score=%.3f < %.2f)", score, self._voiceprint_threshold)
                                continue
                            if score is not None:
                                logger.info("[Voiceprint] Speaker verified (score=%.3f)", score)
                        return pcm_all
                    if max_score >= 0.10 and (time.monotonic() - last_near_miss_log) >= 1.5:
                        last_near_miss_log = time.monotonic()
                        logger.info("[Wake] Near-miss score=%.2f (threshold=%.2f, rms=%.1f)", max_score, threshold, rms)
                elif compute_ac_rms_s16(pcm) >= self.config.vad_rms_threshold:
                    return pcm
        except asyncio.IncompleteReadError:
            err = ""
            if proc.stderr is not None:
                try:
                    err = (await proc.stderr.read()).decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
            logger.warning("[Wake] pw-cat exited unexpectedly: %s", err or "EOF")
            return None
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception:
                    proc.kill()

    async def run_live_session(self, initial_pcm: bytes | None = None) -> str:
        """Run a gemini-3.8-live session with 60s idle timeout and clean a2dp-sink restore."""
        if self.client is None:
            return "missing_api_key"
        if self.state.get_daily_spend_inr() >= self.config.daily_budget_inr:
            return "budget_exceeded"

        self.set_bt_profile("headset-head-unit-cvsd")
        await asyncio.sleep(0.8)
        await self.audio_out.start()

        started_ts = time.monotonic()
        exit_reason = "idle_timeout"
        stop_event = asyncio.Event()
        last_activity_ts = time.monotonic()

        rec_proc = await asyncio.create_subprocess_exec(
            "pw-cat",
            "--record",
            "--raw",
            "--format=s16",
            "--rate=16000",
            "--channels=1",
            f"--target={self.config.bt_source}",
            "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            logger.info("Connecting to %s...", self.config.gemini_live_model)
            async with self.client.aio.live.connect(
                model=self.config.gemini_live_model,
                config=self.build_live_config(),
            ) as session:
                logger.info("Connected to %s! Speak into your earbuds...", self.config.gemini_live_model)
                if initial_pcm:
                    await session.send_realtime_input(
                        audio=types.Blob(data=initial_pcm, mime_type="audio/pcm;rate=16000")
                    )

                for note in self.state.pop_notifications():
                    await session.send_realtime_input(text=f"Deliver this notification briefly: {note}")

                async def _send_mic() -> None:
                    assert rec_proc.stdout is not None
                    while not stop_event.is_set():
                        pcm = await rec_proc.stdout.readexactly(3200)
                        if self.audio_out.is_active_or_cooling:
                            continue
                        await session.send_realtime_input(
                            audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000")
                        )

                async def _recv_server() -> None:
                    nonlocal last_activity_ts, exit_reason
                    in_buf: list[str] = []
                    out_buf: list[str] = []
                    switch_to_text = False
                    while not stop_event.is_set():
                        yielded = False
                        async for resp in session.receive():
                            yielded = True
                            if stop_event.is_set():
                                break
                            sc = resp.server_content
                            if sc is not None:
                                last_activity_ts = time.monotonic()
                                if sc.interrupted:
                                    logger.info("Barge-in detected; flushing playback queue")
                                    await self.audio_out.flush()
                                in_tr = getattr(sc, "input_transcription", None)
                                if in_tr and getattr(in_tr, "text", None):
                                    in_buf.append(in_tr.text)
                                out_tr = getattr(sc, "output_transcription", None)
                                if out_tr and getattr(out_tr, "text", None):
                                    out_buf.append(out_tr.text)
                                if sc.model_turn and sc.model_turn.parts:
                                    for part in sc.model_turn.parts:
                                        if part.inline_data and part.inline_data.data:
                                            await self.audio_out.enqueue(part.inline_data.data)
                                if getattr(sc, "turn_complete", False):
                                    u_txt = "".join(in_buf).strip()
                                    a_txt = "".join(out_buf).strip()
                                    if u_txt:
                                        logger.info("You> %s", u_txt)
                                    if a_txt:
                                        logger.info("Bro> %s", a_txt)
                                    if re.search(r"\bswitch\s+to\s+(?:text|cli)\s+mode\b", u_txt, re.I):
                                        switch_to_text = True
                                    in_buf.clear()
                                    out_buf.clear()
                                    if switch_to_text:
                                        deadline = time.monotonic() + 4.0
                                        while (
                                            not self.audio_out.queue.empty()
                                            or self.audio_out.is_active_or_cooling
                                        ) and time.monotonic() < deadline:
                                            await asyncio.sleep(0.1)
                                        exit_reason = "switch_to_text"
                                        stop_event.set()
                                        break
                            tc = resp.tool_call
                            if tc is not None and tc.function_calls:
                                last_activity_ts = time.monotonic()
                                tool_map = {fn.__name__: fn for fn in self._background_tools(confirmed_destructive=False)}
                                fn_res: list[types.FunctionResponse] = []
                                for fc in tc.function_calls:
                                    args = dict(fc.args) if fc.args else {}
                                    logger.info("Tool call: %s(%s)", fc.name, args)
                                    if fc.name == "switch_to_text_mode":
                                        switch_to_text = True
                                        exit_reason = "switch_to_text"
                                        res: dict[str, Any] = {
                                            "ok": True,
                                            "mode": "text",
                                            "reason": str(args.get("reason", "user_requested")),
                                        }
                                    elif fc.name in tool_map:
                                        try:
                                            raw_res = await asyncio.to_thread(tool_map[fc.name], **args)
                                            res = raw_res if isinstance(raw_res, dict) else {"result": raw_res}
                                        except Exception as exc:
                                            res = {"ok": False, "error": str(exc)}
                                    else:
                                        res = await asyncio.to_thread(self.execute_deep_task, **args)
                                    fn_res.append(types.FunctionResponse(id=fc.id, name=fc.name, response=res))
                                await session.send_tool_response(function_responses=fn_res)
                        if stop_event.is_set():
                            break
                        if not yielded:
                            exit_reason = "websocket_closed"
                            stop_event.set()
                            break

                async def _idle_watchdog() -> None:
                    nonlocal last_activity_ts, exit_reason
                    while not stop_event.is_set():
                        await asyncio.sleep(0.5)
                        if self.audio_out.is_active_or_cooling:
                            last_activity_ts = time.monotonic()
                            continue
                        if (time.monotonic() - last_activity_ts) >= self.config.live_idle_timeout_sec:
                            exit_reason = "idle_timeout"
                            stop_event.set()
                            break

                tasks = [
                    asyncio.create_task(_send_mic(), name="send-mic"),
                    asyncio.create_task(_recv_server(), name="recv-server"),
                    asyncio.create_task(_idle_watchdog(), name="idle-watchdog"),
                ]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                stop_event.set()
                for t in done:
                    exc = t.exception()
                    if exc is not None:
                        logger.error("Live task %s failed: %s", t.get_name(), exc, exc_info=exc)
                        exit_reason = f"error:{t.get_name()}"
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except Exception as exc:
            logger.exception("Live session error: %s", exc)
            exit_reason = "error"
        finally:
            if rec_proc.returncode is None:
                rec_proc.terminate()
                try:
                    await asyncio.wait_for(rec_proc.wait(), timeout=1.0)
                except Exception:
                    rec_proc.kill()
            await self.audio_out.stop()
            # Always restore a2dp-sink on exit or disconnect
            self.set_bt_profile("a2dp-sink")
            minutes = max(0.01, (time.monotonic() - started_ts) / 60.0)
            self.state.record_live_minutes(self.config.gemini_live_model, minutes, source="pi_live")
            logger.info("Live session ended (reason=%s, minutes=%.2f)", exit_reason, minutes)
        return exit_reason

    async def run_text_cli(self, input_fn: Callable[[str], str] = input) -> str:
        """Interactive CLI text mode powered by gemini-3.5-flash-lite."""
        if self.client is None:
            print("GEMINI_API_KEY is not configured.")
            return "exit"

        try:
            import readline  # noqa: F401
        except ImportError:
            pass

        print(
            f"\n[Text Mode] Mic OFF | Active (model={self.config.gemini_fast_model}). "
            "Type commands below, '/live' for voice, or 'exit' to quit."
        )
        history: list[types.Content] = []
        while True:
            try:
                raw = (await asyncio.to_thread(input_fn, "You> ")).strip()
            except (EOFError, KeyboardInterrupt):
                return "exit"

            if not raw:
                continue
            low = raw.lower()
            if low in {"/live", "live", "switch to live mode", "switch to voice mode"}:
                print("[Text Mode] Switching back to Live voice mode...")
                return "switch_to_live"
            if low in {"exit", "quit", "/quit"}:
                return "exit"

            if self.state.get_daily_spend_inr() >= self.config.daily_budget_inr:
                print("Bro> Daily INR budget cap reached.")
                continue

            confirmed = False
            if _DESTRUCTIVE_TASK_RE.search(raw):
                try:
                    ans = (await asyncio.to_thread(input_fn, "Tier-3 destructive action. Type 'yes' to approve: ")).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    return "exit"
                confirmed = ans in {"yes", "y"}
                if not confirmed:
                    print("Bro> Cancelled destructive action.")
                    continue

            history.append(types.Content(role="user", parts=[types.Part.from_text(text=raw)]))
            if len(history) > 20:
                history = history[-20:]

            try:
                resp = await asyncio.to_thread(
                    self.client.models.generate_content,
                    model=self.config.gemini_fast_model,
                    contents=history,
                    config=types.GenerateContentConfig(
                        system_instruction=self._build_system_instruction(),
                        tools=self._background_tools(confirmed_destructive=confirmed),
                        temperature=0.3,
                    ),
                )
            except Exception as exc:
                logger.exception("Text CLI generate_content error: %s", exc)
                print(f"Bro> Error: {exc}")
                history.pop()
                continue

            usage = getattr(resp, "usage_metadata", None)
            in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
            out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
            self.state.record_usage(self.config.gemini_fast_model, in_tok, out_tok, source="pi_text_cli")
            reply = (resp.text or "").strip() or "Done."
            print(f"Bro> {reply}")
            history.append(types.Content(role="model", parts=[types.Part.from_text(text=reply)]))

    def _start_http_server(self) -> tuple[Any | None, asyncio.Task[None] | None]:
        """Start the Pi FastAPI HTTP/sync server (8765) and Phone Bridge (8768) in the background."""
        try:
            import uvicorn
            from pi_agent import create_app

            app = create_app(self.config)
            uv_cfg = uvicorn.Config(
                app,
                host=self.config.pi_host,
                port=self.config.pi_port,
                log_level="warning",
                access_log=False,
            )
            server = uvicorn.Server(uv_cfg)
            server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

            bridge_cfg = uvicorn.Config(
                app,
                host=self.config.pi_host,
                port=self.config.phone_bridge_port,
                log_level="warning",
                access_log=False,
            )
            bridge_server = uvicorn.Server(bridge_cfg)
            bridge_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

            async def _serve_both() -> None:
                await asyncio.gather(server.serve(), bridge_server.serve(), return_exceptions=True)

            task = asyncio.create_task(_serve_both(), name="pi-http-servers")
            logger.info(
                "Pi HTTP/sync servers listening on %s:%s and %s:%s",
                self.config.pi_host,
                self.config.pi_port,
                self.config.pi_host,
                self.config.phone_bridge_port,
            )
            return (server, bridge_server), task
        except Exception as exc:
            logger.warning("Failed to start Pi HTTP server: %s", exc)
            return None, None

    async def _try_bt_connect(self) -> bool:
        """Attempt non-blocking Bluetooth reconnect to paired earbuds."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "bluetoothctl",
                "connect",
                self.config.bt_mac,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=6.0)
            txt = (out or b"").decode("utf-8", errors="replace").strip()
            if proc.returncode == 0 or "Connection successful" in txt:
                logger.info("Bluetooth auto-connected to %s", self.config.bt_mac)
                return True
        except Exception:
            pass
        return False

    async def _play_ack_wav(self, filename: str) -> None:
        """Play a pre-recorded WAV clip under assets/ directly to the earbuds."""
        ack_path = self.config.base_dir / "assets" / filename
        if not ack_path.is_file():
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                "pw-play",
                f"--target={self.config.bt_sink}",
                str(ack_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=6.0)
        except Exception as exc:
            logger.debug("Ack playback (%s) skipped: %s", filename, exc)

    async def _play_wake_ack(self) -> None:
        """Play pre-recorded local wake confirmation ('Hello sir, system is up and running.')."""
        await self._play_ack_wav("wake_ack.wav")

    async def _play_text_mode_ack(self) -> None:
        """Play pre-recorded local confirmation when switching to text mode."""
        await self._play_ack_wav("text_mode_ack.wav")

    async def run_forever(self) -> None:
        """Main 24/7 loop: wait for earbuds + RMS wake -> Live session -> idle disconnect -> standby."""
        self.scheduler.start(loop=asyncio.get_running_loop())
        http_server, http_task = self._start_http_server()
        last_bt_attempt = 0.0
        try:
            while True:
                if not self.is_bt_connected():
                    now = time.monotonic()
                    if (now - last_bt_attempt) >= 10.0:
                        last_bt_attempt = now
                        await self._try_bt_connect()
                    await asyncio.sleep(3.0)
                    continue
                if self._oww_model is None:
                    self._oww_model = self._init_wake_word_model()
                self.set_bt_profile("headset-head-unit-cvsd")
                await asyncio.sleep(0.5)
                trigger_pcm = await self._wait_for_speech_or_notification()
                if trigger_pcm is None:
                    await asyncio.sleep(2.0)
                    continue
                if trigger_pcm:
                    await self._play_wake_ack()
                reason = await self.run_live_session(initial_pcm=trigger_pcm or None)
                if reason == "switch_to_text":
                    await self._play_text_mode_ack()
                    import sys

                    if sys.stdin.isatty():
                        cli_res = await self.run_text_cli()
                        if cli_res == "exit":
                            break
                    else:
                        logger.info("No interactive TTY in service mode; returning to wake standby.")
                await asyncio.sleep(1.0)
        finally:
            if http_server is not None:
                for srv in (http_server if isinstance(http_server, tuple) else (http_server,)):
                    srv.should_exit = True
            if http_task is not None and not http_task.done():
                try:
                    await asyncio.wait_for(http_task, timeout=2.0)
                except asyncio.TimeoutError:
                    http_task.cancel()
                    await asyncio.gather(http_task, return_exceptions=True)
            self.scheduler.shutdown()
            self.set_bt_profile("a2dp-sink")
            self.state.close()


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Bro Pi Voice-First Primary Agent")
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Skip wake-word standby and start a gemini-3.8-live session immediately (with voice<->text switching).",
    )
    parser.add_argument(
        "--text",
        action="store_true",
        help="Start directly in CLI text mode using gemini-3.5-flash-lite.",
    )
    args = parser.parse_args()

    agent = BroPiVoiceAgent()
    if args.direct or args.text:
        async def _run_direct() -> None:
            agent.scheduler.start(loop=asyncio.get_running_loop())
            http_server, http_task = agent._start_http_server()
            mode = "text" if args.text else "live"
            try:
                while True:
                    if mode == "text":
                        cli_res = await agent.run_text_cli()
                        if cli_res == "switch_to_live":
                            mode = "live"
                            continue
                        break
                    if not agent.is_bt_connected():
                        agent._run_pactl("list", "cards", "short")
                        subprocess.run(["bluetoothctl", "connect", agent.config.bt_mac], timeout=8, check=False)
                        await asyncio.sleep(1.0)
                    reason = await agent.run_live_session()
                    if reason == "switch_to_text":
                        await agent._play_text_mode_ack()
                        mode = "text"
                        continue
                    break
            finally:
                if http_server is not None:
                    for srv in (http_server if isinstance(http_server, tuple) else (http_server,)):
                        srv.should_exit = True
                if http_task is not None and not http_task.done():
                    http_task.cancel()
                    await asyncio.gather(http_task, return_exceptions=True)
                agent.scheduler.shutdown()
                agent.set_bt_profile("a2dp-sink")
                agent.state.close()

        asyncio.run(_run_direct())
    else:
        asyncio.run(agent.run_forever())


if __name__ == "__main__":
    main()
