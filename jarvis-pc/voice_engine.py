"""Low-cost hybrid voice pipeline: mic WAV capture, sentence-streamed edge-tts + miniaudio playback, barge-in."""

from __future__ import annotations

import asyncio
import collections
import io
import logging
import os
import queue
import re
import threading
import time
import wave
from typing import AsyncIterator, Callable

from config import JarvisConfig

logger = logging.getLogger(__name__)

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

try:
    import sounddevice as sd
except ImportError:  # pragma: no cover
    sd = None  # type: ignore[assignment]

try:
    import edge_tts
except ImportError:  # pragma: no cover
    edge_tts = None  # type: ignore[assignment]

try:
    import miniaudio
except ImportError:  # pragma: no cover
    miniaudio = None  # type: ignore[assignment]


_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_ABBREV_END_RE = re.compile(
    r"(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e)\.$",
    re.IGNORECASE,
)
_DECIMAL_OR_URL_DOT_RE = re.compile(r"\d\.\d")


def clean_tts_text(text: str) -> str:
    """Strip Markdown formatting and shorten raw URLs for natural speech."""
    text = re.sub(r"```[\s\S]*?```", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://([^\s/]+)\S*", r"\1", text)
    text = re.sub(r"(?m)^\s*[-*+]\s+", "", text)
    text = re.sub(r"[*_`#~>|[\]{}()\\]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


class SentenceSplitter:
    """Incrementally splits streamed text chunks into speakable sentences."""

    def __init__(self, min_chars: int = 4) -> None:
        self._buffer = ""
        self._min_chars = min_chars

    def feed(self, chunk: str) -> list[str]:
        """Feed a text delta and return any completed, cleaned sentences."""
        if not chunk:
            return []
        self._buffer += chunk

        completed: list[str] = []
        while True:
            match = _SENTENCE_BOUNDARY_RE.search(self._buffer)
            if match is None:
                break
            candidate = self._buffer[: match.start()].strip()
            rest = self._buffer[match.end() :]

            # Do not split on abbreviations like "Dr." or "Mr."
            if _ABBREV_END_RE.search(candidate):
                # Look for the next boundary after this abbreviation
                next_match = _SENTENCE_BOUNDARY_RE.search(self._buffer, pos=match.end())
                if next_match is None:
                    break
                candidate = self._buffer[: next_match.start()].strip()
                rest = self._buffer[next_match.end() :]

            self._buffer = rest
            cleaned = clean_tts_text(candidate)
            if not cleaned or not any(ch.isalnum() for ch in cleaned):
                continue
            if len(cleaned) < self._min_chars and completed:
                completed[-1] = f"{completed[-1]} {cleaned}"
            else:
                completed.append(cleaned)

        return completed

    def flush(self) -> str | None:
        """Flush any remaining buffered text at the end of a stream."""
        cleaned = clean_tts_text(self._buffer)
        self._buffer = ""
        if not cleaned or not any(ch.isalnum() for ch in cleaned):
            return None
        return cleaned


class StreamingSentenceTTS:
    """
    Pipelined sentence-by-sentence TTS:
      sentence_queue -> synthesizer task (edge-tts + miniaudio) -> audio_queue -> playback task (sounddevice)
    """

    def __init__(
        self,
        voice_engine: "VoiceEngine",
        synthesize_fn: Callable[[str], Any] | None = None,
        play_fn: Callable[[bytes, int], None] | None = None,
    ) -> None:
        self.voice_engine = voice_engine
        self.config = voice_engine.config
        self._synthesize_fn = synthesize_fn
        self._play_fn = play_fn
        self._splitter = SentenceSplitter()
        self._sentence_queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._audio_queue: asyncio.Queue[tuple[bytes, int] | None] = asyncio.Queue()
        self._synth_task: asyncio.Task[None] | None = None
        self._play_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start concurrent synthesizer and playback background tasks."""
        self.voice_engine._barge_in_event.clear()
        self._synth_task = asyncio.create_task(self._synthesizer_worker(), name="tts-synth")
        self._play_task = asyncio.create_task(self._playback_worker(), name="tts-play")

    async def feed(self, chunk: str) -> None:
        """Feed a streamed LLM text delta into the sentence splitter."""
        for sentence in self._splitter.feed(chunk):
            await self._sentence_queue.put(sentence)

    async def finish(self) -> None:
        """Flush remaining text, wait for all queued sentences to synthesize and play."""
        tail = self._splitter.flush()
        if tail:
            await self._sentence_queue.put(tail)
        await self._sentence_queue.put(None)
        if self._synth_task is not None:
            await self._synth_task
        if self._play_task is not None:
            await self._play_task

    async def _default_synthesize_pcm(self, sentence: str) -> tuple[bytes, int] | None:
        if edge_tts is None or miniaudio is None:
            logger.warning("edge-tts or miniaudio unavailable; skipping TTS for %r", sentence)
            return None

        try:
            communicate = edge_tts.Communicate(
                sentence,
                voice=self.config.tts_voice,
                rate=self.config.tts_rate,
            )
            mp3_chunks: list[bytes] = []
            async for item in communicate.stream():
                if self.voice_engine._barge_in_event.is_set():
                    return None
                if item["type"] == "audio":
                    mp3_chunks.append(item["data"])
            mp3_bytes = b"".join(mp3_chunks)
            if not mp3_bytes:
                return None

            decoded = miniaudio.decode(
                mp3_bytes,
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=1,
                sample_rate=24000,
            )
            return bytes(decoded.samples), int(decoded.sample_rate)
        except Exception as exc:
            logger.warning(
                "edge-tts failed (%s, rate=%s): %s | sentence=%r",
                self.config.tts_voice,
                self.config.tts_rate,
                exc,
                sentence,
            )
            return None

    async def _synthesizer_worker(self) -> None:
        try:
            while True:
                sentence = await self._sentence_queue.get()
                if sentence is None:
                    break
                if self.voice_engine._barge_in_event.is_set():
                    continue
                if self._synthesize_fn is not None:
                    res = await self._synthesize_fn(sentence)
                else:
                    res = await self._default_synthesize_pcm(sentence)
                if res is not None:
                    await self._audio_queue.put(res)
        finally:
            await self._audio_queue.put(None)

    def _default_play_pcm(self, pcm_bytes: bytes, sample_rate: int) -> None:
        if not pcm_bytes or self.voice_engine._barge_in_event.is_set():
            return
        if sd is None or np is None:
            return
        pcm = np.frombuffer(pcm_bytes, dtype=np.int16)
        sd.play(pcm, samplerate=sample_rate, device=self.config.speaker_device_index)
        total_sec = len(pcm) / max(1, sample_rate)
        elapsed = 0.0
        step = 0.05
        while elapsed < total_sec:
            if self.voice_engine._barge_in_event.is_set():
                sd.stop()
                return
            threading.Event().wait(step)
            elapsed += step

    async def _playback_worker(self) -> None:
        try:
            while True:
                item = await self._audio_queue.get()
                if item is None:
                    break
                pcm_bytes, sample_rate = item
                if self.voice_engine._barge_in_event.is_set():
                    continue
                self.voice_engine._is_speaking = True
                if self._play_fn is not None:
                    await asyncio.to_thread(self._play_fn, pcm_bytes, sample_rate)
                else:
                    await asyncio.to_thread(self._default_play_pcm, pcm_bytes, sample_rate)
        finally:
            self.voice_engine._is_speaking = False
            self.voice_engine._last_playback_end_ts = time.monotonic()


class VoiceEngine:
    """Manages microphone capture, optional wake-word detection, and cancellable TTS playback."""

    def __init__(self, config: JarvisConfig) -> None:
        self.config = config
        self._barge_in_event = threading.Event()
        self._is_speaking = False
        self._recording = False
        self._recorded_frames: list[object] = []
        self._input_stream: object | None = None
        self._noise_floor: float | None = None
        self._pcm_play_queue: queue.Queue[bytes | None] = queue.Queue()
        self._pcm_out_stream: object | None = None
        self._pcm_play_thread: threading.Thread | None = None
        self._pcm_play_stop = threading.Event()
        self._last_playback_end_ts: float = 0.0

    @property
    def is_speaking(self) -> bool:
        return self._is_speaking

    def stop_speaking(self) -> None:
        """Trigger instant barge-in cancellation of active TTS playback."""
        self._barge_in_event.set()
        if sd is not None:
            try:
                sd.stop()
            except Exception:
                pass

    # === Microphone Capture (Push-to-Talk & Fixed Duration) ===

    def record_wav_bytes(self, duration_sec: float = 5.0) -> bytes:
        """Record audio from the default microphone and return WAV bytes."""
        if sd is None or np is None:
            raise RuntimeError("sounddevice and numpy are required for microphone recording.")

        sr = self.config.mic_sample_rate
        frames = int(duration_sec * sr)
        audio = sd.rec(frames, samplerate=sr, channels=1, dtype="int16")
        sd.wait()
        return self._pcm16_to_wav(audio, sr)

    def start_push_to_talk(self) -> None:
        """Begin non-blocking push-to-talk mic capture; triggers barge-in immediately."""
        if sd is None or np is None:
            raise RuntimeError("sounddevice and numpy are required for push-to-talk.")

        self.stop_speaking()
        self._recorded_frames = []
        self._recording = True

        def _callback(indata: object, _frames: int, _time: object, _status: object) -> None:
            if self._recording:
                self._recorded_frames.append(indata.copy())  # type: ignore[attr-defined]

        stream = sd.InputStream(
            samplerate=self.config.mic_sample_rate,
            channels=1,
            dtype="int16",
            callback=_callback,
        )
        stream.start()
        self._input_stream = stream

    def stop_push_to_talk(self) -> bytes:
        """Stop push-to-talk capture and return recorded WAV bytes."""
        self._recording = False
        if self._input_stream is not None:
            try:
                self._input_stream.stop()  # type: ignore[attr-defined]
                self._input_stream.close()  # type: ignore[attr-defined]
            finally:
                self._input_stream = None

        if not self._recorded_frames or np is None:
            return b""
        combined = np.concatenate(self._recorded_frames, axis=0)
        return self._pcm16_to_wav(combined, self.config.mic_sample_rate)

    @staticmethod
    def _compute_raw_rms(samples: object) -> float:
        if np is None or len(samples) == 0:  # type: ignore[arg-type]
            return 0.0
        arr = np.asarray(samples, dtype=np.float32)
        return float(np.sqrt(np.mean(arr * arr)))

    @staticmethod
    def _compute_rms(samples: object) -> float:
        """Compute AC RMS after subtracting DC offset so hardware bias never inflates noise_floor."""
        if np is None or len(samples) == 0:  # type: ignore[arg-type]
            return 0.0
        arr = np.asarray(samples, dtype=np.float32)
        ac = arr - np.mean(arr)
        return float(np.sqrt(np.mean(ac * ac)))

    def calibrate_noise_floor(
        self,
        duration_sec: float = 0.6,
        warmup_sec: float = 0.4,
        chunk_ms: int = 50,
    ) -> float:
        """
        Calibrate ambient mic RMS:
        1. Discard first `warmup_sec` (400ms) to skip USB mic open-stream pops.
        2. Measure `duration_sec` (600ms) of DC-removed frame RMS.
        3. Use the median frame RMS (capped at VAD_MAX_NOISE_FLOOR).
        """
        if sd is None or np is None:
            raise RuntimeError("sounddevice and numpy are required for noise floor calibration.")

        sr = self.config.mic_sample_rate
        chunk_samples = max(1, int(sr * chunk_ms / 1000))
        warmup_chunks = max(0, int(round(warmup_sec * 1000 / chunk_ms)))
        sample_chunks = max(1, int(round(duration_sec * 1000 / chunk_ms)))

        raw_values: list[float] = []
        dc_values: list[float] = []

        with sd.InputStream(
            samplerate=sr,
            channels=1,
            dtype="int16",
            blocksize=chunk_samples,
            device=self.config.mic_device_index,
        ) as stream:
            for _ in range(warmup_chunks):
                stream.read(chunk_samples)
            for _ in range(sample_chunks):
                data, _ = stream.read(chunk_samples)
                raw_values.append(self._compute_raw_rms(data))
                dc_values.append(self._compute_rms(data))

        raw_median = float(np.median(raw_values)) if raw_values else 0.0
        dc_median = float(np.median(dc_values)) if dc_values else 0.0
        capped = min(dc_median, self.config.vad_max_noise_floor)
        self._noise_floor = capped
        logger.info(
            "[VAD] Calibrated noise_floor=%.1f (raw_rms=%.1f, dc_removed_rms=%.1f, cap=%.1f)",
            self._noise_floor,
            raw_median,
            dc_median,
            self.config.vad_max_noise_floor,
        )
        return self._noise_floor

    def get_vad_threshold(self) -> float:
        """Compute adaptive RMS threshold from calibrated noise floor and config caps."""
        raw = max(
            self.config.vad_min_rms,
            (self._noise_floor or 0.0) * self.config.vad_energy_multiplier,
        )
        return min(raw, self.config.vad_max_threshold)

    def listen_until_silence(
        self,
        pre_roll_sec: float = 0.3,
        silence_cutoff_sec: float | None = None,
        chunk_ms: int = 50,
        speech_threshold: float | None = None,
        max_duration_sec: float | None = None,
        min_speech_ms: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> bytes:
        """
        Adaptive RMS-based VAD capture with ~300ms pre-roll buffer, min-speech click filter,
        downward idle noise tracking, and configurable trailing silence cutoff.
        """
        if sd is None or np is None:
            raise RuntimeError("sounddevice and numpy are required for VAD listening.")

        sr = self.config.mic_sample_rate
        silence_sec = (
            silence_cutoff_sec
            if silence_cutoff_sec is not None
            else self.config.vad_silence_ms / 1000.0
        )
        max_sec = (
            max_duration_sec
            if max_duration_sec is not None
            else float(self.config.vad_max_utterance_sec)
        )
        min_speech = (
            min_speech_ms if min_speech_ms is not None else self.config.vad_min_speech_ms
        )

        chunk_samples = max(1, int(sr * chunk_ms / 1000))
        pre_roll_chunks = max(1, int(round(pre_roll_sec * 1000 / chunk_ms)))
        silence_cutoff_chunks = max(1, int(round(silence_sec * 1000 / chunk_ms)))
        max_chunks = max(1, int(round(max_sec * 1000 / chunk_ms)))
        min_speech_chunks = max(1, int(round(min_speech / chunk_ms)))

        threshold = speech_threshold if speech_threshold is not None else self.get_vad_threshold()

        pre_roll: collections.deque[object] = collections.deque(maxlen=pre_roll_chunks)
        recorded: list[object] = []
        triggered = False
        silent_chunks = 0
        speech_chunks = 0

        with sd.InputStream(
            samplerate=sr,
            channels=1,
            dtype="int16",
            blocksize=chunk_samples,
            device=self.config.mic_device_index,
        ) as stream:
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                data, _ = stream.read(chunk_samples)
                chunk = data.copy()
                rms = self._compute_rms(chunk)

                if not triggered:
                    pre_roll.append(chunk)
                    if rms < threshold and self._noise_floor is not None and rms < self._noise_floor:
                        # Slowly adapt noise floor downward while idle
                        self._noise_floor = 0.9 * self._noise_floor + 0.1 * rms
                        if speech_threshold is None:
                            threshold = self.get_vad_threshold()
                    if rms >= threshold:
                        triggered = True
                        recorded.extend(pre_roll)
                        silent_chunks = 0
                        speech_chunks = 1
                        logger.info("[VAD] Speech start (rms=%.1f, threshold=%.1f)", rms, threshold)
                else:
                    recorded.append(chunk)
                    if rms < threshold:
                        silent_chunks += 1
                    else:
                        silent_chunks = 0
                        speech_chunks += 1

                    if silent_chunks >= silence_cutoff_chunks:
                        if speech_chunks < min_speech_chunks:
                            # Brief click/tap below VAD_MIN_SPEECH_MS: discard and keep listening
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
        duration_s = len(combined) / float(sr)
        logger.info("[VAD] Utterance captured (duration=%.2fs)", duration_s)
        return self._pcm16_to_wav(combined, sr)

    @staticmethod
    def _pcm16_to_wav(samples: object, sample_rate: int) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(samples.tobytes())  # type: ignore[attr-defined]
        return buf.getvalue()

    # === Optional Offline Wake-Word Listener (openWakeWord + ONNX) ===

    def play_wake_chime(self) -> None:
        """Play a short, clean activation chime through the speakers."""
        if sd is not None and np is not None:
            try:
                sr = 24000
                t1 = np.linspace(0, 0.08, int(sr * 0.08), endpoint=False)
                t2 = np.linspace(0, 0.10, int(sr * 0.10), endpoint=False)
                tone1 = 0.2 * np.sin(2 * np.pi * 880.0 * t1)
                tone2 = 0.2 * np.sin(2 * np.pi * 1318.5 * t2)
                chime = np.concatenate([tone1, tone2]).astype(np.float32)
                sd.play(chime, samplerate=sr, device=self.config.speaker_device_index)
                sd.wait()
                return
            except Exception as exc:
                logger.warning("sounddevice wake chime failed: %s", exc)

        try:
            import winsound

            winsound.Beep(880, 120)
        except Exception:
            pass

    def _create_wake_word_model(self) -> object:
        """Instantiate openWakeWord Model with ONNX Runtime backend."""
        from openwakeword.model import Model  # type: ignore[import-not-found]

        model_name = self.config.wake_word_model
        try:
            return Model(wakeword_models=[model_name], inference_framework="onnx")
        except Exception as exc:
            logger.warning(
                "Could not load wakeword model %r (%s); loading default ONNX wakeword models",
                model_name,
                exc,
            )
            return Model(inference_framework="onnx")

    def wait_for_wake_word(self, stop_event: threading.Event) -> bool:
        """
        Stream 16kHz mono PCM locally into openWakeWord (ONNX) with zero network/API calls.
        Returns True when the wake word triggers, or False if stop_event is set.
        """
        if sd is None or np is None:
            raise RuntimeError("sounddevice and numpy are required for wake-word standby.")

        oww = self._create_wake_word_model()
        chunk_samples = 1280  # 80ms @ 16kHz
        threshold = self.config.wake_word_threshold

        with sd.InputStream(
            samplerate=16000,
            channels=1,
            dtype="int16",
            blocksize=chunk_samples,
            device=self.config.mic_device_index,
        ) as stream:
            while not stop_event.is_set():
                data, _ = stream.read(chunk_samples)
                preds = oww.predict(data.flatten())  # type: ignore[attr-defined]
                if any(float(score) >= threshold for score in preds.values()):
                    self.stop_speaking()
                    return True
        return False

    def start_wake_word_listener(
        self,
        on_wake: Callable[[], None],
        stop_event: threading.Event,
    ) -> threading.Thread | None:
        """Start optional offline openWakeWord listener if enabled in config."""
        if not self.config.wake_word_enabled:
            return None

        def _worker() -> None:
            try:
                oww = self._create_wake_word_model()
            except Exception as exc:
                logger.warning("Wake-word listener unavailable: %s", exc)
                return
            if sd is None or np is None:
                return

            chunk_samples = 1280  # 80ms @ 16kHz
            threshold = self.config.wake_word_threshold
            with sd.InputStream(
                samplerate=16000,
                channels=1,
                dtype="int16",
                blocksize=chunk_samples,
                device=self.config.mic_device_index,
            ) as stream:
                while not stop_event.is_set():
                    data, _ = stream.read(chunk_samples)
                    preds = oww.predict(data.flatten())
                    if any(float(score) >= threshold for score in preds.values()):
                        self.stop_speaking()
                        on_wake()

        thread = threading.Thread(target=_worker, daemon=True, name="jarvis-wakeword")
        thread.start()
        return thread
        
# === Low-Cost Hybrid TTS (edge-tts -> miniaudio -> sounddevice) ===

    @staticmethod
    def _clean_for_tts(text: str) -> str:
        """Strip markdown/symbols that cause edge-tts to raise NoAudioReceived."""
        text = re.sub(r"```[\s\S]*?```", " ", text)          # drop fenced code blocks
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)  # [label](url) -> label
        text = re.sub(r"[*_`#~>|[\]{}()\\]", " ", text)       # drop markdown symbols
        text = re.sub(r"\s+", " ", text).strip()
        return text

    async def _synthesize_mp3(self, text: str) -> bytes:
        if edge_tts is None:
            raise RuntimeError("edge-tts is required for hybrid_tts output.")

        cleaned = self._clean_for_tts(text)
        # Skip chunks that have no speakable letters or numbers (e.g. "...", "---")
        if not any(ch.isalnum() for ch in cleaned):
            return b""

        try:
            tts_rate = os.getenv("TTS_RATE", "+25%").strip() or "+25%"
            communicate = edge_tts.Communicate(cleaned, self.config.tts_voice, rate=tts_rate)
            audio_chunks: list[bytes] = []
            async for item in communicate.stream():
                if self._barge_in_event.is_set():
                    return b""
                if item["type"] == "audio":
                    audio_chunks.append(item["data"])
            return b"".join(audio_chunks)
        except Exception as exc:
            # Never crash the main loop if edge-tts rejects a chunk or has a network hiccup
            logger.warning("TTS warning (%s): %s | text=%r", self.config.tts_voice, exc, cleaned)
            return b""

    def _play_mp3_bytes(self, mp3_bytes: bytes) -> None:
        if not mp3_bytes or self._barge_in_event.is_set():
            return
        if miniaudio is None or sd is None or np is None:
            return

        decoded = miniaudio.decode(
            mp3_bytes,
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=24000,
        )
        pcm = np.frombuffer(decoded.samples, dtype=np.int16)
        sd.play(pcm, samplerate=decoded.sample_rate)
        # Poll in small increments so barge-in stops playback immediately
        total_sec = len(pcm) / max(1, decoded.sample_rate)
        elapsed = 0.0
        step = 0.05
        while elapsed < total_sec:
            if self._barge_in_event.is_set():
                sd.stop()
                return
            threading.Event().wait(step)
            elapsed += step

    async def speak_text(self, text: str) -> None:
        """Speak a single text string via edge-tts + miniaudio."""
        if not text.strip():
            return
        self._barge_in_event.clear()
        self._is_speaking = True
        try:
            mp3 = await self._synthesize_mp3(text)
            if mp3 and not self._barge_in_event.is_set():
                await asyncio.to_thread(self._play_mp3_bytes, mp3)
        finally:
            self._is_speaking = False

    async def speak_stream(self, chunks: AsyncIterator[str]) -> str:
        """
        Consume streamed text chunks, split completed sentences in real time,
        and speak each sentence with zero audio-output token charges.
        Returns the full concatenated response text.
        """
        self._barge_in_event.clear()
        self._is_speaking = True
        splitter = SentenceSplitter()
        full_parts: list[str] = []

        try:
            async for chunk in chunks:
                full_parts.append(chunk)
                for sentence in splitter.feed(chunk):
                    if self._barge_in_event.is_set():
                        break
                    mp3 = await self._synthesize_mp3(sentence)
                    if mp3 and not self._barge_in_event.is_set():
                        await asyncio.to_thread(self._play_mp3_bytes, mp3)

            tail = splitter.flush()
            if tail and not self._barge_in_event.is_set():
                mp3 = await self._synthesize_mp3(tail)
                if mp3 and not self._barge_in_event.is_set():
                    await asyncio.to_thread(self._play_mp3_bytes, mp3)
        finally:
            self._is_speaking = False

        return "".join(full_parts)

    # === Native Live Streaming PCM (16kHz Mic In / 24kHz Speaker Out) ===

    async def iter_pcm16_chunks(
        self,
        stop_event: threading.Event,
        chunk_ms: int = 100,
    ) -> AsyncIterator[bytes]:
        """Yield raw 16-bit 16kHz mono PCM mic chunks (100ms default) until stop_event is set."""
        if sd is None:
            raise RuntimeError("sounddevice is required for native_live microphone streaming.")

        sr = 16000
        chunk_samples = max(1, int(sr * chunk_ms / 1000))
        pcm_queue: queue.Queue[bytes] = queue.Queue(maxsize=64)

        def _callback(indata: bytes, _frames: int, _time: object, status: object) -> None:
            if status:
                logger.warning("Mic input status: %s", status)
            if stop_event.is_set():
                return
            try:
                pcm_queue.put_nowait(bytes(indata))
            except queue.Full:
                pass

        stream = sd.RawInputStream(
            samplerate=sr,
            channels=1,
            dtype="int16",
            blocksize=chunk_samples,
            device=self.config.mic_device_index,
            callback=_callback,
        )
        stream.start()
        try:
            while not stop_event.is_set():
                try:
                    chunk = await asyncio.to_thread(pcm_queue.get, True, 0.1)
                    yield chunk
                except queue.Empty:
                    continue
        finally:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def start_pcm_playback(self) -> None:
        """Start 24kHz 16-bit mono PCM RawOutputStream playback worker."""
        if sd is None:
            raise RuntimeError("sounddevice is required for native_live audio playback.")
        if self._pcm_play_thread is not None and self._pcm_play_thread.is_alive():
            return

        self._pcm_play_stop.clear()
        self._pcm_out_stream = sd.RawOutputStream(
            samplerate=24000,
            channels=1,
            dtype="int16",
            device=self.config.speaker_device_index,
        )
        self._pcm_out_stream.start()  # type: ignore[attr-defined]

        def _writer() -> None:
            while not self._pcm_play_stop.is_set():
                try:
                    chunk = self._pcm_play_queue.get(timeout=0.05)
                except queue.Empty:
                    if self._is_speaking:
                        self._is_speaking = False
                        self._last_playback_end_ts = time.monotonic()
                    continue
                if chunk is None:
                    break
                stream = self._pcm_out_stream
                if stream is not None and not self._pcm_play_stop.is_set():
                    try:
                        self._is_speaking = True
                        stream.write(chunk)  # type: ignore[attr-defined]
                    except Exception:
                        pass
                    finally:
                        if self._pcm_play_queue.empty():
                            self._is_speaking = False
                            self._last_playback_end_ts = time.monotonic()

        self._pcm_play_thread = threading.Thread(
            target=_writer, daemon=True, name="jarvis-pcm24-out"
        )
        self._pcm_play_thread.start()

    def enqueue_pcm24(self, pcm_bytes: bytes) -> None:
        """Queue 24kHz PCM audio bytes for immediate playback."""
        if pcm_bytes and not self._pcm_play_stop.is_set():
            self._is_speaking = True
            self._pcm_play_queue.put(pcm_bytes)

    @property
    def is_speaker_active_or_cooling(self) -> bool:
        """Return True while audio is queued/playing or within LIVE_SPEAKER_COOLDOWN_MS."""
        if self._is_speaking or not self._pcm_play_queue.empty():
            return True
        if self._last_playback_end_ts <= 0.0:
            return False
        elapsed_ms = (time.monotonic() - self._last_playback_end_ts) * 1000.0
        return elapsed_ms < self.config.live_speaker_cooldown_ms

    def should_gate_mic(self, manually_muted: bool = False) -> bool:
        """Return True if outgoing mic PCM chunks should be suppressed."""
        if manually_muted:
            return True
        if not self.config.live_allow_barge_in and self.is_speaker_active_or_cooling:
            return True
        return False

    def flush_pcm_playback(self) -> None:
        """Immediately flush queued 24kHz audio and abort output stream for instant barge-in."""
        while True:
            try:
                self._pcm_play_queue.get_nowait()
            except queue.Empty:
                break
        self._is_speaking = False
        self._last_playback_end_ts = 0.0
        stream = self._pcm_out_stream
        if stream is not None:
            try:
                stream.abort()  # type: ignore[attr-defined]
                stream.start()  # type: ignore[attr-defined]
            except Exception:
                pass

    def stop_pcm_playback(self) -> None:
        """Stop the 24kHz PCM playback worker and close RawOutputStream."""
        self._pcm_play_stop.set()
        self.flush_pcm_playback()
        self._pcm_play_queue.put(None)
        if self._pcm_play_thread is not None:
            self._pcm_play_thread.join(timeout=1.0)
            self._pcm_play_thread = None
        if self._pcm_out_stream is not None:
            try:
                self._pcm_out_stream.stop()  # type: ignore[attr-defined]
                self._pcm_out_stream.close()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._pcm_out_stream = None
