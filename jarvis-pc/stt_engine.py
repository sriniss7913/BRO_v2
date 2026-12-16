"""Local faster-whisper STT helper for B.R.O. PC (`F:\\BRO\\jarvis-pc\\stt_engine.py`)."""

from __future__ import annotations

import io
import re
import threading
import wave

import numpy as np

_MODEL_LOCK = threading.Lock()
_MODEL = None

DOMAIN_PROMPT = (
    "B.R.O., tonypi, jarvis-pc, Srini, C:\\Users\\srini\\Downloads, "
    "PDF, receipt, DeepSeek, Gemini, Verda, tool steps, planner, screenshot, brain/user.md"
)


def get_whisper_model():
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        from faster_whisper import WhisperModel

        try:
            _MODEL = WhisperModel("small", device="cuda", compute_type="float16")
        except Exception:
            try:
                _MODEL = WhisperModel("small", device="cpu", compute_type="int8", cpu_threads=4)
            except Exception:
                _MODEL = WhisperModel("base", device="cpu", compute_type="int8", cpu_threads=4)
        return _MODEL


def _is_hallucination(text: str) -> bool:
    cleaned = re.sub(r"[^\w\s]", "", text, flags=re.UNICODE).strip().lower()
    if len(cleaned) < 2:
        return True
    words = cleaned.split()
    if len(words) >= 6 and len(set(words)) <= 2:
        return True
    return False


def transcribe_wav_bytes(wav_bytes: bytes, language: str = "auto") -> str:
    """Transcribe 16kHz PCM WAV bytes to text using local faster-whisper."""
    if not wav_bytes or len(wav_bytes) < 1600:
        return ""

    # Decode 16kHz PCM16 WAV directly to float32 numpy array (bypasses PyAV metadata_errors issue)
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            frames = wf.getnframes()
            sr = wf.getframerate() or 16000
            if frames / float(sr) < 0.45:
                return ""
            raw_pcm = wf.readframes(frames)
    except Exception:
        return ""

    audio_f32 = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if audio_f32.size == 0:
        return ""

    # Resample to 16kHz for Whisper if captured at device native rate (e.g. 44100Hz Bluetooth)
    if sr != 16000 and audio_f32.size > 1:
        target_len = max(1, int(round(audio_f32.size * 16000.0 / float(sr))))
        x_old = np.linspace(0.0, 1.0, num=audio_f32.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
        audio_f32 = np.interp(x_new, x_old, audio_f32).astype(np.float32)

    # Remove DC offset and normalize quiet mic input (e.g. far-field webcam mic)
    audio_f32 = audio_f32 - float(np.mean(audio_f32))
    peak = float(np.max(np.abs(audio_f32)))
    if peak < 0.008:
        return ""
    if peak < 0.35:
        audio_f32 = np.clip(audio_f32 * (0.6 / peak), -1.0, 1.0)

    model = get_whisper_model()
    lang_arg = None if not language or language == "auto" else language
    segments, _info = model.transcribe(
        audio_f32,
        language=lang_arg,
        beam_size=1,
        vad_filter=True,
        condition_on_previous_text=False,
        initial_prompt=DOMAIN_PROMPT,
    )
    text = " ".join((seg.text or "").strip() for seg in segments).strip()
    if not text or _is_hallucination(text):
        return ""
    return text
