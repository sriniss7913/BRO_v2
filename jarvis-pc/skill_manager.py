"""Progressive YAML-frontmatter SKILL.md loader and skill persistence."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

from config import JarvisConfig


@dataclass
class SkillMeta:
    """Lightweight skill metadata for progressive prompt injection."""

    name: str
    description: str
    path: Path
    tags: list[str] = field(default_factory=list)


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """Split YAML frontmatter from Markdown body."""
    if not raw.startswith("---"):
        return {}, raw

    parts = raw.split("---", 2)
    if len(parts) < 3:
        return {}, raw

    fm_text = parts[1].strip()
    body = parts[2].lstrip("\r\n")

    if yaml is not None:
        parsed = yaml.safe_load(fm_text) or {}
        if isinstance(parsed, dict):
            return parsed, body
        return {}, body

    # Simple fallback parser if PyYAML is unavailable
    meta: dict[str, Any] = {}
    for line in fm_text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip('"').strip("'")
    return meta, body


class SkillManager:
    """Discovers, loads, and saves progressive SKILL.md modules."""

    def __init__(self, config: JarvisConfig) -> None:
        self.skills_dir = config.skills_dir
        self.skills_dir.mkdir(parents=True, exist_ok=True)

    def _iter_skill_files(self) -> list[Path]:
        files: list[Path] = []
        for entry in sorted(self.skills_dir.iterdir()):
            if entry.is_dir():
                skill_md = entry / "SKILL.md"
                if skill_md.is_file():
                    files.append(skill_md)
            elif entry.is_file() and entry.suffix.lower() == ".md":
                files.append(entry)
        return files

    def list_skills(self) -> list[SkillMeta]:
        """Return lightweight metadata for all installed skills."""
        skills: list[SkillMeta] = []
        for path in self._iter_skill_files():
            raw = path.read_text(encoding="utf-8")
            meta, _ = _parse_frontmatter(raw)
            name = str(meta.get("name") or path.parent.name)
            description = str(meta.get("description") or "No description provided.")
            tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
            skills.append(
                SkillMeta(
                    name=name,
                    description=description,
                    path=path,
                    tags=[str(t) for t in tags],
                )
            )
        return skills

    def get_skill_index_prompt(self) -> str:
        """Format a compact skill index for the system prompt."""
        skills = self.list_skills()
        if not skills:
            return "No custom skills saved yet."
        lines = ["Available skills (call `load_skill` to read full instructions):"]
        for s in skills:
            lines.append(f"- `{s.name}`: {s.description}")
        return "\n".join(lines)

    def load_skill(self, name: str) -> str:
        """Load the full SKILL.md content for a given skill name."""
        target = name.strip().lower()
        for skill in self.list_skills():
            if skill.name.lower() == target or skill.path.parent.name.lower() == target:
                return skill.path.read_text(encoding="utf-8")
        raise FileNotFoundError(f"Skill '{name}' not found in {self.skills_dir}")

    @staticmethod
    def _slugify(name: str) -> str:
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower()).strip("-")
        return slug or "custom-skill"

    def save_skill(
        self,
        name: str,
        description: str,
        instructions: str,
        tags: list[str] | None = None,
    ) -> Path:
        """Persist a new or updated SKILL.md with YAML frontmatter."""
        slug = self._slugify(name)
        skill_dir = self.skills_dir / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_path = skill_dir / "SKILL.md"

        tag_line = f"tags: [{', '.join(tags)}]\n" if tags else ""
        content = (
            "---\n"
            f"name: {slug}\n"
            f"description: {description.strip()}\n"
            f"{tag_line}"
            "---\n\n"
            f"{instructions.strip()}\n"
        )
        skill_path.write_text(content, encoding="utf-8")
        return skill_path
