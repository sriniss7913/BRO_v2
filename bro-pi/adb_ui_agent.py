"""Pi-side ADB + UIAutomator XML (Tier 1) and ADB Screencap + DeepSeek Vision (Tier 3) UI Agent."""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import shlex
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any

from deepseek_client import DeepSeekClient, build_user_multimodal_content

logger = logging.getLogger(__name__)
import os as _os

PHONE_UI_CANCEL_EVENT = threading.Event()


def request_phone_ui_cancel() -> None:
    """Signal active ADB XML/Vision loops to stop before their next tap/swipe."""
    PHONE_UI_CANCEL_EVENT.set()


def clear_phone_ui_cancel() -> None:
    """Clear the phone UI cancel signal before starting a new turn."""
    PHONE_UI_CANCEL_EVENT.clear()

DEFAULT_ADB_TARGET = (_os.getenv("PHONE_ADB_TARGET", "").strip() or "100.78.190.60:34695")


def get_adb_target() -> str:
    """Current phone ADB endpoint: env PHONE_ADB_TARGET (re-read) or module default."""
    return (_os.getenv("PHONE_ADB_TARGET", "").strip() or DEFAULT_ADB_TARGET).strip()


def _auto_discover_target() -> str | None:
    """Scan the phone's Tailscale/LAN IP for the wireless-debugging port and update env."""
    global DEFAULT_ADB_TARGET
    try:
        import phone_adb_discover
        host = get_adb_target().split(":")[0]
        ep = phone_adb_discover.discover(host)
        if ep:
            _os.environ["PHONE_ADB_TARGET"] = ep
            DEFAULT_ADB_TARGET = ep
            logger.warning("[ADB] auto-discovered new target: %s", ep)
            return ep
    except Exception as exc:
        logger.warning("[ADB] auto-discover failed: %s", exc)
    return None


def _is_device_online(target: str, timeout: int = 5) -> bool:
    try:
        proc = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=timeout)
        return any(target in ln and "\tdevice" in ln for ln in (proc.stdout or "").splitlines())
    except Exception:
        return False


def ensure_adb_connected(target: str | None = None, timeout: int = 5) -> tuple[bool, str]:
    """Check `adb devices` and run `adb connect` if missing/offline.
    If the saved port is stale, auto-discover the phone's wireless-debugging port."""
    target = target or get_adb_target()
    try:
        if _is_device_online(target, timeout):
            return True, ""
        cproc = subprocess.run(["adb", "connect", target], capture_output=True, text=True, timeout=timeout)
        cout = ((cproc.stdout or "") + " " + (cproc.stderr or "")).strip()
        if "unauthorized" in cout.lower():
            return False, "ADB_UNAVAILABLE"
        if _is_device_online(target, timeout):
            return True, ""
        # stale port -> auto-discover
        ep = _auto_discover_target()
        if ep and ep != target:
            subprocess.run(["adb", "connect", ep], capture_output=True, text=True, timeout=timeout)
            if _is_device_online(ep, timeout):
                return True, ""
        return False, "ADB_UNAVAILABLE"
    except Exception as exc:
        logger.warning("[ADB] ensure_adb_connected error: %s", exc)
        return False, "ADB_UNAVAILABLE"


def _adb_shell(cmd: str, target: str | None = None, timeout: int = 10) -> tuple[int, str]:
    target = target or get_adb_target()
    proc = subprocess.run(
        ["adb", "-s", target, "shell", cmd],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
    return proc.returncode, out


def adb_launch_app(package_or_name: str, target: str | None = None) -> tuple[bool, str]:
    target = target or get_adb_target()
    q = (package_or_name or "").strip()
    if not q:
        return False, "empty package_or_name"
    pkg = q
    if "." not in q:
        rc, out = _adb_shell(f"pm list packages | grep -i {shlex.quote(q)}", target=target, timeout=8)
        pkgs = [ln.replace("package:", "").strip() for ln in out.splitlines() if ln.startswith("package:")]
        if pkgs:
            # Prefer exact-ish match
            pkgs.sort(key=lambda s: len(s))
            pkg = pkgs[0]
    rc, out = _adb_shell(f"monkey -p {shlex.quote(pkg)} -c android.intent.category.LAUNCHER 1", target=target, timeout=10)
    return rc == 0 and "monkey aborted" not in out.lower(), f"pkg={pkg}: {out[:160]}"


def adb_tap(x: Any, y: Any, target: str | None = None) -> tuple[bool, str]:
    target = target or get_adb_target()
    ix, iy = int(round(float(x))), int(round(float(y)))
    rc, out = _adb_shell(f"input tap {ix} {iy}", target=target, timeout=6)
    return rc == 0, f"tap({ix},{iy}) rc={rc} {out}".strip()


def adb_swipe(x1: Any, y1: Any, x2: Any, y2: Any, ms: Any = 300, target: str | None = None) -> tuple[bool, str]:
    target = target or get_adb_target()
    ix1, iy1 = int(round(float(x1))), int(round(float(y1)))
    ix2, iy2 = int(round(float(x2))), int(round(float(y2)))
    ims = max(50, int(round(float(ms))))
    rc, out = _adb_shell(f"input swipe {ix1} {iy1} {ix2} {iy2} {ims}", target=target, timeout=6)
    return rc == 0, f"swipe({ix1},{iy1}->{ix2},{iy2},{ims}ms) rc={rc}".strip()


def adb_keyevent(code: Any, target: str | None = None) -> tuple[bool, str]:
    target = target or get_adb_target()
    ic = int(round(float(code)))
    rc, out = _adb_shell(f"input keyevent {ic}", target=target, timeout=6)
    return rc == 0, f"keyevent({ic}) rc={rc}".strip()


def adb_type(text: str, target: str | None = None) -> tuple[bool, str]:
    target = target or get_adb_target()
    s = (text or "").strip()
    if not s:
        return False, "empty text"
    # Escape spaces as %s and shell-special chars for `adb shell input text`
    escaped = []
    for ch in s:
        if ch == " ":
            escaped.append("%s")
        elif ch in ('"', "'", "(", ")", "&", ";", "<", ">", "|", "$", "`", "\\", "*", "?"):
            escaped.append("\\" + ch)
        else:
            escaped.append(ch)
    payload = "".join(escaped)
    rc, out = _adb_shell(f"input text {payload}", target=target, timeout=8)
    return rc == 0, f"type('{s[:40]}') rc={rc} {out}".strip()


def adb_dump_xml(target: str | None = None) -> dict[str, Any]:
    """Dump UIAutomator XML to /data/local/tmp/ui_dump.xml and parse compact interactive/text nodes."""
    target = target or get_adb_target()
    rc, dump_out = _adb_shell("uiautomator dump /data/local/tmp/ui_dump.xml", target=target, timeout=12)
    if rc != 0 or "could not get idle state" in dump_out.lower() or "error:" in dump_out.lower():
        return {"ok": False, "error": dump_out[:200] or f"uiautomator rc={rc}", "nodes": [], "count": 0}
    rc2, xml_str = _adb_shell("cat /data/local/tmp/ui_dump.xml", target=target, timeout=10)
    if rc2 != 0 or "<hierarchy" not in xml_str:
        return {"ok": False, "error": "empty_or_invalid_xml", "nodes": [], "count": 0}

    try:
        root = ET.fromstring(xml_str[xml_str.find("<hierarchy"):])
    except Exception as exc:
        return {"ok": False, "error": f"xml_parse_error: {exc}", "nodes": [], "count": 0}

    nodes: list[dict[str, Any]] = []
    pkg_name = ""
    for elem in root.iter("node"):
        if not pkg_name:
            pkg_name = elem.attrib.get("package", "")
        txt = (elem.attrib.get("text") or "").strip()
        desc = (elem.attrib.get("content-desc") or "").strip()
        rid = (elem.attrib.get("resource-id") or "").split("/")[-1]
        cls = (elem.attrib.get("class") or "").split(".")[-1]
        clickable = elem.attrib.get("clickable") == "true"
        editable = elem.attrib.get("editable") == "true" or "EditText" in cls or "AutoComplete" in cls
        bounds = elem.attrib.get("bounds", "")
        if not (txt or desc or clickable or editable):
            continue
        m = re.findall(r"\d+", bounds)
        if len(m) != 4:
            continue
        x1, y1, x2, y2 = map(int, m)
        if x2 <= x1 or y2 <= y1:
            continue
        nodes.append({
            "i": len(nodes),
            "text": txt[:80],
            "desc": desc[:80],
            "id": rid[:40],
            "cls": cls[:30],
            "edit": editable,
            "click": clickable,
            "cx": (x1 + x2) // 2,
            "cy": (y1 + y2) // 2,
        })
        if len(nodes) >= 85:
            break

    return {"ok": True, "package": pkg_name, "nodes": nodes, "count": len(nodes)}


def _parse_json_obj(raw: str) -> dict[str, Any]:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    m = re.search(r"\{[\s\S]*\}", s)
    if m:
        s = m.group(0)
    return json.loads(s)


def run_adb_xml_loop(
    goal: str,
    deepseek: DeepSeekClient,
    *,
    target: str | None = None,
    max_steps: int = 10,
) -> dict[str, Any]:
    """Tier 1: Autonomous Pi-side ADB + UIAutomator XML loop (up to 10 steps)."""
    target = target or get_adb_target()
    ok, err_code = ensure_adb_connected(target=target)
    if not ok:
        return {"ok": False, "completed": False, "tier": "adb_xml", "reason": err_code, "history": []}

    history: list[str] = []
    dump_failures = 0
    last_sig = ""
    no_change_streak = 0

    for step in range(max_steps):
        if PHONE_UI_CANCEL_EVENT.is_set():
            return {"ok": False, "completed": False, "tier": "adb_xml", "reason": "cancelled_by_user", "history": history}
        dump = adb_dump_xml(target=target)
        if not dump.get("ok") or dump.get("count", 0) <= 2:
            dump_failures += 1
            reason = dump.get("error") or f"low_nodes({dump.get('count', 0)})"
            history.append(f"step {step}: dump_issue={reason}")
            if step == 0:
                # Try launching target app if we haven't opened it yet
                pass
            if dump_failures >= 2:
                return {
                    "ok": False,
                    "completed": False,
                    "tier": "adb_xml",
                    "reason": f"xml_blocked:{reason}",
                    "last_package": dump.get("package", ""),
                    "last_node_count": dump.get("count", 0),
                    "history": history,
                }
        else:
            dump_failures = 0

        nodes = dump.get("nodes") or []
        sig = json.dumps([(n.get("text"), n.get("cx"), n.get("cy")) for n in nodes[:25]], ensure_ascii=False)
        if sig and sig == last_sig:
            no_change_streak += 1
        else:
            no_change_streak = 0
        last_sig = sig

        if no_change_streak >= 3:
            return {
                "ok": False,
                "completed": False,
                "tier": "adb_xml",
                "reason": "stuck_no_screen_change_3_steps",
                "last_package": dump.get("package", ""),
                "last_node_count": len(nodes),
                "history": history,
            }

        prompt = f"""You are B.R.O.'s Tier-1 Autonomous Android ADB UI Agent.
Goal: {goal}
Current Package: {dump.get('package', 'unknown')}
Step: {step + 1}/{max_steps}
History: {history[-5:]}

Visible UI Nodes:
{json.dumps(nodes, ensure_ascii=False)}

Rules:
- Execute the entire read-only task autonomously. NEVER stop to ask the user permission to tap, type, or search.
- ONLY return action="need_approval" for irreversible/financial actions (payment, checkout/booking confirmation, deleting data, sending money).
- Output ONLY valid JSON with one action:
  - {{"action": "launch_app", "package": "in.redbus.android"}}
  - {{"action": "tap", "x": 540, "y": 1200}}
  - {{"action": "type", "text": "Electronic City"}}
  - {{"action": "keyevent", "code": 66}}
  - {{"action": "swipe", "x": 540, "y": 1600, "x2": 540, "y2": 600, "ms": 300}}
  - {{"action": "back"}}
  - {{"action": "done", "reply": "<complete extracted answer for the user>"}}
  - {{"action": "need_approval", "reply": "<what irreversible action needs confirmation>"}}"""

        try:
            raw = deepseek.chat_text(
                [{"role": "user", "content": prompt}],
                thinking=False,
                reasoning_effort="low",
                max_tokens=1024,
                temperature=0.1,
                response_format={"type": "json_object"},
            )
            act = _parse_json_obj(raw)
        except Exception as exc:
            history.append(f"step {step}: llm_err={exc}")
            continue

        kind = str(act.get("action") or "").strip().lower()
        if kind == "done":
            return {
                "ok": True,
                "completed": True,
                "tier": "adb_xml",
                "reply": str(act.get("reply") or "Completed.").strip(),
                "last_package": dump.get("package", ""),
                "last_node_count": len(nodes),
                "history": history,
            }
        if kind == "need_approval":
            return {
                "ok": True,
                "completed": True,
                "tier": "adb_xml",
                "reply": str(act.get("reply") or "Confirmation required before proceeding.").strip(),
                "last_package": dump.get("package", ""),
                "last_node_count": len(nodes),
                "history": history,
            }

        if kind == "launch_app":
            ok_a, msg_a = adb_launch_app(str(act.get("package") or ""), target=target)
        elif kind == "tap":
            ok_a, msg_a = adb_tap(act.get("x", 0), act.get("y", 0), target=target)
        elif kind == "type":
            ok_a, msg_a = adb_type(str(act.get("text") or ""), target=target)
        elif kind == "keyevent":
            ok_a, msg_a = adb_keyevent(act.get("code", 66), target=target)
        elif kind == "swipe":
            ok_a, msg_a = adb_swipe(act.get("x", 540), act.get("y", 1600), act.get("x2", 540), act.get("y2", 600), act.get("ms", 300), target=target)
        elif kind == "back":
            ok_a, msg_a = adb_keyevent(4, target=target)
        else:
            ok_a, msg_a = False, f"unknown_action={kind}"

        history.append(f"step {step}: {msg_a} (ok={ok_a})")
        time.sleep(0.8)

    return {
        "ok": False,
        "completed": False,
        "tier": "adb_xml",
        "reason": "max_steps_exhausted",
        "history": history,
    }


def adb_screencap_jpeg_b64(target: str | None = None, max_dim: int = 1280) -> dict[str, Any]:
    """Capture phone screen via `adb exec-out screencap -p` and resize via Pillow, preserving scale ratio."""
    target = target or get_adb_target()
    from PIL import Image

    try:
        proc = subprocess.run(["adb", "-s", target, "exec-out", "screencap", "-p"], capture_output=True, timeout=25)
    except Exception as exc:
        return {"ok": False, "error": f"screencap_error: {exc}"}
    if proc.returncode != 0 or not proc.stdout:
        return {"ok": False, "error": (proc.stderr or b"").decode("utf-8", errors="replace")[:200] or "screencap failed"}
    im = Image.open(io.BytesIO(proc.stdout))
    if im.mode != "RGB":
        im = im.convert("RGB")
    orig_w, orig_h = im.size
    longest = max(orig_w, orig_h)
    if longest > max_dim:
        scale = max_dim / float(longest)
        scaled_w, scaled_h = max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))
        im = im.resize((scaled_w, scaled_h), Image.Resampling.LANCZOS)
    else:
        scaled_w, scaled_h = orig_w, orig_h
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=82, optimize=True)
    return {
        "ok": True,
        "b64": base64.b64encode(buf.getvalue()).decode("ascii"),
        "orig_w": orig_w,
        "orig_h": orig_h,
        "scaled_w": scaled_w,
        "scaled_h": scaled_h,
    }


def run_adb_vision_loop(
    goal: str,
    deepseek: DeepSeekClient,
    prior_context: str = "",
    *,
    target: str | None = None,
    max_steps: int = 8,
) -> dict[str, Any]:
    """Tier 3: Pi-side ADB Screencap + DeepSeek V4.1 Flash Vision loop (up to 8 steps)."""
    target = target or get_adb_target()
    ok, err_code = ensure_adb_connected(target=target)
    if not ok:
        return {"ok": False, "completed": False, "tier": "adb_vision", "reason": err_code, "history": []}

    history: list[str] = []
    for step in range(max_steps):
        if PHONE_UI_CANCEL_EVENT.is_set():
            return {"ok": False, "completed": False, "tier": "adb_vision", "reason": "cancelled_by_user", "history": history}
        cap = adb_screencap_jpeg_b64(target=target)
        if not cap.get("ok"):
            return {"ok": False, "completed": False, "tier": "adb_vision", "reason": cap.get("error", "screencap_failed"), "history": history}

        sw, sh = cap["scaled_w"], cap["scaled_h"]
        ow, oh = cap["orig_w"], cap["orig_h"]
        prompt_txt = f"""You are B.R.O.'s Tier-3 Autonomous Vision Phone Agent.
Goal: {goal}
Prior Context: {prior_context[:800]}
Step: {step + 1}/{max_steps}
Image dimensions: {sw}x{sh} (give coordinates in this {sw}x{sh} image space).
History: {history[-5:]}

Rules:
- Execute the entire read-only task autonomously. NEVER stop to ask permission between taps, typing, or scrolling.
- ONLY return action="need_approval" before payment, checkout/booking confirmation, deleting data, or sending money.
- Output ONLY valid JSON:
  - {{"action": "tap", "x": 300, "y": 400}}
  - {{"action": "type", "text": "Electronic City"}}
  - {{"action": "swipe", "x": 300, "y": 900, "x2": 300, "y2": 300, "ms": 300}}
  - {{"action": "keyevent", "code": 66}}
  - {{"action": "back"}}
  - {{"action": "done", "reply": "<complete extracted answer from the screen>"}}
  - {{"action": "need_approval", "reply": "<irreversible action awaiting user approval>"}}"""

        user_content = build_user_multimodal_content(prompt_txt, [{"mime": "image/jpeg", "b64": cap["b64"]}])
        try:
            raw = deepseek.chat_text(
                [{"role": "user", "content": user_content}],
                thinking=False,
                reasoning_effort="low",
                max_tokens=1024,
                temperature=0.1,
                response_format={"type": "json_object"},
                stream=True,
            )
            act = _parse_json_obj(raw)
        except Exception as exc:
            history.append(f"step {step}: vision_llm_err={exc}")
            continue

        kind = str(act.get("action") or "").strip().lower()
        if kind in ("done", "need_approval"):
            return {
                "ok": True,
                "completed": True,
                "tier": "adb_vision",
                "reply": str(act.get("reply") or "Completed.").strip(),
                "history": history,
            }

        if kind == "tap":
            nx = int(round(float(act.get("x", 0)) * ow / float(sw)))
            ny = int(round(float(act.get("y", 0)) * oh / float(sh)))
            ok_a, msg_a = adb_tap(nx, ny, target=target)
        elif kind == "type":
            ok_a, msg_a = adb_type(str(act.get("text") or ""), target=target)
        elif kind == "swipe":
            nx1 = int(round(float(act.get("x", sw // 2)) * ow / float(sw)))
            ny1 = int(round(float(act.get("y", int(sh * 0.75))) * oh / float(sh)))
            nx2 = int(round(float(act.get("x2", sw // 2)) * ow / float(sw)))
            ny2 = int(round(float(act.get("y2", int(sh * 0.25))) * oh / float(sh)))
            ok_a, msg_a = adb_swipe(nx1, ny1, nx2, ny2, act.get("ms", 300), target=target)
        elif kind == "keyevent":
            ok_a, msg_a = adb_keyevent(act.get("code", 66), target=target)
        elif kind == "back":
            ok_a, msg_a = adb_keyevent(4, target=target)
        else:
            ok_a, msg_a = False, f"unknown_action={kind}"

        history.append(f"step {step}: {msg_a} (ok={ok_a})")
        time.sleep(1.2)

    return {
        "ok": False,
        "completed": False,
        "tier": "adb_vision",
        "reason": "vision_max_steps_exhausted",
        "history": history,
    }
