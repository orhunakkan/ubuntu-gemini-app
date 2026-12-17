"""Safe non-secret persistent user preferences stored in preferences.toml."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import tempfile
import tomllib
from typing import Any

from pydantic import ValidationError

logger = logging.getLogger(__name__)

# Strict allowlist of user-editable non-secret preference keys.
# Never include gemini_api_key, OAuth paths, or socket paths here.
EDITABLE_PREF_KEYS: tuple[str, ...] = (
    "gemini_live_model",
    "gemini_live_voice",
    "gemini_thinking_level",
    "inactivity_timeout_seconds",
    "activation_mode",
    "wake_word_model",
    "wake_word_threshold",
    "echo_protection",
    "barge_in_rms_threshold",
    "confirmation_ttl_seconds",
    "allowed_dirs",
    "ui_mode",
    "browser_backend",
    "location_mode",
    "user_location",
)

EDITABLE_PREF_KEY_SET: frozenset[str] = frozenset(EDITABLE_PREF_KEYS)

# Curated built-in list of popular Gemini 4 Live preset voices.
CURATED_VOICES: list[str] = [
    "Kore",
    "Puck",
    "Charon",
    "Fenrir",
    "Aoede",
    "Leda",
    "Orus",
    "Zephyr",
    "Achernar",
    "Algenib",
    "Callirrhoe",
    "Despina",
    "Erinome",
    "Gacrux",
    "Iapetus",
    "Laomedeia",
    "Pulcherrima",
    "Rasalgethi",
    "Sadachbia",
    "Schedar",
    "Sulafat",
    "Umbriel",
    "Vindemiatrix",
    "Zubenelgenubi",
]

RESTART_REQUIRED_KEYS: frozenset[str] = frozenset({"ui_mode", "wake_word_model"})


def _toml_escape_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\b", "\\b")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\f", "\\f")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _toml_format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(float(value))
    if isinstance(value, str):
        return _toml_escape_string(value)
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_toml_format_value(item) for item in value)
        return f"[{inner}]"
    return _toml_escape_string(str(value))


def serialize_preferences_toml(prefs: dict[str, Any]) -> str:
    """Serialize allowlisted preference key-value pairs as clean TOML."""
    lines = [
        "# Runtime user preferences for ubuntu-gemini-app.",
        "# Secrets such as GEMINI_API_KEY are never stored in this file.",
        "",
    ]
    for key in EDITABLE_PREF_KEYS:
        if key in prefs:
            lines.append(f"{key} = {_toml_format_value(prefs[key])}")
    return "\n".join(lines) + "\n"


def load_preferences(path: Path) -> dict[str, Any]:
    """Read editable user preferences from a TOML file; returns {} if missing or invalid."""
    target = Path(path).expanduser()
    if not target.is_file():
        return {}
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("Failed reading preferences from %s: %s", target, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k in EDITABLE_PREF_KEY_SET}


def _validate_merged_preferences(merged: dict[str, Any]) -> dict[str, Any]:
    """Validate merged preference values against Settings and return normalized values."""
    from ubuntu_gemini_app.config import Settings

    alias_kwargs: dict[str, Any] = {}
    for key, value in merged.items():
        if key not in EDITABLE_PREF_KEY_SET:
            raise ValueError(f"Preference key '{key}' is not editable.")
        if key in ("gemini_live_model", "gemini_live_voice", "wake_word_model"):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Preference '{key}' must be a non-empty string.")
            value = value.strip()
        field_info = Settings.model_fields[key]
        alias = field_info.alias or key
        alias_kwargs[alias] = value

    try:
        validated = Settings(_env_file=None, **alias_kwargs)
    except ValidationError as exc:
        raise ValueError(f"Invalid preference value: {exc}") from exc

    return {key: getattr(validated, key) for key in merged}


def save_preferences(path: Path, updates: dict[str, Any]) -> dict[str, Any]:
    """Validate and atomically persist allowlisted user preference overrides to TOML (0600)."""
    if not isinstance(updates, dict):
        raise ValueError("Preference updates must be a mapping.")

    unknown_or_secret = [k for k in updates if k not in EDITABLE_PREF_KEY_SET]
    if unknown_or_secret:
        bad_list = ", ".join(sorted(str(k) for k in unknown_or_secret))
        raise ValueError(
            f"Refusing to save disallowed or unknown preference key(s): {bad_list}"
        )

    target = Path(path).expanduser()
    existing = load_preferences(target)
    merged = {**existing, **updates}
    normalized = _validate_merged_preferences(merged)

    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, 0o700)

    content = serialize_preferences_toml(normalized)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".preferences.",
        suffix=".tmp",
        dir=str(parent),
    )
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return normalized


def get_sanitized_settings(settings: Any) -> dict[str, Any]:
    """Return a JSON-serializable dict of allowlisted non-secret settings."""
    return {key: getattr(settings, key) for key in EDITABLE_PREF_KEYS}
