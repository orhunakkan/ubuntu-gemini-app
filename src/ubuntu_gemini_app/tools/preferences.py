"""Runtime agent preferences & voice/thinking/echo switching tool plugin."""

from __future__ import annotations

from typing import Any, Callable

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.config_store import (
    CURATED_VOICES,
    save_preferences,
)
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin

_VALID_THINKING_LEVELS = ("minimal", "low", "medium", "high")
_VALID_ECHO_MODES = ("auto", "half_duplex", "off")
_CURATED_VOICE_MAP = {v.lower(): v for v in CURATED_VOICES}


class PreferencesPlugin(ToolPlugin):
    """Allows inspecting and switching voice, thinking level, and echo protection at runtime."""

    name = "preferences"

    def __init__(
        self,
        settings: Settings,
        *,
        on_settings_updated: Callable[[dict[str, Any], bool], dict[str, Any] | None] | None = None,
        get_active_session: Callable[[], Any | None] | None = None,
    ) -> None:
        self.settings = settings
        self._on_settings_updated = on_settings_updated
        self._get_active_session = get_active_session

    def get_agent_settings(self) -> dict[str, Any]:
        """Return current non-secret runtime settings."""
        return {
            "status": "ok",
            "settings": {
                "model": self.settings.gemini_live_model,
                "voice": self.settings.gemini_live_voice,
                "thinking_level": self.settings.gemini_thinking_level,
                "echo_protection": self.settings.echo_protection,
                "activation_mode": self.settings.activation_mode,
                "wake_word_model": self.settings.wake_word_model,
                "wake_word_threshold": self.settings.wake_word_threshold,
                "inactivity_timeout_seconds": self.settings.inactivity_timeout_seconds,
                "allowed_dirs": [str(p) for p in self.settings.allowed_dir_paths],
                "ui_mode": self.settings.ui_mode,
                "browser_backend": self.settings.browser_backend,
                "location_mode": self.settings.location_mode,
                "user_location": self.settings.user_location,
            },
            "curated_voices": list(CURATED_VOICES),
        }

    def _apply_update(self, updates: dict[str, Any], *, apply_now: bool = False) -> dict[str, Any]:
        if self._on_settings_updated is not None:
            hook_res = self._on_settings_updated(updates, apply_now)
            if isinstance(hook_res, dict):
                return hook_res

        saved = save_preferences(self.settings.preferences_path, updates)
        for key, value in updates.items():
            if key in saved:
                setattr(self.settings, key, saved[key])
        return {"saved": saved, "reconnecting": False}

    def set_voice(self, voice_name: str, apply_now: bool = False) -> dict[str, Any]:
        """Persist a new Gemini Live voice and optionally reconnect cleanly after this turn."""
        cleaned = (voice_name or "").strip()
        if not cleaned:
            return {"status": "error", "error": "voice_name must be a non-empty string."}

        normalized = _CURATED_VOICE_MAP.get(cleaned.lower(), cleaned)
        try:
            self._apply_update({"gemini_live_voice": normalized}, apply_now=bool(apply_now))
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

        reconnecting = False
        session = self._get_active_session() if self._get_active_session is not None else None
        if apply_now and session is not None and hasattr(session, "request_reconnect"):
            session.request_reconnect(after_turn=True)
            reconnecting = True

        return {
            "status": "ok",
            "voice": normalized,
            "apply_now": bool(apply_now),
            "reconnecting_after_turn": reconnecting,
            "summary": (
                f"Voice switched to '{normalized}'"
                + (" (reconnecting after this turn)" if reconnecting else " (applies on next session)")
            ),
        }

    def set_thinking_level(
        self,
        level: str,
        apply_now: bool = False,
    ) -> dict[str, Any]:
        """Persist a new Gemini Live thinking level (`minimal`, `low`, `medium`, `high`)."""
        norm = (level or "").strip().lower()
        if norm not in _VALID_THINKING_LEVELS:
            return {
                "status": "error",
                "error": (
                    f"Invalid thinking level '{level}'. "
                    f"Choose one of: {', '.join(_VALID_THINKING_LEVELS)}."
                ),
            }

        try:
            self._apply_update({"gemini_thinking_level": norm}, apply_now=bool(apply_now))
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

        reconnecting = False
        session = self._get_active_session() if self._get_active_session is not None else None
        if apply_now and session is not None and hasattr(session, "request_reconnect"):
            session.request_reconnect(after_turn=True)
            reconnecting = True

        return {
            "status": "ok",
            "thinking_level": norm,
            "apply_now": bool(apply_now),
            "reconnecting_after_turn": reconnecting,
            "summary": (
                f"Thinking level set to '{norm}'"
                + (" (reconnecting after this turn)" if reconnecting else " (applies on next session)")
            ),
        }

    def set_echo_protection(self, mode: str) -> dict[str, Any]:
        """Persist and immediately apply echo protection mode (`auto`, `half_duplex`, `off`)."""
        norm = (mode or "").strip().lower()
        if norm not in _VALID_ECHO_MODES:
            return {
                "status": "error",
                "error": (
                    f"Invalid echo protection mode '{mode}'. "
                    f"Choose one of: {', '.join(_VALID_ECHO_MODES)}."
                ),
            }

        try:
            self._apply_update({"echo_protection": norm}, apply_now=True)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

        session = self._get_active_session() if self._get_active_session is not None else None
        if session is not None and hasattr(session, "set_echo_protection"):
            session.set_echo_protection(norm)

        return {
            "status": "ok",
            "echo_protection": norm,
            "applied_immediately": True,
            "summary": f"Echo protection set to '{norm}' immediately.",
        }

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="get_agent_settings",
                description=(
                    "Inspect the voice assistant's current non-secret runtime settings "
                    "(voice, thinking_level, echo_protection, activation_mode, wake_word_model, allowed_dirs)."
                ),
                parameters={"type": "object", "properties": {}},
                handler=self.get_agent_settings,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="set_voice",
                description=(
                    "Change the assistant's Gemini Live preset voice (for example Kore, Puck, Charon, "
                    "Fenrir, Aoede, Zephyr, or any valid Gemini 4 Live preset voice) and persist it."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "voice_name": {
                            "type": "string",
                            "description": "Preset voice name (e.g. 'Puck', 'Charon', 'Aoede', 'Kore').",
                        },
                        "apply_now": {
                            "type": "boolean",
                            "description": (
                                "If true, cleanly reconnect after finishing this reply so the new voice "
                                "takes effect right away while keeping conversation context (default false)."
                            ),
                        },
                    },
                    "required": ["voice_name"],
                },
                handler=self.set_voice,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="set_thinking_level",
                description=(
                    "Change the Gemini 4 Live thinking level ('minimal', 'low', 'medium', or 'high') "
                    "and persist it to preferences."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "level": {
                            "type": "string",
                            "enum": list(_VALID_THINKING_LEVELS),
                            "description": "Thinking depth: minimal (fastest), low, medium, or high.",
                        },
                        "apply_now": {
                            "type": "boolean",
                            "description": (
                                "If true, cleanly reconnect after finishing this reply so the new thinking "
                                "level applies immediately (default false)."
                            ),
                        },
                    },
                    "required": ["level"],
                },
                handler=self.set_thinking_level,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="set_echo_protection",
                description=(
                    "Change microphone echo protection ('auto', 'half_duplex', or 'off') and apply it "
                    "immediately to the active voice session."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "mode": {
                            "type": "string",
                            "enum": list(_VALID_ECHO_MODES),
                            "description": "auto (AEC + barge-in gate), half_duplex (mute while speaking), or off (headphones).",
                        }
                    },
                    "required": ["mode"],
                },
                handler=self.set_echo_protection,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
