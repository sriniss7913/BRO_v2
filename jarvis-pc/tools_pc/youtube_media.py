"""YouTube lookup/playback and Windows OS media & volume controls."""

from __future__ import annotations

import webbrowser
from typing import Any

try:
    import yt_dlp
except ImportError:  # pragma: no cover
    yt_dlp = None  # type: ignore[assignment]

try:
    import pyautogui
except ImportError:  # pragma: no cover
    pyautogui = None  # type: ignore[assignment]


class YouTubeMediaTools:
    """Handles YouTube search/launch and OS-level media/volume controls."""

    def play_youtube(self, query: str) -> dict[str, Any]:
        """Search YouTube via yt-dlp for the top result and open it in the default browser."""
        if yt_dlp is None:
            raise RuntimeError("yt-dlp is required to search YouTube.")

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"ytsearch1:{query}", download=False)

        entries = info.get("entries") if isinstance(info, dict) else None
        if not entries:
            return {"ok": False, "error": f"No YouTube results found for '{query}'."}

        top = entries[0]
        video_id = top.get("id")
        url = top.get("url") or (f"https://www.youtube.com/watch?v={video_id}" if video_id else "")
        if url and not url.startswith("http"):
            url = f"https://www.youtube.com/watch?v={url}"

        title = top.get("title", query)
        if url:
            webbrowser.open(url)
        return {"ok": True, "title": title, "url": url}

    def media_control(self, action: str) -> dict[str, Any]:
        """Trigger OS media keys: play_pause, next, prev, stop, volume_up, volume_down, mute."""
        if pyautogui is None:
            raise RuntimeError("pyautogui is required for media key controls.")

        key_map = {
            "play_pause": "playpause",
            "pause": "playpause",
            "play": "playpause",
            "next": "nexttrack",
            "prev": "prevtrack",
            "previous": "prevtrack",
            "stop": "stop",
            "volume_up": "volumeup",
            "volume_down": "volumedown",
            "mute": "volumemute",
        }
        key = key_map.get(action.strip().lower())
        if not key:
            return {"ok": False, "error": f"Unsupported media action: {action}"}

        pyautogui.press(key)
        return {"ok": True, "action": action, "key": key}

    def set_volume(self, level_percent: int) -> dict[str, Any]:
        """Set Windows master volume (0-100) using pycaw."""
        clamped = max(0, min(100, int(level_percent)))
        try:
            from ctypes import POINTER, cast
            from comtypes import CLSCTX_ALL  # type: ignore[import-not-found]
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume  # type: ignore[import-not-found]

            devices = AudioUtilities.GetSpeakers()
            interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            volume = cast(interface, POINTER(IAudioEndpointVolume))
            volume.SetMasterVolumeLevelScalar(clamped / 100.0, None)
            return {"ok": True, "volume_percent": clamped}
        except Exception as exc:
            return {"ok": False, "error": f"Failed to set volume via pycaw: {exc}"}
