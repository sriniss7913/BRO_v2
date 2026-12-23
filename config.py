"""Configuration for Bro Pi Voice-First Primary Agent."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*_args: object, **_kwargs: object) -> bool:
        return False

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _detect_allowed_roots() -> list[Path]:
    """Detect ~/shared plus any mounted drives under /mnt or /media."""
    env_roots = os.getenv("PI_ALLOWED_ROOTS", "").strip()
    if env_roots:
        return [Path(p.strip()).expanduser().resolve() for p in env_roots.split(",") if p.strip()]

    shared = (Path.home() / "shared").resolve()
    shared.mkdir(parents=True, exist_ok=True)
    roots: list[Path] = [shared]

    for mount_parent in (Path("/mnt"), Path("/media")):
        if mount_parent.is_dir():
            for child in sorted(mount_parent.iterdir()):
                if child.is_dir():
                    roots.append(child.resolve())
    return roots


def _detect_allowed_read_roots() -> list[Path]:
    """Default to full Raspberry Pi filesystem ('/') for read/list/search inspection."""
    env_roots = os.getenv("PI_ALLOWED_READ_ROOTS", "").strip()
    if env_roots:
        return [Path(p.strip()).expanduser().resolve() for p in env_roots.split(",") if p.strip()]
    return [Path("/").resolve()]


@dataclass
class PiConfig:
    base_dir: Path = BASE_DIR
    db_path: Path = field(default_factory=lambda: BASE_DIR / "pi_state.db")
    bro_state_db_path: Path = field(default_factory=lambda: BASE_DIR / "bro_state.db")
    brain_dir: Path = field(default_factory=lambda: BASE_DIR / "brain")
    files_dir: Path = field(
        default_factory=lambda: Path(os.getenv("BRO_FILES_DIR", "/srv/bro/files"))
    )
    ssd_memory_dir: Path = field(
        default_factory=lambda: Path(os.getenv("PI_SSD_MEMORY_DIR", "/mnt/ssd/bro-memory"))
    )
    soul_path: Path = field(default_factory=lambda: BASE_DIR / "SOUL.md")

    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    gemini_live_model: str = field(default_factory=lambda: os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live"))
    live_voice_name: str = field(default_factory=lambda: os.getenv("GEMINI_LIVE_VOICE", "Charon"))
    gemini_reasoning_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_REASONING_MODEL", "gemini-3.8-flash")
    )
    gemini_fast_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite")
    )
    # Keep alias for backward compatibility
    gemini_model: str = field(default_factory=lambda: os.getenv("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite"))
    daily_budget_inr: float = field(default_factory=lambda: float(os.getenv("DAILY_BUDGET_INR", "30.0")))

    # Bluetooth Audio (OnePlus Nord Buds 4 Pro)
    bt_mac: str = field(default_factory=lambda: os.getenv("BT_MAC", "F8:BA:98:1C:5D:F0"))
    live_idle_timeout_sec: int = field(default_factory=lambda: int(os.getenv("LIVE_IDLE_TIMEOUT_SEC", "30")))
    vad_rms_threshold: float = field(default_factory=lambda: float(os.getenv("VAD_RMS_THRESHOLD", "150.0")))
    wake_word_threshold: float = field(default_factory=lambda: float(os.getenv("WAKE_WORD_THRESHOLD", "0.15")))

    # Windows PC Bridge
    pc_agent_url: str = field(default_factory=lambda: os.getenv("PC_AGENT_URL", "").rstrip("/"))
    pc_agent_token: str = field(default_factory=lambda: os.getenv("PC_AGENT_TOKEN", ""))
    pc_agent_fallback_urls: list[str] = field(
        default_factory=lambda: [
            u.strip().rstrip("/")
            for u in os.getenv("PC_AGENT_FALLBACK_URLS", "http://100.127.60.87:8766").split(",")
            if u.strip()
        ]
    )
    pc_mac_address: str = field(default_factory=lambda: os.getenv("PC_MAC_ADDRESS", "").strip())
    pc_ssh_user: str = field(default_factory=lambda: os.getenv("PC_SSH_USER", "srini").strip())
    pc_ssh_host: str = field(default_factory=lambda: os.getenv("PC_SSH_HOST", "").strip())
    pc_agent_dir: str = field(default_factory=lambda: os.getenv("PC_AGENT_DIR", r"F:\BRO\jarvis-pc").strip())
    pc_health_timeout_sec: float = field(
        default_factory=lambda: float(os.getenv("PC_HEALTH_TIMEOUT_SEC", "1.5"))
    )
    pc_wake_timeout_sec: int = field(
        default_factory=lambda: int(os.getenv("PC_WAKE_TIMEOUT_SEC", "60"))
    )

    pi_host: str = field(default_factory=lambda: os.getenv("PI_HOST", "0.0.0.0"))
    pi_port: int = field(default_factory=lambda: int(os.getenv("PI_PORT", "8765")))
    phone_bridge_port: int = field(default_factory=lambda: int(os.getenv("PHONE_BRIDGE_PORT", "8768")))
    allowed_roots: list[Path] = field(default_factory=_detect_allowed_roots)
    allowed_read_roots: list[Path] = field(default_factory=_detect_allowed_read_roots)

    @property
    def bt_mac_underscored(self) -> str:
        return self.bt_mac.replace(":", "_")

    @property
    def bt_card(self) -> str:
        return f"bluez_card.{self.bt_mac_underscored}"

    @property
    def bt_sink(self) -> str:
        return f"bluez_output.{self.bt_mac_underscored}.1"

    @property
    def bt_source(self) -> str:
        return f"bluez_input.{self.bt_mac}"


def get_config() -> PiConfig:
    cfg = PiConfig()
    (Path.home() / "shared").mkdir(parents=True, exist_ok=True)
    return cfg
