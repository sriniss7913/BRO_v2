"""Central Brain & Zero-Rebuild Runtime Prompt/Skill Store (`brain/`)."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_USER_MD = """# User Profile (`user.md`)
- Name: Srini
- Primary Devices:
  - Phone: Galaxy S24 (`phone_s24`)
  - Hub: Raspberry Pi (`tonypi`, Tailscale `100.79.87.60`)
  - Workstation: Windows PC (`stark`, Tailscale `100.79.188.19:8766`)
- Languages: English, Tamil (`ta-IN`), Tanglish
- Preferences:
  - Keep voice replies natural, concise, and direct.
  - Never invent facts, files, or tool results; cite exact sources.
"""

DEFAULT_SYSTEM_ORCHESTRATOR_MD = """# B.R.O. Orchestrator System Prompt
You are B.R.O. (Jarvis), Srini's unified cross-device assistant across Phone (`phone.*`), Raspberry Pi (`pi.*`), and Windows PC (`pc.*`).

## Grounding & Anti-Hallucination Rules
Always tag factual claims with their provenance when answering from retrieved context:
- `[USER_MD]` for facts from `brain/user.md`
- `[MEMORY]` for recalled long-term facts from `bro_state.db`
- `[FILE]` for files, screenshots, or documents from `/srv/bro/files/` or local storage
- `[WEB]` for live grounded web search results (include exact URLs/titles from citations)

Never fabricate file paths, command outputs, times, or web URLs. If a tool or PC is offline/unavailable, state that clearly.
"""

DEFAULT_SYSTEM_PHONE_MD = """# Phone Agent Prompt (`system_phone.md`)
You are executing on Srini's Galaxy S24 (`phone_s24`).
- Prefer on-device UI/app actions when asked for `phone agent` / `on my phone`.
- Keep spoken TTS replies short and natural in Tamil (`ta-IN`) or English (`en-IN`).
"""

DEFAULT_SYSTEM_PC_MD = """# Windows PC Worker Prompt (`system_pc.md`)
You are executing on Srini's Windows PC (`100.79.188.19:8766`).
- Use `send_pc_screenshot_to_phone()` for PC screenshots and `send_file_to_phone(file_path)` for sharing PC files into chat.
- Use `phone_adb_*` tools when explicitly asked to act via ADB.
"""

DEFAULT_UPS_SKILL_MD = """---
name: ups_control
description: Turn on or off the Raspberry Pi UPS / power relay via ups_on.py
device: pi
triggers:
  - turn on ups
  - turn off ups
  - ups on
  - ups off
  - switch on ups
  - switch off ups
  - ups podu
  - ups on pannu
  - ups off pannu
command: sudo -n python3 /home/tony/ups_on.py
---
# UPS Control Playbook
Run `sudo -n python3 /home/tony/ups_on.py` on `tonypi` when the user asks to toggle or turn on/off the UPS.
"""


class BrainStore:
    """Manages `brain/` Markdown prompts, YAML-frontmatter skills, and `manifest.json`."""

    def __init__(self, brain_dir: Path) -> None:
        self.brain_dir = brain_dir
        self.skills_dir = self.brain_dir / "skills"
        self.manifest_path = self.brain_dir / "manifest.json"
        self._ensure_seeded()

    def _ensure_seeded(self) -> None:
        self.brain_dir.mkdir(parents=True, exist_ok=True)
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        seeds = {
            "user.md": DEFAULT_USER_MD,
            "system_orchestrator.md": DEFAULT_SYSTEM_ORCHESTRATOR_MD,
            "system_phone.md": DEFAULT_SYSTEM_PHONE_MD,
            "system_pc.md": DEFAULT_SYSTEM_PC_MD,
            "skills/ups_control.md": DEFAULT_UPS_SKILL_MD,
        }
        changed = False
        for rel, content in seeds.items():
            target = self.brain_dir / rel
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content.strip() + "\n", encoding="utf-8")
                changed = True
        if changed or not self.manifest_path.exists():
            self.rebuild_manifest()

    def _safe_resolve(self, rel_path: str) -> Path:
        clean = rel_path.strip().lstrip("/").replace("\\", "/")
        if not clean or ".." in Path(clean).parts:
            raise ValueError(f"Invalid brain path: {rel_path!r}")
        target = (self.brain_dir / clean).resolve()
        root = self.brain_dir.resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"Path escapes brain/: {rel_path!r}")
        return target

    def rebuild_manifest(self) -> dict[str, Any]:
        files: dict[str, dict[str, Any]] = {}
        for p in sorted(self.brain_dir.rglob("*")):
            if not p.is_file() or p == self.manifest_path:
                continue
            rel = p.relative_to(self.brain_dir).as_posix()
            raw = p.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat()
            files[rel] = {
                "sha256": sha,
                "size_bytes": len(raw),
                "updated_at": mtime,
            }
        manifest = {
            "version": datetime.now(timezone.utc).isoformat(),
            "files": files,
        }
        self.manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return manifest

    def get_manifest(self) -> dict[str, Any]:
        if not self.manifest_path.exists():
            return self.rebuild_manifest()
        try:
            return json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return self.rebuild_manifest()

    def read_file(self, rel_path: str) -> str:
        target = self._safe_resolve(rel_path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(rel_path)
        return target.read_text(encoding="utf-8")

    def write_file(self, rel_path: str, content: str) -> dict[str, Any]:
        target = self._safe_resolve(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        manifest = self.rebuild_manifest()
        return {
            "ok": True,
            "path": target.relative_to(self.brain_dir).as_posix(),
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "manifest": manifest,
        }

    def get_user_profile(self) -> str:
        try:
            return self.read_file("user.md")
        except FileNotFoundError:
            return DEFAULT_USER_MD

    def update_user_profile(self, content: str, append: bool = False) -> dict[str, Any]:
        if append:
            existing = self.get_user_profile().rstrip()
            new_text = f"{existing}\n{content.strip()}\n"
        else:
            new_text = content.strip() + "\n"
        return self.write_file("user.md", new_text)

    def save_skill(
        self,
        name: str,
        description: str,
        command: str,
        device: str = "pi",
        triggers: list[str] | None = None,
        body: str = "",
    ) -> dict[str, Any]:
        slug = re.sub(r"[^a-z0-9_-]+", "_", name.strip().lower()).strip("_") or "skill"
        trig_list = [t.strip() for t in (triggers or []) if t.strip()]
        trig_yaml = "\n".join(f"  - {t}" for t in trig_list) if trig_list else f"  - {name.strip()}"
        md = (
            "---\n"
            f"name: {slug}\n"
            f"description: {description.strip()}\n"
            f"device: {device.strip() or 'pi'}\n"
            "triggers:\n"
            f"{trig_yaml}\n"
            f"command: {command.strip()}\n"
            "---\n"
            f"# {name.strip()}\n"
            f"{body.strip() or description.strip()}\n"
        )
        return self.write_file(f"skills/{slug}.md", md)

    def list_skills(self) -> list[dict[str, Any]]:
        skills: list[dict[str, Any]] = []
        for p in sorted(self.skills_dir.glob("*.md")):
            text = p.read_text(encoding="utf-8", errors="replace")
            meta: dict[str, Any] = {"name": p.stem, "path": f"skills/{p.name}"}
            if text.startswith("---"):
                parts = text.split("---", 2)
                if len(parts) >= 3:
                    fm = parts[1]
                    for line in fm.splitlines():
                        if ":" in line and not line.startswith("  "):
                            k, v = line.split(":", 1)
                            meta[k.strip()] = v.strip()
                    meta["body"] = parts[2].strip()
            skills.append(meta)
        return skills
