"""Strictly opt-in webcam capture and low-FPS streaming module gated by safety.py consent."""

from __future__ import annotations

import threading
import time
from typing import Callable

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore[assignment]

from config import JarvisConfig
from safety import SafetyError, SafetyGate


class CameraStreamManager:
    """
    Manages webcam access under strict privacy & Tier-3 consent rules:
    1. Disabled by default (CAMERA_ENABLED=False, LIVE_STREAM_ACTIVE=False).
       Never opens cv2.VideoCapture during initialization or normal voice turns.
    2. Requires explicit per-session Tier-3 approval via SafetyGate.
    3. Streams low-FPS JPEG frames (default 1 FPS) and auto-releases cap.release()
       on stop, cancel, or 60s of inactivity.
    4. Notifies HUD state callback so the red 'CAMERA LIVE' badge is shown.
    """

    def __init__(
        self,
        config: JarvisConfig,
        safety: SafetyGate,
        on_state_change: Callable[[bool], None] | None = None,
    ) -> None:
        self.config = config
        self.safety = safety
        self._on_state_change = on_state_change

        # Enforce disabled state on startup
        self.config.CAMERA_ENABLED = False
        self.config.LIVE_STREAM_ACTIVE = False

        self._cap: object | None = None
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._stream_thread: threading.Thread | None = None
        self._last_activity_ts: float = 0.0
        self._latest_jpeg: bytes | None = None

    def set_state_callback(self, callback: Callable[[bool], None] | None) -> None:
        """Register HUD callback invoked with True when camera is live, False when released."""
        self._on_state_change = callback

    def _notify_hud(self, active: bool) -> None:
        if self._on_state_change is not None:
            try:
                self._on_state_change(active)
            except Exception:
                pass

    def _ensure_approved_and_open(self, reason: str) -> None:
        if not self.safety.require_camera_approval(reason=reason):
            raise SafetyError("Camera access denied: explicit Tier-3 approval required.")
        if cv2 is None:
            raise RuntimeError("opencv-python (cv2) is required for webcam capture.")

        if self._cap is None:
            cap = cv2.VideoCapture(self.config.camera_index)
            if not cap.isOpened():
                cap.release()
                raise RuntimeError(f"Failed to open camera index {self.config.camera_index}.")
            self._cap = cap

        self.config.CAMERA_ENABLED = True
        self._last_activity_ts = time.monotonic()

    def capture_single_frame(self, reason: str = "Single webcam frame capture") -> bytes:
        """Capture one JPEG frame after explicit Tier-3 approval, then release immediately."""
        with self._lock:
            self._ensure_approved_and_open(reason)
            try:
                self._notify_hud(True)
                ok, frame = self._cap.read()  # type: ignore[attr-defined]
                if not ok or frame is None:
                    raise RuntimeError("Failed to read frame from webcam.")
                encoded_ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                if not encoded_ok:
                    raise RuntimeError("Failed to encode webcam frame as JPEG.")
                self._last_activity_ts = time.monotonic()
                return bytes(buf)
            finally:
                if not self.config.LIVE_STREAM_ACTIVE:
                    self.stop_stream()

    def start_stream(
        self,
        on_frame: Callable[[bytes], None] | None = None,
        reason: str = "Live webcam stream to Gemini",
    ) -> None:
        """Start low-FPS JPEG streaming after explicit Tier-3 approval."""
        with self._lock:
            if self.config.LIVE_STREAM_ACTIVE:
                self._last_activity_ts = time.monotonic()
                return

            self._ensure_approved_and_open(reason)
            self._stop_event.clear()
            self.config.LIVE_STREAM_ACTIVE = True
            self._notify_hud(True)

            def _loop() -> None:
                interval = 1.0 / max(1, self.config.camera_fps)
                while not self._stop_event.is_set():
                    elapsed_idle = time.monotonic() - self._last_activity_ts
                    if elapsed_idle >= self.config.camera_inactivity_timeout_sec:
                        self.stop_stream()
                        return

                    with self._lock:
                        cap = self._cap
                        if cap is None or not self.config.LIVE_STREAM_ACTIVE:
                            return
                        ok, frame = cap.read()  # type: ignore[attr-defined]
                        if ok and frame is not None and cv2 is not None:
                            enc_ok, buf = cv2.imencode(
                                ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75]
                            )
                            if enc_ok:
                                jpeg_bytes = bytes(buf)
                                self._latest_jpeg = jpeg_bytes
                                if on_frame is not None:
                                    try:
                                        on_frame(jpeg_bytes)
                                    except Exception:
                                        pass
                    self._stop_event.wait(interval)

            self._stream_thread = threading.Thread(
                target=_loop, daemon=True, name="jarvis-camera-stream"
            )
            self._stream_thread.start()

    def touch_activity(self) -> None:
        """Reset the 60-second inactivity timer when the user interacts with the stream."""
        self._last_activity_ts = time.monotonic()

    def get_latest_frame(self) -> bytes | None:
        """Return the most recent JPEG frame from an active stream."""
        return self._latest_jpeg

    def stop_stream(self) -> None:
        """Immediately release webcam hardware, revoke session approval, and clear HUD badge."""
        self._stop_event.set()
        with self._lock:
            if self._cap is not None:
                try:
                    self._cap.release()  # type: ignore[attr-defined]
                finally:
                    self._cap = None
            self.config.LIVE_STREAM_ACTIVE = False
            self.config.CAMERA_ENABLED = False
            self._latest_jpeg = None
            self.safety.revoke_camera_approval()
            self._notify_hud(False)
