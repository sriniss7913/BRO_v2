"""Configuration management for Jarvis PC Assistant."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - fallback when python-dotenv is absent
    def load_dotenv(*_args: object, **_kwargs: object) -> bool:
        return False


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _parse_optional_int(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def _parse_float(value: str | None, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value.strip())
    except ValueError:
        return default


def _parse_workspaces(value: str | None) -> list[Path]:
    if not value:
        return [BASE_DIR.parent.resolve()]
    paths: list[Path] = []
    for raw in value.split(","):
        cleaned = raw.strip()
        if cleaned:
            paths.append(Path(cleaned).expanduser().resolve())
    return paths or [BASE_DIR.parent.resolve()]


@dataclass
class JarvisConfig:
    """Central runtime configuration for Jarvis."""

    # Paths
    base_dir: Path = BASE_DIR
    data_dir: Path = field(default_factory=lambda: BASE_DIR / "data")
    memories_dir: Path = field(default_factory=lambda: BASE_DIR / "data" / "memories")
    skills_dir: Path = field(default_factory=lambda: BASE_DIR / "data" / "skills")
    logs_dir: Path = field(default_factory=lambda: BASE_DIR / "data" / "logs")
    log_file: Path = field(default_factory=lambda: BASE_DIR / "data" / "logs" / "jarvis.log")
    audit_log_file: Path = field(default_factory=lambda: BASE_DIR / "data" / "logs" / "autonomy_audit.jsonl")
    mcp_servers_file: Path = field(default_factory=lambda: BASE_DIR / "data" / "mcp_servers.json")
    db_path: Path = field(default_factory=lambda: BASE_DIR / "data" / "jarvis_sessions.db")

    # Gemini SDK & Models
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    gemini_model: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-3.8-flash"))
    gemini_live_model: str = field(default_factory=lambda: os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live"))
    gemini_fast_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite")
    )
    gemini_reasoning_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_REASONING_MODEL", "gemini-3.5-flash")
    )

    # Voice Pipeline
    voice_mode: Literal["hybrid_tts", "native_live", "vad_text"] = field(
        default_factory=lambda: (
            "vad_text"
            if os.getenv("VOICE_MODE", "native_live").strip().lower() == "vad_text"
            else (
                "hybrid_tts"
                if os.getenv("VOICE_MODE", "native_live").strip().lower() == "hybrid_tts"
                else "native_live"
            )
        )
    )
    vad_silence_ms: int = field(default_factory=lambda: max(100, _parse_int(os.getenv("VAD_SILENCE_MS"), 650)))
    vad_min_speech_ms: int = field(
        default_factory=lambda: max(50, _parse_int(os.getenv("VAD_MIN_SPEECH_MS"), 300))
    )
    vad_max_utterance_sec: int = field(
        default_factory=lambda: max(2, _parse_int(os.getenv("VAD_MAX_UTTERANCE_SEC"), 20))
    )
    vad_energy_multiplier: float = field(
        default_factory=lambda: max(1.1, _parse_float(os.getenv("VAD_ENERGY_MULTIPLIER"), 2.2))
    )
    vad_min_rms: float = field(default_factory=lambda: max(10.0, _parse_float(os.getenv("VAD_MIN_RMS"), 80.0)))
    vad_max_noise_floor: float = field(
        default_factory=lambda: max(50.0, _parse_float(os.getenv("VAD_MAX_NOISE_FLOOR"), 400.0))
    )
    vad_max_threshold: float = field(
        default_factory=lambda: max(100.0, _parse_float(os.getenv("VAD_MAX_THRESHOLD"), 500.0))
    )
    live_voice_name: str = field(default_factory=lambda: os.getenv("LIVE_VOICE_NAME", "Kore"))
    live_response_modality: Literal["TEXT", "AUDIO"] = field(
        default_factory=lambda: (
            "TEXT"
            if os.getenv("LIVE_RESPONSE_MODALITY", "AUDIO").strip().upper() == "TEXT"
            else "AUDIO"
        )
    )
    live_allow_barge_in: bool = field(default_factory=lambda: _parse_bool(os.getenv("LIVE_ALLOW_BARGE_IN"), False))
    live_speaker_cooldown_ms: int = field(
        default_factory=lambda: max(0, _parse_int(os.getenv("LIVE_SPEAKER_COOLDOWN_MS"), 350))
    )
    live_auto_mute_on_media: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("LIVE_AUTO_MUTE_ON_MEDIA"), True)
    )
    live_idle_timeout_sec: int = field(
        default_factory=lambda: max(0, _parse_int(os.getenv("LIVE_IDLE_TIMEOUT_SEC"), 25))
    )
    tts_voice: str = field(default_factory=lambda: os.getenv("TTS_VOICE", "ta-IN-ValluvarNeural"))
    tts_rate: str = field(default_factory=lambda: os.getenv("TTS_RATE", "+10%"))
    vad_tts_enabled: bool = field(default_factory=lambda: _parse_bool(os.getenv("VAD_TTS_ENABLED"), True))
    wake_word_enabled: bool = field(default_factory=lambda: _parse_bool(os.getenv("WAKE_WORD_ENABLED"), False))
    auto_approve_all: bool = field(default_factory=lambda: _parse_bool(os.getenv("AUTO_APPROVE_ALL"), False))
    wake_word_model: str = field(default_factory=lambda: os.getenv("WAKE_WORD_MODEL", "hey_bro"))
    wake_word_threshold: float = field(
        default_factory=lambda: _parse_float(os.getenv("WAKE_WORD_THRESHOLD"), 0.5)
    )
    mic_sample_rate: int = field(default_factory=lambda: _parse_int(os.getenv("MIC_SAMPLE_RATE"), 16000))
    mic_device_index: int | None = field(default_factory=lambda: _parse_optional_int(os.getenv("MIC_DEVICE_INDEX")))
    speaker_device_index: int | None = field(
        default_factory=lambda: _parse_optional_int(os.getenv("SPEAKER_DEVICE_INDEX"))
    )
    push_to_talk_key: str = field(default_factory=lambda: os.getenv("PUSH_TO_TALK_KEY", "ctrl+space"))

    # Strict Opt-In Camera Policy (non-negotiable: always False at startup)
    CAMERA_ENABLED: bool = False
    LIVE_STREAM_ACTIVE: bool = False
    camera_fps: int = field(default_factory=lambda: max(1, _parse_int(os.getenv("CAMERA_FPS"), 1)))
    camera_inactivity_timeout_sec: int = field(
        default_factory=lambda: max(10, _parse_int(os.getenv("CAMERA_INACTIVITY_TIMEOUT_SEC"), 60))
    )
    camera_index: int = field(default_factory=lambda: _parse_int(os.getenv("CAMERA_INDEX"), 0))

    # FastMCP Server (Raspberry Pi 4 Hub Readiness)
    mcp_host: str = field(default_factory=lambda: os.getenv("MCP_HOST", "127.0.0.1"))
    mcp_port: int = field(default_factory=lambda: _parse_int(os.getenv("MCP_PORT"), 8765))
    pc_worker_token: str = field(default_factory=lambda: os.getenv("PC_WORKER_TOKEN", ""))
    pi_agent_url: str = field(
        default_factory=lambda: (os.getenv("PI_AGENT_URL", "http://100.79.87.60:8768") or "http://100.79.87.60:8768").strip().rstrip("/")
    )
    pi_ws_url: str = field(default_factory=lambda: os.getenv("PI_WS_URL", "").strip())
    bro_workspace_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("BRO_WORKSPACE_DIR", "").strip()
            or (r"D:\BRO_Workspace" if Path("D:\\").exists() else r"F:\BRO\BRO_Workspace")
        )
    )
    idle_sleep_minutes: int = field(default_factory=lambda: max(1, _parse_int(os.getenv("IDLE_SLEEP_MINUTES"), 15)))
    idle_sleep_enabled: bool = field(default_factory=lambda: _parse_bool(os.getenv("IDLE_SLEEP_ENABLED"), False))

    # Workspace & Safety
    allowed_workspaces: list[Path] = field(
        default_factory=lambda: _parse_workspaces(os.getenv("ALLOWED_WORKSPACES"))
    )
    agy_max_retries: int = field(default_factory=lambda: max(1, _parse_int(os.getenv("AGY_MAX_RETRIES"), 3)))

    # Autonomous Agent, Proactive Daemon, Browser & Budget Guardrails
    autonomy_max_steps: int = field(
        default_factory=lambda: max(1, _parse_int(os.getenv("AUTONOMY_MAX_STEPS"), 12))
    )
    autonomy_task_budget_inr: float = field(
        default_factory=lambda: max(0.5, _parse_float(os.getenv("AUTONOMY_TASK_BUDGET_INR"), 10.0))
    )
    proactive_daemon_enabled: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("PROACTIVE_DAEMON_ENABLED"), True)
    )
    playwright_headless: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("PLAYWRIGHT_HEADLESS"), True)
    )
    daily_budget_inr: float = field(
        default_factory=lambda: max(1.0, _parse_float(os.getenv("DAILY_BUDGET_INR"), 50.0))
    )
    max_consecutive_errors: int = field(
        default_factory=lambda: max(1, _parse_int(os.getenv("MAX_CONSECUTIVE_ERRORS"), 3))
    )

    # Bounded Memory Limits
    max_user_memory_chars: int = 4000
    max_memory_chars: int = 8000

    def ensure_directories(self) -> None:
        """Create required data directories if they do not exist."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.memories_dir.mkdir(parents=True, exist_ok=True)
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    def is_path_in_workspace(self, target: str | Path) -> bool:
        """Return True if target resolves inside one of the allowed workspaces."""
        try:
            resolved = Path(target).expanduser().resolve()
        except OSError:
            return False
        for ws in self.allowed_workspaces:
            try:
                resolved.relative_to(ws.resolve())
                return True
            except ValueError:
                continue
        return False


def get_config() -> JarvisConfig:
    """Create and initialize a JarvisConfig instance."""
    cfg = JarvisConfig()
    # Enforce camera disabled on every startup regardless of environment
    cfg.CAMERA_ENABLED = False
    cfg.LIVE_STREAM_ACTIVE = False
    cfg.ensure_directories()
    return cfg
