"""Transparent, click-through Siri/Gemini-style animated orb overlay for Jarvis on Windows."""

from __future__ import annotations

import ctypes
import math
import queue
import threading
from typing import Literal

from safety import ApprovalRequest, SafetyTier

HudStatus = Literal["Idle", "Listening", "Thinking", "Executing"]

_TRANSPARENT_BG = "#010101"

_PHASE_PALETTES: dict[str, tuple[str, str, str, str]] = {
    "Idle": ("#2b2d31", "#3b3f47", "#585b70", "Idle"),
    "Listening": ("#00E5FF", "#2979FF", "#00FFA3", "Listening..."),
    "Thinking": ("#7C4DFF", "#00E5FF", "#FF4081", "Thinking..."),
    "Executing": ("#FFB300", "#FF5252", "#00E5FF", "Executing..."),
}


class JarvisHUD:
    """Floating always-on-top, click-through animated orb that never steals window focus."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.status: HudStatus = "Idle"
        self.camera_live: bool = False
        self._cmd_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._tk_available = False

    def start(self) -> None:
        """Start the Tkinter orb HUD on a dedicated daemon thread."""
        if not self.enabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run_tk, daemon=True, name="jarvis-hud")
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        """Close the HUD window."""
        if self._tk_available:
            self._cmd_queue.put(("quit", None))

    def set_status(self, status: HudStatus) -> None:
        """Update the orb status (Idle, Listening, Thinking, Executing)."""
        self.status = status
        if self._tk_available:
            self._cmd_queue.put(("status", status))

    def set_camera_live(self, active: bool) -> None:
        """Show or hide the prominent red 'CAMERA LIVE' badge."""
        self.camera_live = active
        if self._tk_available:
            self._cmd_queue.put(("camera", active))

    def request_approval(self, req: ApprovalRequest) -> bool:
        """Show a blocking UI confirmation dialog (e.g. 'Approve Camera' button)."""
        if not self._tk_available:
            return False

        result_holder: list[bool] = [False]
        done_event = threading.Event()
        self._cmd_queue.put(("approve", (req, result_holder, done_event)))
        done_event.wait()
        return result_holder[0]

    @staticmethod
    def _apply_no_activate_windows(hwnd: int) -> None:
        """Apply WS_EX_NOACTIVATE + WS_EX_TRANSPARENT on Windows so the orb never steals focus or clicks."""
        try:
            GWL_EXSTYLE = -20
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_LAYERED = 0x00080000
            WS_EX_NOACTIVATE = 0x08000000
            LWA_COLORKEY = 0x00000001
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            GA_ROOT = 2
            top_hwnd = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
            style = user32.GetWindowLongW(top_hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(
                top_hwnd,
                GWL_EXSTYLE,
                style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT | WS_EX_LAYERED,
            )
            # Explicitly apply colorkey for #010101 (COLORREF = 0x00010101)
            user32.SetLayeredWindowAttributes(top_hwnd, 0x00010101, 255, LWA_COLORKEY)
        except Exception:
            pass

    def _run_tk(self) -> None:
        try:
            import tkinter as tk
        except Exception:
            self._ready.set()
            return

        try:
            root = tk.Tk()
        except Exception:
            self._ready.set()
            return

        self._tk_available = True
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg=_TRANSPARENT_BG)
        try:
            root.attributes("-transparentcolor", _TRANSPARENT_BG)
        except Exception:
            root.attributes("-alpha", 0.90)

        w, h = 160, 160
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        pos_x = max(20, (screen_w - w) // 2)
        pos_y = max(20, screen_h - h - 56)
        root.geometry(f"{w}x{h}+{pos_x}+{pos_y}")

        canvas = tk.Canvas(
            root,
            width=w,
            height=h,
            bg=_TRANSPARENT_BG,
            highlightthickness=0,
            bd=0,
        )
        canvas.pack()

        root.update_idletasks()
        self._apply_no_activate_windows(root.winfo_id())
        root.withdraw()
        self._ready.set()

        state = {"status": "Idle", "camera": False, "phase": 0.0, "visible": False}

        def _show_approval_dialog(
            req: ApprovalRequest,
            result_holder: list[bool],
            done_event: threading.Event,
        ) -> None:
            dialog = tk.Toplevel(root)
            dialog.title("Jarvis Safety Gate")
            dialog.attributes("-topmost", True)
            dialog.configure(bg="#1e1e2e", padx=16, pady=12)

            tier_color = "#d20f39" if req.tier == SafetyTier.TIER_3_CRITICAL else "#df8e1d"
            tk.Label(
                dialog,
                text=f"TIER {int(req.tier)} APPROVAL REQUIRED",
                fg=tier_color,
                bg="#1e1e2e",
                font=("Segoe UI", 11, "bold"),
            ).pack(anchor="w")

            tk.Label(
                dialog,
                text=f"Action: {req.action}\nReason: {req.reason}",
                fg="#cdd6f4",
                bg="#1e1e2e",
                justify="left",
                font=("Segoe UI", 10),
                pady=8,
            ).pack(anchor="w")

            btn_frame = tk.Frame(dialog, bg="#1e1e2e")
            btn_frame.pack(fill="x", pady=(8, 0))

            approve_text = "Approve Camera" if req.action == "camera_access" else "Approve"

            def _accept() -> None:
                result_holder[0] = True
                dialog.destroy()
                done_event.set()

            def _deny() -> None:
                result_holder[0] = False
                dialog.destroy()
                done_event.set()

            tk.Button(
                btn_frame,
                text=approve_text,
                command=_accept,
                bg="#40a02b",
                fg="#ffffff",
                font=("Segoe UI", 10, "bold"),
                padx=12,
                pady=4,
            ).pack(side=tk.LEFT, padx=(0, 8))

            tk.Button(
                btn_frame,
                text="Deny",
                command=_deny,
                bg="#585b70",
                fg="#ffffff",
                font=("Segoe UI", 10),
                padx=12,
                pady=4,
            ).pack(side=tk.LEFT)

            dialog.protocol("WM_DELETE_WINDOW", _deny)

        def _render_orb() -> None:
            canvas.delete("all")
            st = state["status"]
            cam = state["camera"]
            should_show = (st != "Idle") or bool(cam)

            if not should_show:
                if state["visible"]:
                    root.withdraw()
                    state["visible"] = False
                return

            if not state["visible"]:
                root.deiconify()
                self._apply_no_activate_windows(root.winfo_id())
                state["visible"] = True

            c1, c2, c3, label = _PHASE_PALETTES.get(str(st), _PHASE_PALETTES["Thinking"])
            t = state["phase"]
            cx, cy = w / 2, h / 2 - 12
            pulse = 1.0 + 0.14 * math.sin(t * 2.6)

            # Outer glowing aura rings
            for mult, col, wid in ((52, c2, 2), (45, c1, 2)):
                hr = mult * pulse
                canvas.create_oval(
                    cx - hr, cy - hr, cx + hr, cy + hr,
                    outline=col, width=wid
                )

            # Rotating Siri/Gemini energy arcs
            deg1 = (t * 160) % 360
            deg2 = (-t * 120) % 360
            deg3 = (t * 85 + 90) % 360
            for rad, deg, ext, col, wid in (
                (40, deg1, 210, c1, 5),
                (33, deg2, 185, c3, 4),
                (26, deg3, 160, c2, 3),
            ):
                canvas.create_arc(
                    cx - rad, cy - rad, cx + rad, cy + rad,
                    start=deg, extent=ext, style=tk.ARC, outline=col, width=wid
                )

            # Glowing core sphere + specular highlight
            core_r = 21 * pulse
            canvas.create_oval(
                cx - core_r, cy - core_r, cx + core_r, cy + core_r,
                fill=c2, outline=c1, width=2
            )
            inner_r = 13 * pulse
            canvas.create_oval(
                cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r,
                fill=c1, outline=""
            )
            spec_r = 6 * pulse
            canvas.create_oval(
                cx - spec_r - 3, cy - spec_r - 3, cx + spec_r - 3, cy + spec_r - 3,
                fill="#ffffff", outline=""
            )

            # Status pill text
            pill_text = "CAMERA LIVE" if cam else label
            pill_bg = "#d20f39" if cam else "#0d1526"
            canvas.create_rectangle(
                cx - 54, h - 30, cx + 54, h - 8,
                fill=pill_bg, outline=c1, width=2
            )
            canvas.create_text(
                cx, h - 19,
                text=pill_text,
                fill="#ffffff",
                font=("Segoe UI", 9, "bold")
            )

        def _tick() -> None:
            try:
                while True:
                    cmd, payload = self._cmd_queue.get_nowait()
                    if cmd == "quit":
                        root.destroy()
                        return
                    if cmd == "status":
                        state["status"] = str(payload)
                    elif cmd == "camera":
                        state["camera"] = bool(payload)
                    elif cmd == "approve":
                        req, holder, ev = payload  # type: ignore[misc]
                        _show_approval_dialog(req, holder, ev)
            except queue.Empty:
                pass

            state["phase"] += 0.08
            _render_orb()
            root.after(33, _tick)

        root.after(33, _tick)
        root.mainloop()
