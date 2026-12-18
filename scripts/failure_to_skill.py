"""Failure-to-skill loop.

Records tool failures (tool + error_code + normalized message) into a small JSON
ledger, captures the successful retry as the "fix", and exposes:
  - record_failure(...) / record_fix(...)
  - build_playbook_block(limit=8)  -> compact block injected into the system prompt
  - render_skill_md(entry)         -> brain/skills/auto_failure_<tool>.md content
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))
BASE = Path("/home/tony/bro-pi")
LEDGER = BASE / "data" / "failure_skills.json"
_LOCK = threading.Lock()
MAX_ENTRIES = 120


def _now() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def _norm_msg(data: Any) -> str:
    s = str(data or "").strip()
    s = re.sub(r"0x[0-9a-fA-F]+", "0xX", s)
    s = re.sub(r"\d+", "N", s)
    s = re.sub(r"\s+", " ", s)
    return s[:140]


def _sig(tool: str, error_code: str, data: Any) -> str:
    return f"{tool}|{error_code or 'error'}|{_norm_msg(data)[:70]}"


def _load() -> dict[str, Any]:
    try:
        return json.loads(LEDGER.read_text(encoding="utf-8"))
    except Exception:
        return {"entries": {}}


def _save(db: dict[str, Any]) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    entries = db.get("entries", {})
    if len(entries) > MAX_ENTRIES:
        keep = sorted(entries.items(), key=lambda kv: (kv[1].get("count", 0), kv[1].get("last_seen", "")), reverse=True)[:MAX_ENTRIES]
        db["entries"] = dict(keep)
    tmp = LEDGER.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(db, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(LEDGER)


def _short_args(args: Any) -> str:
    try:
        s = json.dumps(args, ensure_ascii=False, default=str)
    except Exception:
        s = str(args)
    return s[:220]


def record_failure(tool: str, error_code: str | None, data: Any, args: Any = None, hint: str | None = None) -> dict[str, Any]:
    """Record a tool failure. Returns the ledger entry."""
    tool = str(tool or "unknown")
    error_code = str(error_code or "error")
    sig = _sig(tool, error_code, data)
    with _LOCK:
        db = _load()
        entries = db.setdefault("entries", {})
        e = entries.get(sig)
        if not e:
            e = {
                "tool": tool,
                "error_code": error_code,
                "error": _norm_msg(data),
                "hint": (str(hint).strip()[:200] if hint else ""),
                "sample_args": _short_args(args),
                "count": 0,
                "resolved": False,
                "fix": "",
                "first_seen": _now(),
                "last_seen": _now(),
            }
            entries[sig] = e
        e["count"] = int(e.get("count", 0)) + 1
        e["last_seen"] = _now()
        if hint and not e.get("hint"):
            e["hint"] = str(hint).strip()[:200]
        if args and not e.get("sample_args"):
            e["sample_args"] = _short_args(args)
        _save(db)
        return dict(e)


def record_fix(tool: str, args: Any = None) -> dict[str, Any] | None:
    """Mark the most recent unresolved failure for `tool` as resolved with this successful call as the fix."""
    tool = str(tool or "unknown")
    with _LOCK:
        db = _load()
        entries = db.get("entries", {})
        cands = [e for e in entries.values() if e.get("tool") == tool and not e.get("resolved")]
        if not cands:
            return None
        e = max(cands, key=lambda x: x.get("last_seen", ""))
        e["resolved"] = True
        e["fix"] = _short_args(args)
        e["fixed_at"] = _now()
        _save(db)
        return dict(e)


def build_playbook_block(limit: int = 8) -> str:
    """Compact 'known tool failures + fixes' block for the system prompt."""
    try:
        db = _load()
    except Exception:
        return ""
    entries = list(db.get("entries", {}).values())
    useful = [e for e in entries if e.get("resolved") or int(e.get("count", 0)) >= 2]
    if not useful:
        return ""
    useful.sort(key=lambda e: (1 if e.get("resolved") else 0, int(e.get("count", 0)), e.get("last_seen", "")), reverse=True)
    lines = []
    for e in useful[:limit]:
        fix = e.get("fix") or e.get("hint") or "try a different approach"
        lines.append(
            f"- `{e.get('tool')}` [{e.get('error_code')}] x{e.get('count')}: {e.get('error')} -> FIX: {fix}"
        )
    return "Known Tool Failure Playbook (auto-learned from past errors — avoid repeating these):\n" + "\n".join(lines)


def render_skill_md(e: dict[str, Any]) -> tuple[str, str]:
    """Return (slug, markdown) for brain/skills/auto_failure_<tool>.md."""
    tool = re.sub(r"[^a-z0-9_]+", "_", str(e.get("tool", "tool")).lower()).strip("_") or "tool"
    slug = f"auto_failure_{tool}"
    fix = e.get("fix") or e.get("hint") or "Use a different approach / inspect schema first."
    md = (
        "---\n"
        f"name: {slug}\n"
        f"description: Auto-learned failure playbook for tool `{e.get('tool')}` ({e.get('error_code')})\n"
        "device: pi\n"
        "triggers:\n"
        f"  - {e.get('tool')}\n"
        f"  - {e.get('error_code')}\n"
        "---\n"
        f"# Auto Failure Playbook: {e.get('tool')}\n"
        f"- Error code: `{e.get('error_code')}` (seen {e.get('count')}x, last {e.get('last_seen')})\n"
        f"- Error: {e.get('error')}\n"
        f"- Failing args sample: `{e.get('sample_args')}`\n"
        f"- Hint: {e.get('hint') or 'n/a'}\n"
        f"- Working fix: `{fix}`\n"
    )
    return slug, md


if __name__ == "__main__":
    print(build_playbook_block() or "(no failure playbook entries yet)")
