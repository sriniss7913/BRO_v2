"""Desktop vision & Tier-3 gated GUI fallback actions."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

try:
    import pyautogui

    pyautogui.FAILSAFE = True
except ImportError:  # pragma: no cover
    pyautogui = None  # type: ignore[assignment]

try:
    import mss
    from PIL import Image
except ImportError:  # pragma: no cover
    mss = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]

from config import JarvisConfig
from memory_engine import MemoryEngine
from safety import ApprovalRequest, SafetyError, SafetyGate, SafetyTier


class DesktopOpsTools:
    """Provides on-demand screen capture and Tier-3 gated desktop click/type actions."""

    def __init__(
        self,
        config: JarvisConfig,
        safety: SafetyGate,
        memory: MemoryEngine,
    ) -> None:
        self.config = config
        self.safety = safety
        self.memory = memory

    def capture_screen(self, region: tuple[int, int, int, int] | None = None) -> dict[str, Any]:
        """Capture a screenshot to a temp PNG file for multimodal inspection."""
        tmp_dir = self.config.data_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=str(tmp_dir),
            prefix="desktop_",
            suffix=".png",
            delete=False,
        ) as tf:
            out_path = Path(tf.name)

        if mss is not None and Image is not None:
            with mss.mss() as sct:
                if region is not None:
                    left, top, width, height = region
                    monitor = {"left": left, "top": top, "width": width, "height": height}
                else:
                    monitor = sct.monitors[1]
                raw = sct.grab(monitor)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                img.save(str(out_path), format="PNG")
        elif pyautogui is not None:
            img = pyautogui.screenshot(region=region)
            img.save(str(out_path))
        else:
            raise RuntimeError("mss/Pillow or pyautogui is required for capture_screen.")

        self.memory.record_file_artifact(out_path, "created", summary="Desktop screenshot")
        return {"ok": True, "path": str(out_path)}

    def desktop_click(
        self,
        x: int,
        y: int,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Click at screen coordinates (Tier-3 gated)."""
        req = ApprovalRequest(
            action="desktop_click",
            tier=SafetyTier.TIER_3_CRITICAL,
            reason="Automated desktop mouse click requires explicit Tier-3 approval",
            required_phrase="APPROVE DESKTOP",
            details={"x": str(x), "y": str(y), "button": button},
        )
        if not self.safety.request_approval(req):
            raise SafetyError("Tier-3 desktop_click blocked by safety gate.")
        if pyautogui is None:
            raise RuntimeError("pyautogui is required for desktop_click.")
        pyautogui.FAILSAFE = True
        pyautogui.click(x=int(x), y=int(y), button=button, clicks=int(clicks))
        return {"ok": True, "x": int(x), "y": int(y)}

    def desktop_type(self, text: str, interval: float = 0.01) -> dict[str, Any]:
        """Type text into the active desktop window (Tier-3 gated)."""
        req = ApprovalRequest(
            action="desktop_type",
            tier=SafetyTier.TIER_3_CRITICAL,
            reason="Automated desktop keyboard input requires explicit Tier-3 approval",
            required_phrase="APPROVE DESKTOP",
            details={"chars": str(len(text))},
        )
        if not self.safety.request_approval(req):
            raise SafetyError("Tier-3 desktop_type blocked by safety gate.")
        if pyautogui is None:
            raise RuntimeError("pyautogui is required for desktop_type.")
        pyautogui.FAILSAFE = True
        pyautogui.write(text, interval=interval)
        return {"ok": True, "chars": len(text)}
