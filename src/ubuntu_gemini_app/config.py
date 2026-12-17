"""Typed configuration and path policies for ubuntu-gemini-app."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ubuntu_gemini_app.config_store import load_preferences

logger = logging.getLogger(__name__)


def _default_ipc_socket() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir) / "ubuntu-gemini-app.sock"
    return Path.home() / ".cache" / "ubuntu-gemini-app" / "agent.sock"


def _default_chrome_bridge_socket() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir) / "ubuntu-gemini-chrome-bridge.sock"
    return Path.home() / ".cache" / "ubuntu-gemini-app" / "chrome-bridge.sock"


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Gemini API
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_live_model: str = Field(default="gemini-4-live", alias="GEMINI_LIVE_MODEL")
    gemini_live_voice: str = Field(default="Kore", alias="GEMINI_LIVE_VOICE")
    gemini_thinking_level: Literal["minimal", "low", "medium", "high"] = Field(
        default="minimal", alias="GEMINI_THINKING_LEVEL"
    )
    inactivity_timeout_seconds: float = Field(
        default=25.0, alias="INACTIVITY_TIMEOUT_SECONDS", ge=5.0, le=115.0
    )
    enable_google_search: bool = Field(default=True, alias="ENABLE_GOOGLE_SEARCH")

    # Location awareness (Ubuntu GeoClue2 + HTTPS IP fallback or manual override)
    location_mode: Literal["auto", "manual", "off"] = Field(
        default="auto", alias="LOCATION_MODE"
    )
    user_location: str = Field(default="", alias="USER_LOCATION")
    location_cache_ttl_seconds: float = Field(
        default=900.0, alias="LOCATION_CACHE_TTL_SECONDS", ge=60.0, le=86400.0
    )

    # Vision & screen sharing
    enable_vision: bool = Field(default=True, alias="ENABLE_VISION")
    enable_proactive_video: bool = Field(default=False, alias="ENABLE_PROACTIVE_VIDEO")
    vision_max_width: int = Field(default=1280, alias="VISION_MAX_WIDTH", ge=320, le=2560)
    screen_share_fps: float = Field(default=1.0, alias="SCREEN_SHARE_FPS", ge=0.2, le=2.0)

    # Persistent personal memory
    memory_db_path: Path = Field(
        default=Path("~/.local/share/ubuntu-gemini-app/memory.db"),
        alias="MEMORY_DB_PATH",
    )

    # Persistent transcript & activity history
    history_db_path: Path = Field(
        default=Path("~/.local/share/ubuntu-gemini-app/history.db"),
        alias="HISTORY_DB_PATH",
    )
    history_max_sessions: int = Field(
        default=100, alias="HISTORY_MAX_SESSIONS", ge=1, le=5000
    )

    # Voice dictation ("Polish & Paste" via gemini-transcribe-live-1)
    dictation_model: str = Field(
        default="gemini-transcribe-live-1", alias="DICTATION_MODEL"
    )
    dictation_mode: Literal["SMART", "VERBATIM"] = Field(
        default="SMART", alias="DICTATION_MODE"
    )
    dictation_delivery: Literal["clipboard", "type"] = Field(
        default="clipboard", alias="DICTATION_DELIVERY"
    )
    dictation_custom_vocabulary: str = Field(
        default="", alias="DICTATION_CUSTOM_VOCABULARY"
    )
    dictation_silence_timeout_seconds: float = Field(
        default=6.0, alias="DICTATION_SILENCE_TIMEOUT_SECONDS", ge=1.5, le=60.0
    )

    # Wake word & activation mode
    activation_mode: Literal["hybrid", "wake_word", "push_to_talk"] = Field(
        default="hybrid", alias="ACTIVATION_MODE"
    )
    wake_word_model: str = Field(default="hey_jarvis", alias="WAKE_WORD_MODEL")
    wake_word_threshold: float = Field(default=0.5, alias="WAKE_WORD_THRESHOLD", ge=0.05, le=0.99)
    wake_word_cooldown_seconds: float = Field(default=2.0, alias="WAKE_WORD_COOLDOWN_SECONDS")

    # Persistent user preferences, tool audit log, and session usage meter
    preferences_path: Path = Field(
        default=Path("~/.config/ubuntu-gemini-app/preferences.toml"),
        alias="PREFERENCES_PATH",
    )
    audit_db_path: Path = Field(
        default=Path("~/.local/share/ubuntu-gemini-app/audit.db"),
        alias="AUDIT_DB_PATH",
    )
    usage_db_path: Path = Field(
        default=Path("~/.local/share/ubuntu-gemini-app/usage.db"),
        alias="USAGE_DB_PATH",
    )

    # Audio I/O & echo protection
    audio_backend: Literal["auto", "pipewire", "sounddevice"] = Field(
        default="auto", alias="AUDIO_BACKEND"
    )
    # auto: PipeWire AEC + playback RMS barge-in gate (prevents speaker self-interruption)
    # half_duplex: strictly mute mic while Gemini is speaking (100% echo-proof on loud speakers)
    # off: raw full-duplex (best when wearing headphones)
    echo_protection: Literal["auto", "half_duplex", "off"] = Field(
        default="auto", alias="ECHO_PROTECTION"
    )
    barge_in_rms_threshold: int = Field(
        default=950, alias="BARGE_IN_RMS_THRESHOLD", ge=0, le=32767
    )
    playback_echo_tail_seconds: float = Field(
        default=0.5, alias="PLAYBACK_ECHO_TAIL_SECONDS", ge=0.0, le=3.0
    )
    auto_duck_media: Literal["off", "duck", "pause"] = Field(
        default="duck", alias="AUTO_DUCK_MEDIA"
    )
    duck_volume_percent: int = Field(default=20, alias="DUCK_VOLUME_PERCENT", ge=0, le=100)
    auto_detect_headphones: bool = Field(default=True, alias="AUTO_DETECT_HEADPHONES")
    input_sample_rate: int = 16000
    output_sample_rate: int = 24000
    frame_ms: int = 80

    # Local files policy (colon-separated)
    allowed_dirs: str = Field(
        default="~/Documents:~/Downloads:~/Desktop",
        alias="ALLOWED_DIRS",
    )

    # Safety gate
    confirmation_ttl_seconds: float = Field(default=60.0, alias="CONFIRMATION_TTL_SECONDS", ge=5.0)

    # IPC & UI
    ipc_socket_path: Path = Field(default_factory=_default_ipc_socket, alias="IPC_SOCKET_PATH")
    enable_ui: bool = Field(default=True, alias="ENABLE_UI")
    ui_mode: Literal["topbar", "pill"] = Field(default="topbar", alias="UI_MODE")
    auto_show_confirm_card: bool = Field(default=True, alias="AUTO_SHOW_CONFIRM_CARD")

    # Google Workspace OAuth2 (Slice 3)
    google_oauth_client_path: Path = Field(
        default=Path("~/.config/ubuntu-gemini-app/google_oauth_client.json"),
        alias="GOOGLE_OAUTH_CLIENT_PATH",
    )
    google_oauth_token_path: Path = Field(
        default=Path("~/.config/ubuntu-gemini-app/google_oauth_token.json"),
        alias="GOOGLE_OAUTH_TOKEN_PATH",
    )

    # Browser automation (Chrome Extension Bridge default + optional CDP fallback)
    browser_backend: Literal["auto", "extension", "cdp"] = Field(
        default="auto",
        alias="BROWSER_BACKEND",
    )
    chrome_bridge_socket_path: Path = Field(
        default_factory=_default_chrome_bridge_socket,
        alias="CHROME_BRIDGE_SOCKET_PATH",
    )
    chrome_profile_dir: Path = Field(
        default=Path("~/.config/ubuntu-gemini-app/chrome-profile"),
        alias="CHROME_PROFILE_DIR",
    )
    chrome_cdp_port: int = Field(default=9222, alias="CHROME_CDP_PORT")
    cdp_url: str | None = Field(default=None, alias="CDP_URL")

    # Optional MCP config (Slice 4)
    mcp_config_path: Path = Field(
        default=Path("~/.config/ubuntu-gemini-app/config.toml"),
        alias="MCP_CONFIG_PATH",
    )

    # Proactive spoken alerts, persistent reminders & calendar heads-up
    reminders_path: Path = Field(
        default=Path("~/.local/share/ubuntu-gemini-app/reminders.json"),
        alias="REMINDERS_PATH",
    )
    proactive_spoken_alerts: bool = Field(
        default=True,
        alias="PROACTIVE_SPOKEN_ALERTS",
    )
    proactive_respect_dnd: bool = Field(
        default=True,
        alias="PROACTIVE_RESPECT_DND",
    )
    proactive_calendar_alerts: bool = Field(
        default=True,
        alias="PROACTIVE_CALENDAR_ALERTS",
    )
    calendar_alert_lead_minutes: int = Field(
        default=5,
        alias="CALENDAR_ALERT_LEAD_MINUTES",
        ge=1,
        le=60,
    )
    calendar_poll_interval_seconds: float = Field(
        default=120.0,
        alias="CALENDAR_POLL_INTERVAL_SECONDS",
        ge=15.0,
        le=900.0,
    )

    @field_validator(
        "ipc_socket_path",
        "chrome_bridge_socket_path",
        "google_oauth_client_path",
        "google_oauth_token_path",
        "chrome_profile_dir",
        "mcp_config_path",
        "memory_db_path",
        "history_db_path",
        "reminders_path",
        "preferences_path",
        "audit_db_path",
        "usage_db_path",
        mode="before",
    )
    @classmethod
    def _expand_path(cls, value: str | Path) -> Path:
        return Path(str(value)).expanduser()

    @property
    def allowed_dir_paths(self) -> list[Path]:
        paths: list[Path] = []
        for raw in self.allowed_dirs.split(":"):
            cleaned = raw.strip()
            if cleaned:
                paths.append(Path(cleaned).expanduser().resolve())
        return paths

    @property
    def frame_samples(self) -> int:
        return int(self.input_sample_rate * self.frame_ms / 1000)

    @property
    def frame_bytes(self) -> int:
        # 16-bit mono PCM -> 2 bytes per sample
        return self.frame_samples * 2

    def ensure_api_key(self) -> str:
        """Return the configured Gemini API key or raise an actionable error."""
        key = (self.gemini_api_key or "").strip()
        if not key or key == "your_gemini_api_key_here":
            raise RuntimeError(
                "GEMINI_API_KEY is missing. Copy .env.example to .env and set "
                "GEMINI_API_KEY=<your key> (or export GEMINI_API_KEY in your shell)."
            )
        return key


def _resolve_default_env_file() -> Path | None:
    """Locate .env from CWD, ~/.config/ubuntu-gemini-app/.env, or project root."""
    candidates = [
        Path.cwd() / ".env",
        Path.home() / ".config" / "ubuntu-gemini-app" / ".env",
        Path(__file__).resolve().parents[2] / ".env",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def load_settings(
    env_file: str | Path | None = None,
    *,
    preferences_path: str | Path | None = None,
) -> Settings:
    """Load settings with precedence: defaults < .env < preferences.toml < process env vars."""
    target = Path(env_file) if env_file is not None else _resolve_default_env_file()
    effective_env_file = target if (target is not None and target.is_file()) else None

    base = Settings(_env_file=effective_env_file)
    prefs_file = (
        Path(preferences_path).expanduser()
        if preferences_path is not None
        else base.preferences_path
    )
    prefs = load_preferences(prefs_file)

    override_kwargs: dict[str, Any] = {}
    if preferences_path is not None:
        override_kwargs["PREFERENCES_PATH"] = prefs_file

    for key, value in prefs.items():
        field_info = Settings.model_fields.get(key)
        if field_info is None:
            continue
        alias = field_info.alias or key
        if alias in os.environ or key in os.environ or key.upper() in os.environ:
            continue
        override_kwargs[alias] = value

    if not override_kwargs:
        return base

    try:
        return Settings(_env_file=effective_env_file, **override_kwargs)
    except ValidationError as exc:
        logger.warning(
            "Ignoring invalid preferences in %s: %s",
            prefs_file,
            exc,
        )
        return base
