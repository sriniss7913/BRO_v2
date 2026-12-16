r"""Compact Gemini-style B.R.O. Desktop Chat UI for Windows PC (`F:\BRO\jarvis-pc\pc_ui.py`)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import queue
import re
import sys
import threading
import tkinter as tk
from tkinter import filedialog, scrolledtext
import urllib.request
import uuid
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from dotenv import load_dotenv

from config import JarvisConfig
from stt_engine import get_whisper_model, transcribe_wav_bytes
from voice_engine import VoiceEngine

load_dotenv(BASE_DIR / ".env")

PC_URL = "http://127.0.0.1:8766"
PI_URL = os.getenv("PI_AGENT_URL", "http://100.79.87.60:8768").rstrip("/")
TOKEN = os.getenv("PC_WORKER_TOKEN", "").strip()
SESSION_FILE = BASE_DIR / "data" / "pc_ui_session.txt"
MIC_PREF_FILE = BASE_DIR / "data" / "pc_ui_mic.txt"


def _load_session_id() -> str:
    try:
        if SESSION_FILE.exists():
            sid = SESSION_FILE.read_text(encoding="utf-8").strip()
            if sid:
                return sid
    except Exception:
        pass
    return "s24-pc-direct"


def _http_json(method: str, url: str, body: dict | None = None, timeout: int = 75) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class BroDesktopUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("B.R.O. · PC Direct")
        self.root.geometry("500x700")
        self.root.configure(bg="#0B1020")
        self.root.attributes("-topmost", False)

        self.session_id = _load_session_id()
        self.is_busy = False
        self.active_turn_id: str | None = None
        self._cancelled_turns: set[str] = set()
        self.tts_enabled = True
        self.stt_lang = "ta"
        self.reasoning_effort = "low"
        self.vad_active = False
        self.vad_stop_event = threading.Event()
        self._vad_threshold: float | None = None
        self._barge_threshold: float = 2000.0
        self._recalibrate_requested = False
        self._mic_lock = threading.Lock()
        self.config = JarvisConfig()
        self.config.tts_voice = os.getenv("PC_UI_TTS_VOICE", "ta-IN-PallaviNeural")
        self.voice = VoiceEngine(self.config)

        # Compact Header
        hdr = tk.Frame(root, bg="#0F172A", height=48)
        hdr.pack(fill=tk.X, side=tk.TOP)
        hdr.pack_propagate(False)

        tk.Label(
            hdr, text="✦ B.R.O.  PC", fg="#7DD3FC", bg="#0F172A",
            font=("Segoe UI", 12, "bold")
        ).pack(side=tk.LEFT, padx=14)

        self.status_lbl = tk.Label(
            hdr, text="● Synced", fg="#34D399", bg="#0F172A",
            font=("Segoe UI", 9)
        )
        self.status_lbl.pack(side=tk.LEFT, padx=6)

        tk.Button(
            hdr, text="Sync", command=self.sync_from_pi,
            bg="#1E293B", fg="#93C5FD", relief=tk.FLAT,
            font=("Segoe UI", 9), padx=10, pady=3, cursor="hand2"
        ).pack(side=tk.RIGHT, padx=8, pady=8)

        tk.Button(
            hdr, text="Pin", command=self.toggle_topmost,
            bg="#1E293B", fg="#CBD5E1", relief=tk.FLAT,
            font=("Segoe UI", 9), padx=8, pady=3, cursor="hand2"
        ).pack(side=tk.RIGHT, padx=2, pady=8)

        self.lang_btn = tk.Button(
            hdr, text="🔊 Voice", command=self.toggle_tts,
            bg="#1E293B", fg="#34D399", relief=tk.FLAT,
            font=("Segoe UI", 9), padx=8, pady=3, cursor="hand2"
        )
        # Keep TTS button in header; move mic/lang/reasoning/calibrate into slim bar below
        self.tts_btn = self.lang_btn
        self.tts_btn.pack(side=tk.RIGHT, padx=2, pady=8)

        # Slim Control Bar (Mic selector + Calibrate + Reasoning + Lang)
        ctrl = tk.Frame(root, bg="#111A2E", height=34)
        ctrl.pack(fill=tk.X, side=tk.TOP)
        ctrl.pack_propagate(False)

        self.mic_select_btn = tk.Button(
            ctrl, text="🎤 Auto (Default) ▾", command=self.open_mic_menu,
            bg="#1E293B", fg="#E2E8F0", relief=tk.FLAT,
            font=("Segoe UI", 8), padx=8, pady=2, cursor="hand2", anchor="w"
        )
        self.mic_select_btn.pack(side=tk.LEFT, padx=(10, 4), pady=4)

        self.cal_btn = tk.Button(
            ctrl, text="🎚 Calibrate", command=self.calibrate_mic_now,
            bg="#1E293B", fg="#FBBF24", relief=tk.FLAT,
            font=("Segoe UI", 8), padx=7, pady=2, cursor="hand2"
        )
        self.cal_btn.pack(side=tk.RIGHT, padx=(2, 8), pady=4)

        self.reason_btn = tk.Button(
            ctrl, text="🧠 low", command=self.toggle_reasoning,
            bg="#1E293B", fg="#34D399", relief=tk.FLAT,
            font=("Segoe UI", 8), padx=7, pady=2, cursor="hand2"
        )
        self.reason_btn.pack(side=tk.RIGHT, padx=2, pady=4)

        self.lang_btn = tk.Button(
            ctrl, text="🌐 ta", command=self.cycle_lang,
            bg="#1E293B", fg="#CBD5E1", relief=tk.FLAT,
            font=("Segoe UI", 8), padx=7, pady=2, cursor="hand2"
        )
        self.lang_btn.pack(side=tk.RIGHT, padx=2, pady=4)

        self._restore_saved_mic()

        # Chat Feed
        self.chat = scrolledtext.ScrolledText(
            root, wrap=tk.WORD, bg="#0B1020", fg="#E2E8F0",
            insertbackground="#7DD3FC", relief=tk.FLAT,
            font=("Segoe UI", 10), padx=14, pady=12, state=tk.DISABLED
        )
        self.chat.pack(fill=tk.BOTH, expand=True)
        self.chat.tag_config("user_hdr", foreground="#94A3B8", font=("Segoe UI", 8, "bold"))
        self.chat.tag_config("user_body", background="#282B33", foreground="#F8FAFC",
                             lmargin1=40, lmargin2=40, rmargin=10, spacing1=4, spacing3=8)
        self.chat.tag_config("bro_hdr", foreground="#7DD3FC", font=("Segoe UI", 9, "bold"))
        self.chat.tag_config("bro_body", foreground="#E2E8F0", lmargin1=8, lmargin2=8, spacing1=2, spacing3=10)
        self.chat.tag_config("sys_note", foreground="#64748B", font=("Segoe UI", 9, "italic"))

        # Composer Pill
        comp_outer = tk.Frame(root, bg="#0B1020", pady=10, padx=12)
        comp_outer.pack(fill=tk.X, side=tk.BOTTOM)

        pill = tk.Frame(comp_outer, bg="#1B2232", highlightbackground="#334155", highlightthickness=1)
        pill.pack(fill=tk.X)

        tk.Button(
            pill, text="+", command=self.attach_and_send,
            bg="#1B2232", fg="#93C5FD", relief=tk.FLAT,
            font=("Segoe UI", 14, "bold"), width=3, cursor="hand2"
        ).pack(side=tk.LEFT, padx=(4, 2), pady=4)

        self.input_box = tk.Text(
            pill, height=2, bg="#1B2232", fg="#F8FAFC",
            insertbackground="#7DD3FC", relief=tk.FLAT,
            font=("Segoe UI", 10), wrap=tk.WORD, padx=6, pady=6
        )
        self.input_box.pack(side=tk.LEFT, fill=tk.X, expand=True, pady=4)

        self.send_btn = tk.Button(
            pill, text="Send", command=self.on_send,
            bg="#38BDF8", fg="#0B1020", relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"), padx=12, pady=6, cursor="hand2"
        )
        self.send_btn.pack(side=tk.RIGHT, padx=(2, 6), pady=6)

        self.mic_btn = tk.Button(
            pill, text="🎙 VAD", command=self.toggle_vad,
            bg="#1E293B", fg="#93C5FD", relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"), padx=10, pady=6, cursor="hand2"
        )
        self.mic_btn.pack(side=tk.RIGHT, padx=2, pady=6)

        self.append_note(
            f"B.R.O. PC Direct ready (shared memory synced with tonypi · Neural TTS: {self.config.tts_voice})."
        )
        threading.Thread(target=self.load_recent_context, daemon=True).start()

    def _list_input_mics(self) -> list[tuple[int, str, str]]:
        """Return deduplicated (device_index, label, hostapi) preferring WASAPI / DirectSound / MME."""
        try:
            import sounddevice as sd
            hostapis = sd.query_hostapis()
            devs = sd.query_devices()
        except Exception:
            return []
        prio = {"Windows DirectSound": 0, "MME": 1, "Windows WASAPI": 2}
        chosen: dict[str, tuple[int, int, str, str]] = {}
        for i, d in enumerate(devs):
            if int(d.get("max_input_channels", 0)) <= 0:
                continue
            name = str(d.get("name", "")).strip()
            if not name or "Sound Mapper" in name or "Primary Sound Capture" in name:
                continue
            hname = str(hostapis[int(d.get("hostapi", 0))].get("name", ""))
            rank = prio.get(hname, 9)
            if rank == 9:
                continue
            key = name[:28].lower()
            if key not in chosen or rank < chosen[key][0]:
                chosen[key] = (rank, i, name, hname)
        return [(idx, name, hname) for _rank, idx, name, hname in sorted(chosen.values(), key=lambda x: (x[0], x[2]))]

    def _select_mic(self, idx: int | None, label: str, save: bool = True) -> None:
        self.config.mic_device_index = idx
        try:
            import sounddevice as sd
            dev_idx = idx if idx is not None else sd.default.device[0]
            if dev_idx is not None and int(dev_idx) >= 0:
                sr = int(round(float(sd.query_devices(int(dev_idx)).get("default_samplerate", 16000))))
                self.config.mic_sample_rate = sr if sr >= 8000 else 16000
            else:
                self.config.mic_sample_rate = 16000
        except Exception:
            self.config.mic_sample_rate = 16000
        short = (label[:28] + "…") if len(label) > 29 else label
        self.mic_select_btn.config(text=f"🎤 {short} ▾")
        if save:
            try:
                MIC_PREF_FILE.parent.mkdir(parents=True, exist_ok=True)
                MIC_PREF_FILE.write_text("" if idx is None else label, encoding="utf-8")
            except Exception:
                pass
            self.append_note(
                f"Mic selected: {label} ({self.config.mic_sample_rate} Hz). Click Calibrate or VAD to tune."
            )

    def _restore_saved_mic(self) -> None:
        try:
            if MIC_PREF_FILE.exists():
                saved = MIC_PREF_FILE.read_text(encoding="utf-8").strip()
                if saved:
                    for idx, name, _hname in self._list_input_mics():
                        if saved.lower() in name.lower() or name.lower() in saved.lower():
                            self._select_mic(idx, name, save=False)
                            return
        except Exception:
            pass

    def open_mic_menu(self) -> None:
        menu = tk.Menu(self.root, tearoff=0, bg="#1E293B", fg="#F8FAFC", activebackground="#334155")
        menu.add_command(
            label="Auto (System Default)",
            command=lambda: self._select_mic(None, "Auto (Default)"),
        )
        mics = self._list_input_mics()
        if mics:
            menu.add_separator()
            for idx, name, hname in mics:
                menu.add_command(
                    label=f"{name} [{hname}]",
                    command=lambda i=idx, n=name: self._select_mic(i, n),
                )
        x = self.mic_select_btn.winfo_rootx()
        y = self.mic_select_btn.winfo_rooty() + self.mic_select_btn.winfo_height()
        menu.tk_popup(x, y)

    def toggle_topmost(self) -> None:
        cur = bool(self.root.attributes("-topmost"))
        self.root.attributes("-topmost", not cur)

    def toggle_tts(self) -> None:
        self.tts_enabled = not self.tts_enabled
        if not self.tts_enabled:
            self.voice.stop_speaking()
            self.tts_btn.config(text="🔇 Muted", fg="#94A3B8")
        else:
            self.tts_btn.config(text="🔊 Voice", fg="#34D399")

    def cycle_lang(self) -> None:
        order = ["ta", "en", "auto"]
        nxt = order[(order.index(self.stt_lang) + 1) % len(order)]
        self.stt_lang = nxt
        self.lang_btn.config(text=f"🌐 {nxt}")

    def toggle_reasoning(self) -> None:
        self.set_reasoning("high" if self.reasoning_effort == "low" else "low")

    def set_reasoning(self, effort: str) -> None:
        eff = "high" if effort == "high" else "low"
        self.reasoning_effort = eff
        fg = "#F59E0B" if eff == "high" else "#34D399"
        self.reason_btn.config(text=f"🧠 {eff}", fg=fg)

    def _maybe_switch_reasoning(self, text: str) -> bool:
        """Detect explicit voice/text command to switch reasoning effort; returns True if pure switch command."""
        low = text.strip().lower()
        m = re.search(
            r"\b(?:change|set|switch|make|use)?\s*(?:the\s+)?reasoning(?:\s+effort)?(?:\s+to|\s+as)?\s+(high|low)\b",
            low,
        )
        if not m:
            return False
        target = m.group(1)
        self.reasoning_effort = target
        self.root.after(0, lambda t=target: self.set_reasoning(t))
        stripped = re.sub(
            r"\b(?:change|set|switch|make|use)?\s*(?:the\s+)?reasoning(?:\s+effort)?(?:\s+to|\s+as)?\s+(?:high|low)\b",
            "",
            low,
        ).strip(" .,!?")
        return len(stripped) < 3

    def _speak_async(self, text: str) -> None:
        if not self.tts_enabled or not text.strip():
            return
        def _run() -> None:
            try:
                asyncio.run(self.voice.speak_text(text))
            except Exception:
                pass
        threading.Thread(target=_run, daemon=True).start()

    def _measure_speech_rms(self, duration_sec: float = 2.5) -> float:
        """Capture a short user voice sample and return its 90th-percentile frame RMS."""
        try:
            import numpy as np
            import sounddevice as sd
        except Exception:
            return 0.0
        sr = self.config.mic_sample_rate
        chunk_samples = max(1, int(sr * 0.05))
        n_chunks = max(1, int(duration_sec / 0.05))
        rms_vals: list[float] = []
        with sd.InputStream(
            samplerate=sr,
            channels=1,
            dtype="int16",
            blocksize=chunk_samples,
            device=self.config.mic_device_index,
        ) as stream:
            for _ in range(n_chunks):
                if self.vad_stop_event.is_set():
                    break
                data, _ = stream.read(chunk_samples)
                arr = np.asarray(data, dtype=np.float32)
                rms_vals.append(float(np.sqrt(np.mean((arr - np.mean(arr)) ** 2))))
        if not rms_vals:
            return 0.0
        rms_vals.sort()
        idx = max(0, int(len(rms_vals) * 0.85) - 1)
        return float(rms_vals[idx])

    def _run_calibration(self) -> float:
        import numpy as np
        import sounddevice as sd

        sr = self.config.mic_sample_rate
        chunk_samples = max(1, int(sr * 0.05))
        warmup_chunks = 8   # 0.4s
        quiet_chunks = 20   # 1.0s
        speech_chunks = 50  # 2.5s

        dc_vals: list[float] = []
        speech_vals: list[float] = []

        self.root.after(0, lambda: self.status_lbl.config(
            text="● 1/2 Stay quiet (1.4s)...", fg="#FBBF24"
        ))

        with sd.InputStream(
            samplerate=sr,
            channels=1,
            dtype="int16",
            blocksize=chunk_samples,
            device=self.config.mic_device_index,
        ) as stream:
            for i in range(warmup_chunks + quiet_chunks):
                if self.vad_stop_event.is_set():
                    break
                data, _ = stream.read(chunk_samples)
                if i >= warmup_chunks:
                    arr = np.asarray(data, dtype=np.float32)
                    dc_vals.append(float(np.sqrt(np.mean((arr - np.mean(arr)) ** 2))))

            nf = float(np.median(dc_vals)) if dc_vals else 0.0
            nf = min(nf, self.config.vad_max_noise_floor)
            self.voice._noise_floor = nf
            base_thr = max(120.0, min(2500.0, nf * self.config.vad_energy_multiplier))

            if nf <= 0.1:
                self.root.after(0, lambda: self.append_note(
                    "⚠ Selected mic returned 0.0 signal (if using OnePlus Buds on Windows, make sure Hands-Free mic is active)."
                ))

            self.root.after(0, lambda: (
                self.status_lbl.config(text="● 2/2 Speak now: say 'Hello BRO'...", fg="#38BDF8"),
                self.append_note("Calibration 2/2: Please say 'Hello BRO' normally for 2.5 seconds..."),
            ))
            for _ in range(speech_chunks):
                if self.vad_stop_event.is_set():
                    break
                data, _ = stream.read(chunk_samples)
                arr = np.asarray(data, dtype=np.float32)
                speech_vals.append(float(np.sqrt(np.mean((arr - np.mean(arr)) ** 2))))

        # Allow DirectSound/Bluetooth driver time to release handle before VAD opens stream
        threading.Event().wait(0.5)

        speech_vals.sort()
        voice_rms = float(speech_vals[max(0, int(len(speech_vals) * 0.85) - 1)]) if speech_vals else 0.0

        if voice_rms > nf * 1.5:
            thr = max(base_thr, min(voice_rms * 0.45, nf * 3.0))
            barge_thr = max(voice_rms * 0.85, thr * 3.0, 1800.0)
            voice_note = f"your voice RMS = {voice_rms:.0f}"
        else:
            thr = base_thr
            barge_thr = max(thr * 3.2, 2000.0)
            voice_note = "no voice sample detected (using safe default)"

        self._vad_threshold = thr
        self._barge_threshold = barge_thr

        mic_name = "Default Mic"
        try:
            in_idx = self.config.mic_device_index
            if in_idx is None:
                in_idx = sd.default.device[0]
            if in_idx is not None and int(in_idx) >= 0:
                mic_name = str(sd.query_devices(int(in_idx)).get("name", mic_name))
        except Exception:
            pass
        self.root.after(0, lambda: self.append_note(
            f"Calibrated ({mic_name}): noise = {nf:.0f}, {voice_note} | "
            f"VAD = {thr:.0f}, Barge-in = {barge_thr:.0f}. Ready!"
        ))
        return thr

    def calibrate_mic_now(self) -> None:
        if self.vad_active:
            self._recalibrate_requested = True
            self.append_note("Re-calibration queued on active stream...")
            return
        self.toggle_vad()

    def toggle_vad(self) -> None:
        if self.vad_active:
            self.vad_active = False
            self.vad_stop_event.set()
            self.voice.stop_speaking()
            self.mic_btn.config(text="🎙 VAD", bg="#1E293B", fg="#93C5FD")
            self.status_lbl.config(text="● Synced", fg="#34D399")
            return

        self.vad_active = True
        self.vad_stop_event.clear()
        self.mic_btn.config(text="⏹ Live", bg="#EF4444", fg="#FFFFFF")
        self.status_lbl.config(text="● Stay quiet (calibrating)...", fg="#FBBF24")
        threading.Thread(target=self._vad_loop, daemon=True).start()

    def _monitor_barge_in(self, thr: float) -> bool:
        """Monitor mic while TTS is speaking; return True only on sustained user speech above calibrated barge_thr."""
        try:
            import numpy as np
            import sounddevice as sd
        except Exception:
            return False
        # Let TTS start cleanly before checking mic
        threading.Event().wait(0.4)
        if not self.voice.is_speaking or not self.vad_active:
            return False
        sr = self.config.mic_sample_rate
        chunk_samples = max(1, int(sr * 0.05))
        barge_thr = max(self._barge_threshold, thr * 3.0, 1800.0)
        hits = 0
        with sd.InputStream(
            samplerate=sr,
            channels=1,
            dtype="int16",
            blocksize=chunk_samples,
            device=self.config.mic_device_index,
        ) as stream:
            while self.voice.is_speaking and self.vad_active and not self.vad_stop_event.is_set():
                data, _ = stream.read(chunk_samples)
                arr = np.asarray(data, dtype=np.float32)
                rms = float(np.sqrt(np.mean((arr - np.mean(arr)) ** 2)))
                if rms >= barge_thr:
                    hits += 1
                    if hits >= 7:  # ~350ms sustained user speech above speaker output
                        self.voice.stop_speaking()
                        threading.Event().wait(0.2)
                        return True
                else:
                    hits = 0
        return False

    def _listen_from_open_stream(
        self,
        audio_q: "queue.Queue",
        sr: int,
        threshold: float,
        silence_cutoff_sec: float = 0.8,
    ) -> bytes:
        """Capture one utterance from a non-blocking callback queue (prevents Bluetooth HFP hangs)."""
        import collections
        import io
        import numpy as np
        import wave

        chunk_ms = 50
        pre_roll_chunks = max(1, int(round(0.3 * 1000 / chunk_ms)))
        silence_cutoff_chunks = max(1, int(round(silence_cutoff_sec * 1000 / chunk_ms)))
        max_chunks = max(1, int(round(float(self.config.vad_max_utterance_sec) * 1000 / chunk_ms)))
        min_speech_chunks = max(1, int(round(self.config.vad_min_speech_ms / chunk_ms)))

        pre_roll: collections.deque = collections.deque(maxlen=pre_roll_chunks)
        recorded: list = []
        triggered = False
        silent_chunks = 0
        speech_chunks = 0
        empty_timeouts = 0

        while self.vad_active and not self.vad_stop_event.is_set():
            try:
                chunk = audio_q.get(timeout=0.5)
                empty_timeouts = 0
            except queue.Empty:
                empty_timeouts += 1
                if empty_timeouts >= 8:  # 4s with no audio frames -> Bluetooth stalled
                    raise RuntimeError("No audio frames received from mic (Bluetooth HFP may be suspended).")
                continue

            if self.is_busy or self.voice.is_speaking:
                if self.voice.is_speaking and not self.is_busy:
                    arr = np.asarray(chunk, dtype=np.float32)
                    rms = float(np.sqrt(np.mean((arr - np.mean(arr)) ** 2)))
                    barge_thr = max(self._barge_threshold, threshold * 3.0, 1800.0)
                    if rms >= barge_thr:
                        speech_chunks += 1
                        if speech_chunks >= 7:
                            self.voice.stop_speaking()
                            speech_chunks = 0
                            triggered = True
                            recorded = [chunk]
                            silent_chunks = 0
                            self.root.after(0, lambda: self.status_lbl.config(
                                text="● Barge-in! Speak now...", fg="#38BDF8"
                            ))
                            continue
                    else:
                        speech_chunks = 0
                continue

            arr = np.asarray(chunk, dtype=np.float32)
            rms = float(np.sqrt(np.mean((arr - np.mean(arr)) ** 2)))

            if not triggered:
                pre_roll.append(chunk)
                if rms >= threshold:
                    triggered = True
                    recorded.extend(pre_roll)
                    silent_chunks = 0
                    speech_chunks = 1
            else:
                recorded.append(chunk)
                if rms < threshold:
                    silent_chunks += 1
                else:
                    silent_chunks = 0
                    speech_chunks += 1

                if silent_chunks >= silence_cutoff_chunks:
                    if speech_chunks < min_speech_chunks:
                        pre_roll.clear()
                        pre_roll.extend(recorded[-pre_roll_chunks:])
                        recorded.clear()
                        triggered = False
                        silent_chunks = 0
                        speech_chunks = 0
                        continue
                    break
                if len(recorded) >= max_chunks:
                    break

        if not recorded or speech_chunks < min_speech_chunks:
            return b""
        combined = np.concatenate(recorded, axis=0)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(combined.tobytes())
        return buf.getvalue()

    def _vad_loop(self) -> None:
        if not self._mic_lock.acquire(blocking=False):
            self.root.after(0, lambda: self.append_note("Mic is busy calibrating; please wait 2 seconds."))
            self.vad_active = False
            self.root.after(0, lambda: self.mic_btn.config(text="🎙 VAD", bg="#1E293B", fg="#93C5FD"))
            return
        try:
            import numpy as np
            import sounddevice as sd

            get_whisper_model()
            sr = self.config.mic_sample_rate
            chunk_samples = max(1, int(sr * 0.05))
            audio_q: queue.Queue = queue.Queue(maxsize=256)

            def _on_audio(indata, _frames, _time_info, _status) -> None:
                if self.vad_stop_event.is_set():
                    return
                try:
                    audio_q.put_nowait(indata.copy())
                except queue.Full:
                    try:
                        audio_q.get_nowait()
                        audio_q.put_nowait(indata.copy())
                    except Exception:
                        pass

            with sd.InputStream(
                samplerate=sr,
                channels=1,
                dtype="int16",
                blocksize=chunk_samples,
                device=self.config.mic_device_index,
                callback=_on_audio,
            ):
                # Step 1 & 2 Calibration on the SAME non-blocking callback stream
                self.root.after(0, lambda: self.status_lbl.config(
                    text="● 1/2 Stay quiet (1.4s)...", fg="#FBBF24"
                ))
                dc_vals: list[float] = []
                for i in range(28):  # 8 warmup + 20 quiet (1.4s)
                    if self.vad_stop_event.is_set():
                        break
                    try:
                        data = audio_q.get(timeout=1.0)
                    except queue.Empty:
                        continue
                    if i >= 8:
                        arr = np.asarray(data, dtype=np.float32)
                        dc_vals.append(float(np.sqrt(np.mean((arr - np.mean(arr)) ** 2))))

                nf = min(float(np.median(dc_vals)) if dc_vals else 0.0, self.config.vad_max_noise_floor)
                base_thr = max(120.0, min(2500.0, nf * self.config.vad_energy_multiplier))

                if nf <= 0.1:
                    self.root.after(0, lambda: self.append_note(
                        "⚠ Mic returned 0.0 signal. On Windows, Bluetooth Stereo 'Headphones (OnePlus)' disables the Buds HFP mic — switch Windows Output to 'Headset (Hands-Free)', or pick 'Microphone (Lenovo FHD Webcam Audio)' as Mic while keeping OnePlus Buds for audio!"
                    ))

                self.root.after(0, lambda: (
                    self.status_lbl.config(text="● 2/2 Speak now: say 'Hello BRO'...", fg="#38BDF8"),
                    self.append_note("Calibration 2/2: Please say 'Hello BRO' normally for 2.5 seconds..."),
                ))
                speech_vals: list[float] = []
                for _ in range(50):  # 2.5s
                    if self.vad_stop_event.is_set():
                        break
                    try:
                        data = audio_q.get(timeout=1.0)
                    except queue.Empty:
                        continue
                    arr = np.asarray(data, dtype=np.float32)
                    speech_vals.append(float(np.sqrt(np.mean((arr - np.mean(arr)) ** 2))))

                speech_vals.sort()
                voice_rms = float(speech_vals[max(0, int(len(speech_vals) * 0.85) - 1)]) if speech_vals else 0.0
                if voice_rms > nf * 1.5:
                    thr = max(base_thr, min(voice_rms * 0.45, nf * 3.0))
                    barge_thr = max(voice_rms * 0.85, thr * 3.0, 1800.0)
                    voice_note = f"your voice RMS = {voice_rms:.0f}"
                else:
                    thr = base_thr
                    barge_thr = max(thr * 3.2, 2000.0)
                    voice_note = "no voice sample detected (using safe default)"

                self._vad_threshold = thr
                self._barge_threshold = barge_thr
                self.root.after(0, lambda: self.append_note(
                    f"Calibrated: noise = {nf:.0f}, {voice_note} | VAD = {thr:.0f}, Barge-in = {barge_thr:.0f}. Listening!"
                ))

                while self.vad_active and not self.vad_stop_event.is_set():
                    if not self.voice.is_speaking and not self.is_busy:
                        self.root.after(0, lambda: self.status_lbl.config(
                            text="● Listening (VAD)...", fg="#38BDF8"
                        ) if self.vad_active else None)
                    wav_bytes = self._listen_from_open_stream(
                        audio_q, sr, thr, silence_cutoff_sec=0.8
                    )
                    if not wav_bytes or not self.vad_active or self.vad_stop_event.is_set():
                        continue
                    self.root.after(0, lambda: self.status_lbl.config(
                        text="● Transcribing...", fg="#FBBF24"
                    ))
                    transcript = transcribe_wav_bytes(wav_bytes, language=self.stt_lang)
                    if not transcript:
                        continue
                    self.root.after(0, lambda t=transcript: (
                        self.append_turn("user", f"🎙 {t}"),
                        self.status_lbl.config(text="● Thinking...", fg="#7DD3FC"),
                    ))
                    if self._maybe_switch_reasoning(transcript):
                        msg_ack = f"Reasoning effort switched to {self.reasoning_effort}."
                        self.root.after(0, lambda r=msg_ack: (
                            self.append_turn("assistant", r),
                            self.status_lbl.config(text="● Listening (VAD)...", fg="#38BDF8"),
                        ))
                        if self.tts_enabled:
                            self._speak_async(msg_ack)
                        continue
                    self.active_turn_id = str(uuid.uuid4())
                    tid = self.active_turn_id
                    self.is_busy = True
                    self.root.after(0, lambda: self.send_btn.config(
                        state=tk.NORMAL, text="Stop", bg="#EF4444", fg="#FFFFFF", command=self.cancel_active_task
                    ))
                    res: dict = {}
                    try:
                        res = _http_json(
                            "POST",
                            f"{PC_URL}/chat",
                            {
                                "message": transcript,
                                "turn_id": tid,
                                "session_id": self.session_id,
                                "source_agent": "pc_desktop_ui",
                                "llm_provider": "deepseek",
                                "reasoning_effort": self.reasoning_effort,
                            },
                            timeout=80,
                        )
                        reply = (res.get("reply") or res.get("error") or "(empty response)").strip()
                    except Exception as exc:
                        reply = f"Error: {exc}"
                    finally:
                        self.is_busy = False
                        if self.active_turn_id == tid:
                            self.active_turn_id = None
                        self.root.after(0, lambda: self.send_btn.config(
                            state=tk.NORMAL, text="Send", bg="#38BDF8", fg="#0B1020", command=self.on_send
                        ))
                    if tid in self._cancelled_turns or bool(res.get("cancelled")):
                        continue
                    self.root.after(0, lambda r=reply: self.append_turn("assistant", r))
                    if self.tts_enabled and reply:
                        self._speak_async(reply)
        except Exception as exc:
            self.root.after(0, lambda e=exc: self.append_note(f"VAD mic error: {e}"))
            self.vad_active = False
            self.root.after(0, lambda: (
                self.mic_btn.config(text="🎙 VAD", bg="#1E293B", fg="#93C5FD"),
                self.status_lbl.config(text="● Mic error", fg="#EF4444"),
            ))
        finally:
            self._mic_lock.release()

    def append_note(self, text: str) -> None:
        self.chat.config(state=tk.NORMAL)
        self.chat.insert(tk.END, f"{text}\n\n", "sys_note")
        self.chat.see(tk.END)
        self.chat.config(state=tk.DISABLED)

    def append_turn(self, role: str, text: str) -> None:
        self.chat.config(state=tk.NORMAL)
        if role == "user":
            self.chat.insert(tk.END, "You\n", "user_hdr")
            self.chat.insert(tk.END, f" {text.strip()} \n\n", "user_body")
        else:
            self.chat.insert(tk.END, "✦ B.R.O.\n", "bro_hdr")
            self.chat.insert(tk.END, f"{text.strip()}\n\n", "bro_body")
        self.chat.see(tk.END)
        self.chat.config(state=tk.DISABLED)

    def sync_from_pi(self) -> None:
        self.status_lbl.config(text="● Syncing...", fg="#FBBF24")
        def _run() -> None:
            ok = False
            try:
                res = _http_json("POST", f"{PC_URL}/brain/sync", {}, timeout=12)
                ok = bool(res.get("ok"))
            except Exception:
                ok = False
            self.root.after(0, lambda: self.status_lbl.config(
                text="● Synced" if ok else "● Offline cache",
                fg="#34D399" if ok else "#F59E0B"
            ))
        threading.Thread(target=_run, daemon=True).start()

    def load_recent_context(self) -> None:
        try:
            res = _http_json("GET", f"{PI_URL}/context/recent?session_id={self.session_id}&limit=6", timeout=6)
            turns = res.get("turns") or []
            if turns:
                def _populate() -> None:
                    for t in turns:
                        r = "user" if t.get("role") == "user" else "assistant"
                        c = (t.get("content") or "").strip()
                        if c:
                            self.append_turn(r, c)
                self.root.after(0, _populate)
        except Exception:
            pass

    def attach_and_send(self) -> None:
        fpath = filedialog.askopenfilename(title="Select file for B.R.O. PC")
        if not fpath:
            return
        cur = self.input_box.get("1.0", tk.END).strip()
        prompt = f"{cur}\nAnalyze or handle file: {fpath}".strip()
        self.input_box.delete("1.0", tk.END)
        self.input_box.insert("1.0", prompt)

    def cancel_active_task(self) -> None:
        self.voice.stop_speaking()
        tid = self.active_turn_id
        if tid:
            self._cancelled_turns.add(tid)
            self.active_turn_id = None
            def _send_cancel() -> None:
                try:
                    _http_json("POST", f"{PC_URL}/chat/cancel", {"turn_id": tid}, timeout=4)
                except Exception:
                    pass
            threading.Thread(target=_send_cancel, daemon=True).start()
        self.is_busy = False
        self.send_btn.config(state=tk.NORMAL, text="Send", bg="#38BDF8", fg="#0B1020", command=self.on_send)
        self.status_lbl.config(text="● Cancelled", fg="#F59E0B")
        self.append_note("Task cancelled.")

    def on_send(self) -> None:
        if self.is_busy:
            self.cancel_active_task()
            return
        msg = self.input_box.get("1.0", tk.END).strip()
        if not msg:
            return
        self.input_box.delete("1.0", tk.END)
        self.append_turn("user", msg)
        if self._maybe_switch_reasoning(msg):
            self._finish_reply(f"Reasoning effort switched to {self.reasoning_effort}.")
            return
        tid = str(uuid.uuid4())
        self.active_turn_id = tid
        self.is_busy = True
        self.send_btn.config(state=tk.NORMAL, text="Stop", bg="#EF4444", fg="#FFFFFF", command=self.cancel_active_task)
        self.status_lbl.config(text="● Thinking...", fg="#7DD3FC")

        def _worker() -> None:
            cancelled = False
            try:
                res = _http_json(
                    "POST",
                    f"{PC_URL}/chat",
                    {
                        "message": msg,
                        "turn_id": tid,
                        "session_id": self.session_id,
                        "source_agent": "pc_desktop_ui",
                        "llm_provider": "deepseek",
                        "reasoning_effort": self.reasoning_effort,
                    },
                    timeout=80,
                )
                cancelled = bool(res.get("cancelled"))
                reply = (res.get("reply") or res.get("error") or "(empty response)").strip()
            except Exception as exc:
                reply = f"Error: {exc}"
            if tid in self._cancelled_turns or cancelled:
                return
            self.root.after(0, lambda: self._finish_reply(reply, tid))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_reply(self, reply: str, tid: str | None = None) -> None:
        if tid and tid in self._cancelled_turns:
            return
        if self.active_turn_id == tid:
            self.active_turn_id = None
        self.append_turn("assistant", reply)
        self.is_busy = False
        self.send_btn.config(state=tk.NORMAL, text="Send", bg="#38BDF8", fg="#0B1020", command=self.on_send)
        self.status_lbl.config(text="● Synced", fg="#34D399")
        self._speak_async(reply)


def main() -> None:
    root = tk.Tk()
    BroDesktopUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
