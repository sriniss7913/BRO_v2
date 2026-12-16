"""On-demand screen capture, active window focus, and GUI automation."""

from __future__ import annotations

import io
from typing import Any

try:
    import mss
except ImportError:  # pragma: no cover
    mss = None  # type: ignore[assignment]

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]

try:
    import pygetwindow as gw
except ImportError:  # pragma: no cover
    gw = None  # type: ignore[assignment]

try:
    import pyautogui
except ImportError:  # pragma: no cover
    pyautogui = None  # type: ignore[assignment]


class GuiVisionTools:
    """Provides on-demand screenshot capture, window management, and GUI input."""

    def capture_screenshot(self, monitor_index: int = 1, max_width: int = 1280) -> bytes:
        """Capture a screenshot as JPEG bytes using mss and Pillow."""
        if mss is None or Image is None:
            raise RuntimeError("mss and Pillow are required for screen capture.")

        with mss.mss() as sct:
            monitors = sct.monitors
            idx = monitor_index if 0 <= monitor_index < len(monitors) else 1
            raw = sct.grab(monitors[idx])
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        if img.width > max_width:
            ratio = max_width / float(img.width)
            img = img.resize((max_width, int(img.height * ratio)))

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return buf.getvalue()

    def get_active_window(self) -> dict[str, Any]:
        """Return metadata about the currently focused window."""
        if gw is None:
            return {"ok": False, "error": "pygetwindow is not installed."}
        win = gw.getActiveWindow()
        if win is None:
            return {"ok": True, "title": None}
        return {
            "ok": True,
            "title": win.title,
            "left": win.left,
            "top": win.top,
            "width": win.width,
            "height": win.height,
        }

    def focus_window(self, title_substring: str) -> dict[str, Any]:
        """Find and activate a window whose title contains title_substring."""
        if gw is None:
            return {"ok": False, "error": "pygetwindow is not installed."}
        matches = gw.getWindowsWithTitle(title_substring)
        if not matches:
            return {"ok": False, "error": f"No window matching '{title_substring}'."}
        win = matches[0]
        if win.isMinimized:
            win.restore()
        win.activate()
        return {"ok": True, "title": win.title}

    def gui_click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> dict[str, Any]:
        """Click at screen coordinates (x, y)."""
        if pyautogui is None:
            raise RuntimeError("pyautogui is required for GUI click.")
        pyautogui.click(x=x, y=y, button=button, clicks=clicks)
        return {"ok": True, "x": x, "y": y, "button": button, "clicks": clicks}

    def gui_type(self, text: str, interval: float = 0.01) -> dict[str, Any]:
        """Type text into the focused window."""
        if pyautogui is None:
            raise RuntimeError("pyautogui is required for GUI typing.")
        pyautogui.write(text, interval=interval)
        return {"ok": True, "chars": len(text)}

    def gui_hotkey(self, *keys: str) -> dict[str, Any]:
        """Press a keyboard shortcut combination."""
        if pyautogui is None:
            raise RuntimeError("pyautogui is required for GUI hotkeys.")
        pyautogui.hotkey(*keys)
        return {"ok": True, "keys": list(keys)}
