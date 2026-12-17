"""Main daemon entrypoint and CLI for ubuntu-gemini-app."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import sys
import time
from typing import Any, Awaitable, Callable

from ubuntu_gemini_app.audio.io_stream import (
    AudioIOStream,
    check_pipewire_aec,
    configure_pipewire_aec,
)
from ubuntu_gemini_app.audio.routing import AudioEnvironmentController
from ubuntu_gemini_app.audio.wake_word import WakeWordDetector
from ubuntu_gemini_app.config import Settings, load_settings
from ubuntu_gemini_app.config_store import (
    CURATED_VOICES,
    RESTART_REQUIRED_KEYS,
    get_sanitized_settings,
    save_preferences,
)
from ubuntu_gemini_app.history import HistoryPlugin, TranscriptStore
from ubuntu_gemini_app.live.dictation import DictationSession
from ubuntu_gemini_app.live.session import GeminiLiveSession
from ubuntu_gemini_app.memory import MemoryPlugin, MemoryStore
from ubuntu_gemini_app.proactive import (
    ProactiveAnnouncementManager,
    RemindersPlugin,
    ReminderStore,
)
from ubuntu_gemini_app.safety.audit import AuditLogger
from ubuntu_gemini_app.safety.gate import SafetyGate
from ubuntu_gemini_app.state import AgentState, StatusEvent
from ubuntu_gemini_app.tools.chrome_bridge import (
    ChromeBridgeError,
    ChromeBridgeNotConnectedError,
    ChromeExtensionBridgeServer,
    DEFAULT_EXTENSION_ID,
    IPCChromeBridgeProxy,
    find_installed_manifests,
    get_extension_id_from_manifest,
    install_native_messaging_manifests,
)
from ubuntu_gemini_app.tools.location import LocationPlugin, LocationProvider
from ubuntu_gemini_app.tools.preferences import PreferencesPlugin
from ubuntu_gemini_app.tools.registry import ToolRegistry
from ubuntu_gemini_app.tools.routines import RoutineManager, RoutinesPlugin
from ubuntu_gemini_app.tools.vision import (
    ScreenCaptureBackend,
    ScreenCaptureError,
    VisionPlugin,
)
from ubuntu_gemini_app.ui.indicator import IPCServer, StatusIndicator, send_ipc_command
from ubuntu_gemini_app.usage import UsageTracker, format_token_count, format_usage_today_label

logger = logging.getLogger(__name__)


class _SessionScreenShareProxy:
    """Delegates VisionPlugin screen-share start/stop to whichever Live session is active."""

    def __init__(self, get_session: Callable[[], GeminiLiveSession | None]) -> None:
        self._get_session = get_session

    async def start_screen_share(
        self,
        capture_fn: Callable[[], Awaitable[bytes]],
        fps: float = 1.0,
    ) -> dict[str, Any]:
        session = self._get_session()
        if session is None:
            return {"status": "error", "error": "No active Gemini Live session."}
        return await session.start_screen_share(capture_fn, fps=fps)

    async def stop_screen_share(self) -> dict[str, Any]:
        session = self._get_session()
        if session is None:
            return {"status": "ok", "screen_sharing": False, "was_active": False}
        return await session.stop_screen_share()


def build_default_registry(
    settings: Settings,
    on_pending_changed=None,
    chrome_bridge: Any | None = None,
    memory_store: MemoryStore | None = None,
    transcript_store: TranscriptStore | None = None,
    vision_backend: ScreenCaptureBackend | None = None,
    frame_sender: Callable[[bytes], Awaitable[bool]] | None = None,
    screen_share_controller: Any | None = None,
    on_timer_done: Callable[[str], Any] | None = None,
    reminder_store: ReminderStore | None = None,
    routine_manager: RoutineManager | None = None,
    audit_logger: AuditLogger | None = None,
    file_manager: Any | None = None,
    location_provider: LocationProvider | None = None,
    on_settings_updated: Callable[[dict[str, Any], bool], dict[str, Any] | None] | None = None,
    get_active_session: Callable[[], Any | None] | None = None,
) -> ToolRegistry:
    """Create the ToolRegistry with SafetyGate and all available tool plugins."""
    gate = SafetyGate(
        ttl_seconds=settings.confirmation_ttl_seconds,
        on_pending_changed=on_pending_changed,
        audit_logger=audit_logger,
    )
    registry = ToolRegistry(safety_gate=gate, audit_logger=audit_logger)

    # Persistent personal memory plugin
    store = memory_store or MemoryStore(settings.memory_db_path)
    registry.register_plugin(MemoryPlugin(store))

    # Persistent transcript & activity history plugin
    h_store = transcript_store or TranscriptStore(
        settings.history_db_path,
        max_sessions=settings.history_max_sessions,
    )
    registry.register_plugin(HistoryPlugin(h_store))

    # Screen & browser-tab vision plugin
    if settings.enable_vision:
        backend = vision_backend or ScreenCaptureBackend(
            chrome_bridge=chrome_bridge,
            max_width=settings.vision_max_width,
        )
        registry.register_plugin(
            VisionPlugin(
                backend=backend,
                frame_sender=frame_sender,
                screen_share_controller=screen_share_controller,
            )
        )

    # Register optional Slice 2-4 plugins if modules are present
    try:
        from ubuntu_gemini_app.tools.apps import AppLauncherPlugin

        registry.register_plugin(AppLauncherPlugin())
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.system import UbuntuSystemController, UbuntuSystemPlugin

        registry.register_plugin(
            UbuntuSystemPlugin(controller=UbuntuSystemController(on_timer_done=on_timer_done))
        )
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.windows import WindowControlPlugin

        registry.register_plugin(WindowControlPlugin())
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.files import LocalFilesPlugin

        registry.register_plugin(
            LocalFilesPlugin(allowed_dirs=settings.allowed_dir_paths, manager=file_manager)
        )
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.workspace import GoogleWorkspacePlugin

        registry.register_plugin(GoogleWorkspacePlugin(settings=settings))
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.browser import BrowserControlPlugin

        registry.register_plugin(
            BrowserControlPlugin(settings=settings, chrome_bridge=chrome_bridge)
        )
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.native import register_native_plugins

        register_native_plugins(registry, settings=settings)
    except ImportError:
        pass

    # Runtime preferences & voice/thinking/echo switching plugin
    registry.register_plugin(
        PreferencesPlugin(
            settings,
            on_settings_updated=on_settings_updated,
            get_active_session=get_active_session,
        )
    )

    # Location awareness plugin (GeoClue2, HTTPS IP fallback, manual override)
    loc_provider = location_provider or LocationProvider(settings)
    registry.register_plugin(
        LocationPlugin(
            loc_provider,
            on_settings_updated=on_settings_updated,
        )
    )

    # Persistent spoken reminders plugin
    rem_store = reminder_store or ReminderStore(settings.reminders_path)
    registry.register_plugin(RemindersPlugin(rem_store))

    # Declarative voice routines plugin (registered last so it can inspect all tools)
    r_mgr = routine_manager or RoutineManager(settings.mcp_config_path, registry)
    registry.register_plugin(RoutinesPlugin(r_mgr))

    return registry


class VoiceAgentDaemon:
    """Runs always-listening local wake word + IPC hotkey trigger + Gemini Live session."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._active_session: GeminiLiveSession | None = None
        self._active_dictation: DictationSession | None = None
        self._audio: AudioIOStream | None = None
        self._wake_detector: WakeWordDetector | None = None
        self._audit_logger = AuditLogger(settings.audit_db_path)
        self._usage_tracker = UsageTracker(settings.usage_db_path)
        self._ipc = IPCServer(
            settings.ipc_socket_path,
            self._handle_ipc_command,
            status_enricher=self._status_extra,
        )
        self._indicator = StatusIndicator(
            settings.ipc_socket_path,
            enabled=settings.enable_ui,
            mode=settings.ui_mode,
        )
        self._chrome_bridge = ChromeExtensionBridgeServer(settings.chrome_bridge_socket_path)
        self._memory_store = MemoryStore(settings.memory_db_path)
        self._transcript_store = TranscriptStore(
            settings.history_db_path,
            max_sessions=settings.history_max_sessions,
        )
        self._audio_env = AudioEnvironmentController()
        self._vision_backend = ScreenCaptureBackend(
            chrome_bridge=self._chrome_bridge,
            max_width=settings.vision_max_width,
        )
        self._pending_initial_capture = False
        self._pending_screen_share: tuple[str, float] | None = None
        self._pending_continue_mode = False
        self._pending_continue_session_id: str | None = None
        self._pending_dictation = False
        self._pending_ptt_mode = False
        self._pending_ptt_holding = False
        self._companion_proc: asyncio.subprocess.Process | None = None
        self._preferences_proc: asyncio.subprocess.Process | None = None
        self._last_companion_launch_at: float = 0.0
        self._file_manager: Any | None = None
        try:
            from ubuntu_gemini_app.tools.files import ScopedFileManager

            self._file_manager = ScopedFileManager(allowed_dirs=settings.allowed_dir_paths)
        except ImportError:
            self._file_manager = None
        self._reminder_store = ReminderStore(settings.reminders_path)
        self._location_provider = LocationProvider(settings)
        self._proactive = ProactiveAnnouncementManager(
            settings,
            get_audio=lambda: self._audio,
            get_active_session=lambda: self._active_session,
            reminder_store=self._reminder_store,
        )
        self._registry = build_default_registry(
            settings,
            chrome_bridge=self._chrome_bridge,
            memory_store=self._memory_store,
            transcript_store=self._transcript_store,
            vision_backend=self._vision_backend,
            frame_sender=self._send_live_frame,
            screen_share_controller=_SessionScreenShareProxy(lambda: self._active_session),
            on_timer_done=lambda label: self._proactive.announce(
                "Timer Complete", f"Your timer {label} is done."
            ),
            reminder_store=self._reminder_store,
            audit_logger=self._audit_logger,
            file_manager=self._file_manager,
            location_provider=self._location_provider,
            on_settings_updated=self._apply_preference_updates,
            get_active_session=lambda: self._active_session,
        )
        self._routine_manager = RoutineManager(settings.mcp_config_path, self._registry)
        self._mcp_bridge = None

    def _status_extra(self) -> dict[str, Any]:
        summary = self._usage_tracker.get_summary(days=1, recent_limit=1)
        return {
            "usage_today": summary.get("today", {}),
            "activation_mode": self.settings.activation_mode,
            "ptt_holding": bool(
                (self._active_session is not None and self._active_session.is_ptt_holding)
                or self._pending_ptt_holding
            ),
        }

    def _mcp_servers_summary(self) -> list[dict[str, Any]]:
        try:
            from ubuntu_gemini_app.tools.native.mcp_bridge import load_mcp_server_configs

            configs = load_mcp_server_configs(self.settings.mcp_config_path)
            return [
                {
                    "name": cfg.name,
                    "command": cfg.command,
                    "args": list(cfg.args),
                    "risk_tier": cfg.default_risk_tier.value,
                }
                for cfg in configs
            ]
        except Exception as exc:
            logger.warning("Failed reading MCP server configs: %s", exc)
            return []

    def _apply_preference_updates(
        self, updates: dict[str, Any], apply_now: bool = False
    ) -> dict[str, Any]:
        """Validate, persist to preferences.toml, and live-apply preference updates."""
        prev_restart_vals = {
            k: getattr(self.settings, k) for k in RESTART_REQUIRED_KEYS
        }
        saved = save_preferences(self.settings.preferences_path, updates)

        for key in updates:
            if key in saved:
                setattr(self.settings, key, saved[key])

        # Live-apply to active daemon components
        self._registry.safety_gate.ttl_seconds = self.settings.confirmation_ttl_seconds
        if self._file_manager is not None and "allowed_dirs" in updates:
            self._file_manager.allowed_dirs = list(self.settings.allowed_dir_paths)
        if self._wake_detector is not None and "wake_word_threshold" in updates:
            self._wake_detector.threshold = self.settings.wake_word_threshold
        if "location_mode" in updates or "user_location" in updates:
            self._location_provider.invalidate_cache()
            if (
                self.settings.location_mode == "auto"
                and not (self.settings.user_location or "").strip()
            ):
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(self._warm_location_cache())
        if self._active_session is not None:
            if "echo_protection" in updates:
                self._active_session.set_echo_protection(self.settings.echo_protection)
            if apply_now and (
                "gemini_live_voice" in updates or "gemini_thinking_level" in updates
            ):
                self._active_session.request_reconnect(after_turn=True)

        restart_required = sorted(
            k
            for k in RESTART_REQUIRED_KEYS
            if k in updates and prev_restart_vals.get(k) != getattr(self.settings, k)
        )
        return {
            "ok": True,
            "settings": get_sanitized_settings(self.settings),
            "restart_required": restart_required,
        }

    async def _warm_location_cache(self) -> None:
        """Warm up auto-detected location in the background so wake-ups stay instant."""
        if self.settings.location_mode == "off":
            return
        try:
            res = await self._location_provider.aget_location(refresh=False)
            loc = res.get("location") or {}
            if loc:
                logger.info(
                    "Location ready: %s (source=%s, mode=%s)",
                    loc.get("formatted", "unknown"),
                    loc.get("source", "unknown"),
                    self.settings.location_mode,
                )
        except Exception as exc:
            logger.debug("Background location warmup failed: %s", exc)

    async def _launch_preferences_window(self) -> dict[str, Any]:
        """Launch or focus the standalone GTK4 + Libadwaita Preferences Window subprocess."""
        if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
            return {"ok": False, "error": "No Wayland/X11 display available."}
        system_python = shutil.which("python3", path="/usr/bin")
        if not system_python:
            return {"ok": False, "error": "System /usr/bin/python3 not found."}
        script = Path(__file__).resolve().parent / "ui" / "preferences_window.py"
        try:
            proc = await asyncio.create_subprocess_exec(
                system_python,
                str(script),
                str(self.settings.ipc_socket_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if self._preferences_proc is None or self._preferences_proc.returncode is not None:
                self._preferences_proc = proc
            return {"ok": True, "action": "opened_preferences", "pid": proc.pid}
        except Exception as exc:
            logger.warning("Failed launching preferences window: %s", exc)
            return {"ok": False, "error": str(exc)}

    async def _send_live_frame(self, jpeg_bytes: bytes) -> bool:
        if self._active_session is None:
            return False
        return await self._active_session.send_image_frame(jpeg_bytes)

    def _make_capture_fn(self, source: str) -> Callable[[], Awaitable[bytes]]:
        src = source if source in ("desktop", "browser_tab") else "desktop"

        async def _capture() -> bytes:
            if src == "browser_tab":
                jpeg_bytes, _meta = await self._vision_backend.capture_browser_tab()
                return jpeg_bytes
            jpeg_bytes, _meta = await asyncio.to_thread(
                self._vision_backend.capture_desktop_screen
            )
            return jpeg_bytes

        return _capture

    async def _launch_companion_window(self) -> dict[str, Any]:
        """Launch or focus the standalone GTK4 + Libadwaita Companion Window subprocess."""
        if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
            return {"ok": False, "error": "No Wayland/X11 display available."}
        system_python = shutil.which("python3", path="/usr/bin")
        if not system_python:
            return {"ok": False, "error": "System /usr/bin/python3 not found."}
        script = Path(__file__).resolve().parent / "ui" / "companion_window.py"
        try:
            proc = await asyncio.create_subprocess_exec(
                system_python,
                str(script),
                str(self.settings.ipc_socket_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._last_companion_launch_at = time.monotonic()
            if self._companion_proc is None or self._companion_proc.returncode is not None:
                self._companion_proc = proc
            return {"ok": True, "action": "opened_companion", "pid": proc.pid}
        except Exception as exc:
            logger.warning("Failed launching companion window: %s", exc)
            return {"ok": False, "error": str(exc)}

    def _on_status(self, event: StatusEvent) -> None:
        logger.info("[%s] %s", event.state.value, event.detail)
        self._ipc.publish_status(event)
        if (
            event.state == AgentState.CONFIRMING
            and self.settings.auto_show_confirm_card
            and self.settings.enable_ui
        ):
            now = time.monotonic()
            if now - self._last_companion_launch_at >= 2.0:
                self._last_companion_launch_at = now
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(self._launch_companion_window())

    async def _handle_ipc_command(self, cmd: str, payload: dict[str, Any]) -> dict[str, Any]:
        if cmd == "trigger":
            if self._active_dictation is not None:
                self._active_dictation.stop()
            if self._active_session is not None:
                await self._active_session.interrupt_speaking()
                return {"ok": True, "action": "interrupted"}
            self._pending_ptt_mode = False
            self._pending_ptt_holding = False
            self._wake_event.set()
            return {"ok": True, "action": "triggered"}
        if cmd == "ptt_press":
            if self._active_dictation is not None:
                self._active_dictation.stop()
            if self._active_session is not None:
                if self._active_session.manual_vad:
                    await self._active_session.ptt_press()
                    return {"ok": True, "action": "ptt_recording", "holding": True}
                await self._active_session.interrupt_speaking()
                return {"ok": True, "action": "interrupted", "holding": False}
            self._pending_ptt_mode = True
            self._pending_ptt_holding = True
            self._wake_event.set()
            return {"ok": True, "action": "ptt_starting", "holding": True}
        if cmd == "ptt_release":
            if self._active_session is not None and self._active_session.manual_vad:
                released = await self._active_session.ptt_release()
                return {
                    "ok": True,
                    "action": "ptt_released" if released else "ptt_idle",
                    "holding": False,
                }
            if self._pending_ptt_holding:
                self._pending_ptt_holding = False
                return {"ok": True, "action": "ptt_released", "holding": False}
            return {"ok": True, "action": "idle", "holding": False}
        if cmd == "ptt_toggle":
            currently_holding = (
                self._active_session is not None
                and self._active_session.manual_vad
                and self._active_session.is_ptt_holding
            ) or self._pending_ptt_holding
            if currently_holding:
                return await self._handle_ipc_command("ptt_release", payload)
            return await self._handle_ipc_command("ptt_press", payload)
        if cmd == "get_settings":
            return {
                "ok": True,
                "settings": get_sanitized_settings(self.settings),
                "curated_voices": list(CURATED_VOICES),
                "mcp_servers": self._mcp_servers_summary(),
                "mcp_config_path": str(self.settings.mcp_config_path),
                "preferences_path": str(self.settings.preferences_path),
            }
        if cmd == "update_settings":
            updates = payload.get("updates")
            if not isinstance(updates, dict):
                return {"ok": False, "error": "'updates' must be a JSON object."}
            apply_now = bool(payload.get("apply_now", False))
            try:
                return self._apply_preference_updates(updates, apply_now=apply_now)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
        if cmd == "open_preferences":
            return await self._launch_preferences_window()
        if cmd == "get_location":
            refresh = bool(payload.get("refresh", False))
            res = await self._location_provider.aget_location(refresh=refresh)
            return {"ok": True, **res}
        if cmd == "get_audit_log":
            limit = max(1, min(500, int(payload.get("limit") or 50)))
            tool_name = payload.get("tool_name")
            risk_tier = payload.get("risk_tier")
            outcome = payload.get("outcome")
            entries = self._audit_logger.query(
                limit=limit,
                tool_name=str(tool_name) if tool_name else None,
                risk_tier=str(risk_tier) if risk_tier else None,
                outcome=str(outcome) if outcome else None,
            )
            return {"ok": True, "count": len(entries), "entries": entries}
        if cmd == "get_usage":
            days = max(1, min(365, int(payload.get("days") or 30)))
            summary = self._usage_tracker.get_summary(days=days)
            return {"ok": True, **summary}
        if cmd == "trigger_continue":
            raw_sid = payload.get("session_id")
            sid = str(raw_sid).strip() if raw_sid else None
            if self._active_dictation is not None:
                self._active_dictation.stop()
            if self._active_session is not None:
                return {"ok": True, "action": "already_active"}
            self._pending_continue_mode = True
            self._pending_continue_session_id = sid
            self._wake_event.set()
            return {"ok": True, "action": "continuing", "session_id": sid}
        if cmd == "confirm_pending":
            token = payload.get("token")
            if not token:
                pending = self._registry.safety_gate.list_pending()
                token = pending[-1].token if pending else None
            if not token:
                return {"ok": False, "error": "No pending action to confirm."}
            result = await self._registry.safety_gate.confirm(str(token))
            remaining = self._registry.safety_gate.list_pending()
            is_muted = bool(self._audio.muted if self._audio else False)
            if remaining:
                self._on_status(
                    StatusEvent(
                        state=AgentState.CONFIRMING,
                        detail=remaining[-1].summary,
                        pending_token=remaining[-1].token,
                        pending_summary=remaining[-1].summary,
                        muted=is_muted,
                    )
                )
            else:
                next_state = (
                    AgentState.LISTENING if self._active_session is not None else AgentState.IDLE
                )
                detail = (
                    f"Approved: {result.get('summary', '')}"
                    if result.get("status") == "executed"
                    else str(result.get("error", "Standing by"))
                )
                self._on_status(StatusEvent(state=next_state, detail=detail, muted=is_muted))
            if self._active_session is not None and result.get("status") == "executed":
                res_detail = json.dumps(result.get("result", ""), default=str)[:300]
                await self._active_session.notify_external_confirmation(
                    "approved",
                    str(result.get("summary", "")),
                    detail=res_detail,
                )
            return {"ok": result.get("status") == "executed", **result}
        if cmd == "cancel_pending":
            raw_token = payload.get("token")
            result = self._registry.safety_gate.cancel(str(raw_token) if raw_token else None)
            remaining = self._registry.safety_gate.list_pending()
            is_muted = bool(self._audio.muted if self._audio else False)
            if remaining:
                self._on_status(
                    StatusEvent(
                        state=AgentState.CONFIRMING,
                        detail=remaining[-1].summary,
                        pending_token=remaining[-1].token,
                        pending_summary=remaining[-1].summary,
                        muted=is_muted,
                    )
                )
            else:
                next_state = (
                    AgentState.LISTENING if self._active_session is not None else AgentState.IDLE
                )
                detail = (
                    f"Cancelled: {result.get('summary', '')}"
                    if result.get("status") == "cancelled"
                    else "Standing by"
                )
                self._on_status(StatusEvent(state=next_state, detail=detail, muted=is_muted))
            if self._active_session is not None and result.get("status") == "cancelled":
                await self._active_session.notify_external_confirmation(
                    "cancelled",
                    str(result.get("summary", "")),
                )
            return {"ok": result.get("status") in ("cancelled", "noop"), **result}
        if cmd == "get_history":
            limit = max(1, min(100, int(payload.get("limit") or 15)))
            session_id = payload.get("session_id")
            if session_id:
                turns = self._transcript_store.get_session_turns(str(session_id), limit=limit)
                return {"ok": True, "session_id": str(session_id), "turns": turns}
            sessions = self._transcript_store.list_sessions(limit=limit)
            return {"ok": True, "sessions": sessions}
        if cmd == "open_companion":
            return await self._launch_companion_window()
        if cmd == "start_dictation":
            if self._active_dictation is not None:
                return {"ok": True, "action": "already_dictating", "dictating": True}
            if self._active_session is not None:
                self._active_session.request_stop()
            self._pending_dictation = True
            self._wake_event.set()
            return {"ok": True, "action": "starting_dictation", "dictating": True}
        if cmd == "stop_dictation":
            if self._active_dictation is not None:
                self._active_dictation.stop()
                return {"ok": True, "action": "stopping_dictation", "dictating": False}
            self._pending_dictation = False
            return {"ok": True, "action": "idle", "dictating": False}
        if cmd == "toggle_dictation":
            if self._active_dictation is not None:
                self._active_dictation.stop()
                return {"ok": True, "action": "stopping_dictation", "dictating": False}
            if self._active_session is not None:
                self._active_session.request_stop()
            self._pending_dictation = True
            self._wake_event.set()
            return {"ok": True, "action": "starting_dictation", "dictating": True}
        if cmd == "interrupt":
            if self._active_session is not None:
                await self._active_session.interrupt_speaking()
                return {"ok": True, "action": "interrupted"}
            return {"ok": True, "action": "idle"}
        if cmd == "stop":
            if self._active_dictation is not None:
                self._active_dictation.stop()
            if self._active_session is not None:
                self._active_session.request_stop()
            return {"ok": True, "action": "stopped_session"}
        if cmd == "mute":
            if self._audio is not None:
                self._audio.set_muted(True)
            self._on_status(StatusEvent(state=AgentState.MUTED, detail="Microphone muted", muted=True))
            return {"ok": True, "muted": True}
        if cmd == "unmute":
            if self._audio is not None:
                self._audio.set_muted(False)
            self._on_status(StatusEvent(state=AgentState.LISTENING, detail="Microphone unmuted", muted=False))
            return {"ok": True, "muted": False}
        if cmd == "toggle_mute":
            new_muted = not (self._audio.muted if self._audio else False)
            if self._audio is not None:
                self._audio.set_muted(new_muted)
            state = AgentState.MUTED if new_muted else (
                AgentState.LISTENING if self._active_session else AgentState.IDLE
            )
            self._on_status(
                StatusEvent(
                    state=state,
                    detail="Microphone muted" if new_muted else "Microphone active",
                    muted=new_muted,
                )
            )
            return {"ok": True, "muted": new_muted}
        if cmd == "chrome_bridge_status":
            return {"ok": True, **self._chrome_bridge.status()}
        if cmd == "chrome_bridge_rpc":
            method = str(payload.get("method") or "").strip()
            params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            timeout = float(payload.get("timeout") or 15.0)
            if not method:
                return {"ok": False, "error": "method is required"}
            try:
                result = await self._chrome_bridge.request(method, params, timeout=timeout)
                return {"ok": True, "result": result}
            except ChromeBridgeNotConnectedError as exc:
                return {"ok": False, "not_connected": True, "error": str(exc)}
            except ChromeBridgeError as exc:
                return {"ok": False, "error": str(exc)}
        if cmd == "capture_screen":
            if not self.settings.enable_vision:
                return {"ok": False, "error": "Vision is disabled (ENABLE_VISION=false)."}
            if self._active_session is not None:
                try:
                    jpeg_bytes, meta = await asyncio.to_thread(
                        self._vision_backend.capture_desktop_screen
                    )
                    sent = await self._active_session.send_image_frame(jpeg_bytes)
                    if not sent:
                        return {"ok": False, "error": "Active session is not connected yet."}
                    return {
                        "ok": True,
                        "action": "captured",
                        "source": meta["source"],
                        "bytes": meta["bytes"],
                    }
                except ScreenCaptureError as exc:
                    return {"ok": False, "error": str(exc)}
            self._pending_initial_capture = True
            self._wake_event.set()
            return {"ok": True, "action": "waking_to_capture"}
        if cmd == "toggle_screen_share":
            if not self.settings.enable_vision:
                return {"ok": False, "error": "Vision is disabled (ENABLE_VISION=false)."}
            enabled = payload.get("enabled")
            source = str(payload.get("source") or "desktop")
            fps = float(payload.get("fps") or self.settings.screen_share_fps)
            if self._active_session is not None:
                should_enable = (
                    (not self._active_session.is_screen_sharing)
                    if enabled is None
                    else bool(enabled)
                )
                if not should_enable:
                    res = await self._active_session.stop_screen_share()
                    return {"ok": True, **res}
                res = await self._active_session.start_screen_share(
                    self._make_capture_fn(source),
                    fps=fps,
                )
                return {"ok": True, "source": source, **res}
            should_enable = True if enabled is None else bool(enabled)
            if should_enable:
                self._pending_screen_share = (source, fps)
                self._wake_event.set()
                return {
                    "ok": True,
                    "screen_sharing": True,
                    "source": source,
                    "action": "waking_for_screen_share",
                }
            self._pending_screen_share = None
            return {"ok": True, "screen_sharing": False}
        if cmd == "shutdown":
            self.request_shutdown()
            return {"ok": True, "action": "shutting_down"}
        return {"ok": False, "error": f"Unknown command: {cmd}"}

    def request_shutdown(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._active_dictation is not None:
            self._active_dictation.stop()
        if self._active_session is not None:
            self._active_session.request_stop()

    async def run(self, *, enable_wake_word: bool = True) -> None:
        self.settings.ensure_api_key()
        await self._ipc.start()
        await self._chrome_bridge.start()
        await self._indicator.start()

        try:
            from ubuntu_gemini_app.tools.native.mcp_bridge import MCPBridgeManager

            self._mcp_bridge = MCPBridgeManager(self.settings.mcp_config_path)
            mcp_tools = await self._mcp_bridge.connect_and_register(self._registry)
            if mcp_tools:
                logger.info("Registered %d MCP tools: %s", len(mcp_tools), ", ".join(mcp_tools))
        except Exception as exc:
            logger.warning("MCP bridge skipped: %s", exc)

        self._audio = AudioIOStream(
            backend=self.settings.audio_backend,
            input_sample_rate=self.settings.input_sample_rate,
            output_sample_rate=self.settings.output_sample_rate,
            frame_ms=self.settings.frame_ms,
        )
        await self._audio.start()

        wake_enabled = enable_wake_word and self.settings.activation_mode != "push_to_talk"
        detector: WakeWordDetector | None = None
        if wake_enabled:
            detector = WakeWordDetector(
                self.settings.wake_word_model,
                threshold=self.settings.wake_word_threshold,
                cooldown_seconds=self.settings.wake_word_cooldown_seconds,
            )
            detector.load()
        self._wake_detector = detector

        if self.settings.activation_mode == "push_to_talk":
            idle_detail = "Push-to-Talk mode — press PTT shortcut"
        elif wake_enabled:
            idle_detail = f"Say '{self.settings.wake_word_model}' or press hotkey"
        else:
            idle_detail = "Waiting for hotkey trigger"

        self._on_status(
            StatusEvent(
                state=AgentState.IDLE,
                detail=idle_detail,
            )
        )

        proactive_task = asyncio.create_task(
            self._proactive.run_background_loops(self._stop_event)
        )
        location_warmup_task = asyncio.create_task(self._warm_location_cache())

        try:
            while not self._stop_event.is_set():
                await self._wait_for_wake(detector)
                if self._stop_event.is_set():
                    break
                self._wake_event.clear()

                if self._pending_dictation:
                    self._pending_dictation = False
                    dictation = DictationSession(
                        self.settings,
                        self._audio,
                        on_status=self._on_status,
                    )
                    self._active_dictation = dictation
                    try:
                        self._audio_env.duck_other_streams(
                            self.settings.auto_duck_media,
                            self.settings.duck_volume_percent,
                        )
                        await dictation.run()
                    except Exception as exc:
                        logger.error("Dictation session ended with error: %s", exc)
                        await asyncio.sleep(0.5)
                    finally:
                        self._audio_env.restore_other_streams()
                        self._active_dictation = None
                        if detector is not None:
                            detector.reset()
                    continue

                effective_echo, echo_reason = self._audio_env.resolve_echo_protection(
                    self.settings.echo_protection,
                    self.settings.auto_detect_headphones,
                )
                logger.info(
                    "Resolved echo protection: %s (%s)", effective_echo, echo_reason
                )

                pending_capture = self._pending_initial_capture
                self._pending_initial_capture = False
                pending_share = self._pending_screen_share
                self._pending_screen_share = None
                continue_mode = self._pending_continue_mode
                continue_sid = self._pending_continue_session_id
                self._pending_continue_mode = False
                self._pending_continue_session_id = None
                ptt_mode = self._pending_ptt_mode
                ptt_holding = self._pending_ptt_holding
                self._pending_ptt_mode = False
                self._pending_ptt_holding = False

                prior_turns: list[dict[str, Any]] | None = None
                if continue_mode:
                    loaded_sid, loaded_turns = self._transcript_store.get_latest_session_turns(
                        max_turns=12,
                        max_chars=4000,
                        session_id=continue_sid,
                    )
                    if loaded_turns:
                        prior_turns = loaded_turns
                        logger.info(
                            "Continuing session %s with %d prior turn(s).",
                            loaded_sid,
                            len(loaded_turns),
                        )

                async def _on_connected(active_sess: GeminiLiveSession) -> None:
                    if pending_capture:
                        try:
                            jpeg_bytes, _meta = await asyncio.to_thread(
                                self._vision_backend.capture_desktop_screen
                            )
                            await active_sess.send_image_frame(jpeg_bytes)
                        except Exception as exc:
                            logger.warning("Pending initial screen capture failed: %s", exc)
                    if pending_share is not None:
                        share_src, share_fps = pending_share
                        await active_sess.start_screen_share(
                            self._make_capture_fn(share_src),
                            fps=share_fps,
                        )

                session = GeminiLiveSession(
                    self.settings,
                    self._registry,
                    self._audio,
                    on_status=self._on_status,
                    memory_store=self._memory_store,
                    transcript_store=self._transcript_store,
                    routine_manager=self._routine_manager,
                    location_provider=self._location_provider,
                    prior_turns=prior_turns,
                    echo_protection_override=effective_echo,
                    manual_vad=ptt_mode,
                    ptt_holding=ptt_holding,
                    usage_tracker=self._usage_tracker,
                )
                self._active_session = session
                try:
                    self._audio_env.duck_other_streams(
                        self.settings.auto_duck_media,
                        self.settings.duck_volume_percent,
                    )
                    await session.run(
                        on_connected=_on_connected if (pending_capture or pending_share) else None
                    )
                except Exception as exc:
                    logger.error("Live session ended with error: %s", exc)
                    await asyncio.sleep(1.0)
                finally:
                    self._audio_env.restore_other_streams()
                    self._active_session = None
                    if detector is not None:
                        detector.reset()
                    if (
                        self.settings.location_mode == "auto"
                        and not (self.settings.user_location or "").strip()
                        and not self._location_provider.is_cache_fresh()
                    ):
                        location_warmup_task = asyncio.create_task(self._warm_location_cache())
        finally:
            proactive_task.cancel()
            location_warmup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await proactive_task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await location_warmup_task
            if self._mcp_bridge is not None:
                with contextlib.suppress(Exception):
                    await self._mcp_bridge.close()
            await self._audio.stop()
            await self._indicator.stop()
            await self._chrome_bridge.stop()
            await self._ipc.stop()

    async def _wait_for_wake(self, detector: WakeWordDetector | None) -> None:
        """Listen locally at zero API cost until wake word or IPC trigger fires."""
        if (
            detector is None
            or self._audio is None
            or self.settings.activation_mode == "push_to_talk"
        ):
            await self._wake_event.wait()
            return

        async def scan_mic() -> None:
            assert self._audio is not None
            async for frame in self._audio.read_frames():
                if self._stop_event.is_set() or self._wake_event.is_set():
                    return
                detection = detector.process_frame(frame)
                if detection is not None:
                    logger.info(
                        "Wake word detected: %s (score=%.2f)",
                        detection.model_name,
                        detection.score,
                    )
                    self._wake_event.set()
                    return

        mic_task = asyncio.create_task(scan_mic())
        wake_task = asyncio.create_task(self._wake_event.wait())
        stop_task = asyncio.create_task(self._stop_event.wait())
        try:
            await asyncio.wait(
                [mic_task, wake_task, stop_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (mic_task, wake_task, stop_task):
                if not t.done():
                    t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t


def _cmd_check(settings: Settings) -> int:
    print("=== Ubuntu Gemini Voice Agent Environment Check ===")
    try:
        settings.ensure_api_key()
        print("[OK] GEMINI_API_KEY configured")
    except RuntimeError as exc:
        print(f"[MISSING] {exc}")

    aec = check_pipewire_aec()
    print(f"[{'OK' if aec.aec_active else 'INFO'}] PipeWire AEC: {aec.recommendation}")

    audio_env = AudioEnvironmentController()
    hp_detected, hp_reason = audio_env.detect_headphones()
    eff_echo, echo_reason = audio_env.resolve_echo_protection(
        settings.echo_protection,
        settings.auto_detect_headphones,
    )
    print(
        f"[{'OK' if hp_detected else 'INFO'}] Headphones: "
        f"{'detected' if hp_detected else 'not detected'} ({hp_reason})"
    )
    print(
        f"[INFO] Effective echo protection: {eff_echo} "
        f"(configured={settings.echo_protection}, auto_detect={settings.auto_detect_headphones}; {echo_reason})"
    )
    print(
        f"[INFO] Media auto-ducking: mode={settings.auto_duck_media}, "
        f"duck_volume={settings.duck_volume_percent}%"
    )
    print(
        f"[INFO] Live model: {settings.gemini_live_model} "
        f"(voice={settings.gemini_live_voice}, thinking={settings.gemini_thinking_level})"
    )
    print(f"[INFO] Google Search grounding: {'enabled' if settings.enable_google_search else 'disabled'}")
    loc_provider = LocationProvider(settings)
    loc_res = loc_provider.get_location(refresh=False)
    loc_info = loc_res.get("location") or {}
    if loc_res.get("status") == "ok" and loc_info:
        print(
            f"[OK] Location: {loc_info.get('formatted', 'unknown')} "
            f"(mode={settings.location_mode}, source={loc_info.get('source', 'unknown')}, "
            f"tz={loc_info.get('timezone') or 'unknown'})"
        )
    else:
        print(
            f"[INFO] Location: mode={settings.location_mode} "
            f"({loc_res.get('message') or loc_res.get('status', 'unavailable')})"
        )
    print(
        f"[INFO] Activation mode: {settings.activation_mode} "
        f"(wake_word={settings.wake_word_model}, threshold={settings.wake_word_threshold})"
    )
    print(f"[INFO] Preferences file: {settings.preferences_path}")
    print(f"[INFO] IPC socket: {settings.ipc_socket_path}")
    print(f"[INFO] Chrome bridge socket: {settings.chrome_bridge_socket_path} (backend={settings.browser_backend})")
    manifests = find_installed_manifests()
    bridge_proxy = IPCChromeBridgeProxy(settings.ipc_socket_path)
    bridge_status = bridge_proxy.status()
    print(
        f"[{'OK' if bridge_status.get('connected') else 'INFO'}] Chrome Extension Bridge: "
        f"manifest_installed={bool(manifests)}, connected={bool(bridge_status.get('connected'))}"
    )

    vision_backend = ScreenCaptureBackend(
        chrome_bridge=bridge_proxy,
        max_width=settings.vision_max_width,
    )
    vision_info = vision_backend.readiness()
    print(
        f"[{'OK' if (settings.enable_vision and vision_info['desktop_ready']) else 'INFO'}] Vision: "
        f"enabled={settings.enable_vision}, desktop_backends={vision_info['desktop_backends']}, "
        f"chrome_tab_ready={vision_info['chrome_bridge_connected']}, "
        f"max_width={settings.vision_max_width}px, proactive_video={settings.enable_proactive_video}"
    )

    mem_store = MemoryStore(settings.memory_db_path)
    print(f"[OK] Personal memory: {mem_store.count()} saved item(s) at {settings.memory_db_path}")

    hist_store = TranscriptStore(
        settings.history_db_path, max_sessions=settings.history_max_sessions
    )
    print(
        f"[OK] Transcript history: {hist_store.count_sessions()} session(s) "
        f"(max={settings.history_max_sessions}) at {settings.history_db_path}"
    )
    audit_logger = AuditLogger(settings.audit_db_path)
    audit_count = len(audit_logger.query(limit=500))
    print(f"[OK] Tool audit log: {audit_count} recent entry(ies) at {settings.audit_db_path}")
    usage_tracker = UsageTracker(settings.usage_db_path)
    usage_summary = usage_tracker.get_summary(days=30, recent_limit=1)
    print(
        f"[OK] Usage meter: {format_usage_today_label(usage_summary['today'])} "
        f"(30d: {usage_summary['period']['minutes']:.1f} min · "
        f"{format_token_count(usage_summary['period']['total_tokens'])} tok) at {settings.usage_db_path}"
    )
    print(
        f"[INFO] Voice dictation: model={settings.dictation_model}, mode={settings.dictation_mode}, "
        f"delivery={settings.dictation_delivery}, wl-copy={bool(shutil.which('wl-copy'))}, "
        f"ydotool={bool(shutil.which('ydotool'))}, wtype={bool(shutil.which('wtype'))}"
    )

    print(f"[INFO] Allowed file dirs: {[str(p) for p in settings.allowed_dir_paths]}")
    try:
        from ubuntu_gemini_app.tools.windows import WindowManagerController

        win_info = WindowManagerController().get_workspace_info()
        win_backend = win_info.get("backend", "none")
        print(
            f"[{'OK' if win_backend != 'none' else 'INFO'}] Window control: "
            f"backend={win_backend}, session={win_info.get('session_type')}, "
            f"workspaces={win_info.get('num_workspaces')} "
            f"(run 'ubuntu-gemini-app setup-window-control' if backend=none)"
        )
    except ImportError:
        pass
    reg = build_default_registry(
        settings,
        memory_store=mem_store,
        transcript_store=hist_store,
        vision_backend=vision_backend,
    )
    routine_mgr = RoutineManager(settings.mcp_config_path, reg)
    routines = routine_mgr.load_routines()
    rem_store = ReminderStore(settings.reminders_path)
    pending_rems = rem_store.list_pending()
    print(
        f"[OK] Voice routines: {len(routines)} available ({', '.join(sorted(routines.keys()))}) "
        f"[config={settings.mcp_config_path}]"
    )
    print(
        f"[OK] Proactive alerts & reminders: {len(pending_rems)} pending at {settings.reminders_path} "
        f"(spoken={settings.proactive_spoken_alerts}, respect_dnd={settings.proactive_respect_dnd}, "
        f"calendar_alerts={settings.proactive_calendar_alerts}, lead={settings.calendar_alert_lead_minutes}m)"
    )
    print(f"[OK] Registered tools ({len(reg.list_names())}): {', '.join(reg.list_names())}")
    try:
        from ubuntu_gemini_app.tools.workspace import WorkspaceAuthManager

        ws_status = WorkspaceAuthManager(settings).status()
        print(
            f"[{'OK' if ws_status['token_present'] else 'INFO'}] Google Workspace OAuth: "
            f"client_json={ws_status['client_json_exists']}, signed_in={ws_status['token_present']}"
        )
    except ImportError:
        pass
    return 0


def _cmd_auth_google(settings: Settings) -> int:
    from ubuntu_gemini_app.tools.workspace import WorkspaceAuthError, WorkspaceAuthManager

    mgr = WorkspaceAuthManager(settings)
    try:
        _creds, backend = mgr.authenticate_interactive()
        print(f"Google Workspace OAuth succeeded! Refresh token stored via: {backend}")
        return 0
    except WorkspaceAuthError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_setup_aec() -> int:
    path = configure_pipewire_aec()
    print(f"Wrote PipeWire AEC configuration to: {path}")
    print("Restart PipeWire to activate it:")
    print("  systemctl --user restart pipewire pipewire-pulse")
    return 0


def _cmd_install_chrome_bridge(extension_id: str | None = None) -> int:
    project_dir = Path(__file__).resolve().parents[2]
    manifest_json = project_dir / "chrome-extension" / "manifest.json"
    resolved_id = (extension_id or "").strip()
    if not resolved_id:
        resolved_id = (
            get_extension_id_from_manifest(manifest_json)
            if manifest_json.is_file()
            else DEFAULT_EXTENSION_ID
        )

    bin_dir = Path.home() / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    host_wrapper = bin_dir / "ubuntu-gemini-chrome-host"
    native_script = Path(__file__).resolve().parent / "tools" / "chrome_native_host.py"
    python_bin = shutil.which("python3", path="/usr/bin") or sys.executable
    host_wrapper.write_text(
        f"#!/usr/bin/env bash\nexec {python_bin!s} \"{native_script}\" \"$@\"\n",
        encoding="utf-8",
    )
    os.chmod(host_wrapper, 0o755)

    written = install_native_messaging_manifests(
        host_executable=host_wrapper,
        extension_ids=[resolved_id],
    )
    print(f"Installed Chrome Native Messaging host wrapper: {host_wrapper}")
    for path in written:
        print(f"Installed Native Messaging manifest:          {path}")
    print(f"Allowed Chrome extension ID:                  {resolved_id}")
    print("")
    print("Next steps in Google Chrome:")
    print("  1. Open chrome://extensions and enable Developer mode.")
    print("  2. Click 'Load unpacked' and select:")
    print(f"     {project_dir / 'chrome-extension'}")
    print("  3. Verify the extension badge turns green ('ON') or run: ubuntu-gemini-app browser-status")
    return 0


def _cmd_browser_status(settings: Settings, list_tabs: bool = False) -> int:
    manifests = [str(p) for p in find_installed_manifests()]
    proxy = IPCChromeBridgeProxy(settings.ipc_socket_path)
    status = proxy.status()
    out: dict[str, Any] = {
        "browser_backend": settings.browser_backend,
        "manifests": manifests,
        "bridge": status,
    }
    if list_tabs and status.get("connected"):
        try:
            out["tabs_result"] = asyncio.run(proxy.request("list_tabs", {}, timeout=10.0))
        except Exception as exc:
            out["tabs_error"] = str(exc)
    print(json.dumps(out, indent=2))
    return 0 if status.get("connected") else 1


def _cmd_setup_hotkey() -> int:
    project_dir = Path(__file__).resolve().parents[2]
    print("To bind GNOME global keyboard shortcuts:")
    print("  1. Open Settings -> Keyboard -> View and Customize Shortcuts -> Custom Shortcuts")
    print("  2. Voice Assistant (e.g. Super+G or Super+Space):")
    print(f"     uv run --project {project_dir} ubuntu-gemini-app trigger")
    print("  3. Push-to-Talk Toggle (e.g. Super+Shift+Space):")
    print(f"     uv run --project {project_dir} ubuntu-gemini-app ptt toggle")
    print("  4. Voice Dictation / Polish & Paste (e.g. Super+Shift+D):")
    print(f"     uv run --project {project_dir} ubuntu-gemini-app dictate")
    print("  5. Continue Last Chat (optional):")
    print(f"     uv run --project {project_dir} ubuntu-gemini-app continue")
    return 0


def _cmd_setup_window_control() -> int:
    from ubuntu_gemini_app.tools.windows import WindowManagerController

    ctrl = WindowManagerController()
    info = ctrl.get_workspace_info()
    backend = info.get("backend", "none")
    session_type = info.get("session_type", "unknown")

    print("=== Ubuntu GNOME Window & Workspace Control Setup ===")
    print(f"Session type:       {session_type}")
    print(f"Active backend:     {backend}")
    print(f"Num workspaces:     {info.get('num_workspaces')}")
    print(f"Dynamic workspaces: {info.get('dynamic_workspaces')}")
    print("")
    if backend == "gnome_window_calls":
        print("[OK] 'Window Calls' D-Bus interface (org.gnome.Shell.Extensions.Windows) is active!")
        print("     Full Wayland window listing, focusing, minimizing, and workspace controls are ready.")
        return 0
    if backend == "wmctrl":
        print("[OK] X11 wmctrl backend is active and ready.")
        return 0

    print("[INFO] 'org.gnome.Shell.Extensions.Windows' is not currently active.")
    print("On Ubuntu GNOME Wayland, native window enumeration/focusing requires the lightweight")
    print("'Window Calls' GNOME Shell extension (window-calls@domandoman.xyz):")
    print("")
    print("  1. Install 'Extension Manager' (or visit extensions.gnome.org):")
    print("       sudo apt install gnome-shell-extension-manager")
    print("     Or open: https://extensions.gnome.org/extension/4724/window-calls/")
    print("  2. Search for 'Window Calls' by domandoman and click Install.")
    print("  3. Enable the extension:")
    print("       gnome-extensions enable window-calls@domandoman.xyz")
    print("  4. Verify D-Bus activation:")
    print("       ubuntu-gemini-app setup-window-control")
    print("")
    print("Note: If you are on an X11 session instead of Wayland, you can alternatively install wmctrl:")
    print("       sudo apt install wmctrl")
    return 0


def _cmd_history(settings: Settings, args: argparse.Namespace) -> int:
    store = TranscriptStore(
        settings.history_db_path,
        max_sessions=settings.history_max_sessions,
    )
    if getattr(args, "clear", False):
        removed = store.clear()
        print(f"Cleared {removed} transcript session(s).")
        return 0

    session_id = getattr(args, "session", None)
    limit = max(1, int(getattr(args, "limit", 10) or 10))
    if session_id:
        turns = store.get_session_turns(str(session_id), limit=max(50, limit))
        if not turns:
            print(f"No turns found for session '{session_id}'.")
            return 1
        print(f"=== Transcript Session {session_id} ===")
        for turn in turns:
            ts = datetime.fromtimestamp(turn["created_at"]).strftime("%H:%M:%S")
            role = turn["role"].upper()
            if turn["role"] == "tool" and turn.get("tool_name"):
                print(f"[{ts}] TOOL({turn['tool_name']}): {turn['text']}")
            else:
                print(f"[{ts}] {role}: {turn['text']}")
        return 0

    sessions = store.list_sessions(limit=limit)
    if not sessions:
        print("No transcript sessions saved.")
        return 0
    for sess in sessions:
        ts = datetime.fromtimestamp(sess["started_at"]).strftime("%Y-%m-%d %H:%M")
        summary = sess["summary"] or "Voice session"
        print(f"{sess['id']}  [{ts}]  ({sess['turn_count']} turns)  {summary}")
    return 0


def _cmd_memory(settings: Settings, args: argparse.Namespace) -> int:
    store = MemoryStore(settings.memory_db_path)
    action = getattr(args, "memory_action", None) or "list"
    if action == "list":
        category = getattr(args, "category", None)
        items = store.recall(category=category, limit=100)
        if not items:
            print("No memories saved.")
            return 0
        for item in items:
            print(f"[{item['category']}] {item['key']}: {item['value']}")
        return 0
    if action == "add":
        rec = store.remember(
            key=args.key,
            value=args.value,
            category=getattr(args, "category", "general") or "general",
        )
        print(f"Saved [{rec['category']}] {rec['key']}: {rec['value']}")
        return 0
    if action == "delete":
        deleted = store.forget(args.key)
        if deleted:
            print(f"Deleted memory '{args.key.strip().lower()}'.")
            return 0
        print(f"Memory '{args.key}' not found.", file=sys.stderr)
        return 1
    if action == "clear":
        removed = store.clear()
        print(f"Cleared {removed} memory item(s).")
        return 0
    print(f"Unknown memory subcommand: {action}", file=sys.stderr)
    return 2


def _cmd_routines(settings: Settings, args: argparse.Namespace) -> int:
    reg = build_default_registry(settings)
    manager = RoutineManager(settings.mcp_config_path, reg)
    action = getattr(args, "routines_action", None) or "list"
    if action == "list":
        routines = manager.load_routines()
        for slug in sorted(routines.keys()):
            r = routines[slug]
            origin = "built-in" if r.builtin else "custom"
            triggers = ", ".join(r.triggers)
            print(
                f"{r.slug}  [{origin}]  {r.name} ({len(r.steps)} steps)"
                + (f"  triggers: {triggers}" if triggers else "")
            )
            if r.description:
                print(f"    {r.description}")
        return 0
    if action == "run":
        result = asyncio.run(manager.run_routine(args.slug))
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("status") == "ok" else 1
    print(f"Unknown routines subcommand: {action}", file=sys.stderr)
    return 2


def _cmd_reminders(settings: Settings, args: argparse.Namespace) -> int:
    store = ReminderStore(settings.reminders_path)
    plugin = RemindersPlugin(store)
    action = getattr(args, "reminders_action", None) or "list"
    if action == "list":
        res = plugin.list_reminders()
        items = res.get("reminders", [])
        if not items:
            print("No pending reminders.")
            return 0
        for item in items:
            due_str = datetime.fromtimestamp(item["due_at"]).strftime("%Y-%m-%d %H:%M:%S")
            print(f"{item['id']}  [{due_str}]  {item['message']}")
        return 0
    if action == "add":
        res = plugin.set_reminder(
            message=args.message,
            in_minutes=getattr(args, "in_minutes", None),
            at_iso=getattr(args, "at_iso", None),
        )
        if res.get("status") == "ok":
            due_str = datetime.fromtimestamp(res["due_at"]).strftime("%Y-%m-%d %H:%M:%S")
            print(f"Scheduled {res['reminder_id']} for {due_str}: {res['message']}")
            return 0
        print(res.get("error", "Failed to schedule reminder."), file=sys.stderr)
        return 1
    if action == "cancel":
        res = plugin.cancel_reminder(getattr(args, "id", None))
        if res.get("status") == "cancelled":
            print(f"Cancelled {res['reminder_id']}: {res['message']}")
            return 0
        if res.get("status") == "noop":
            print(res.get("message", "No pending reminders."))
            return 0
        print(res.get("error", "Failed to cancel reminder."), file=sys.stderr)
        return 1
    print(f"Unknown reminders subcommand: {action}", file=sys.stderr)
    return 2


def _cmd_ptt(settings: Settings, action: str) -> int:
    ipc_cmd = f"ptt_{action}"
    try:
        resp = send_ipc_command(settings.ipc_socket_path, ipc_cmd)
        print(json.dumps(resp, indent=2))
        return 0 if resp.get("ok") else 1
    except OSError as exc:
        print(f"Daemon is not running at {settings.ipc_socket_path}: {exc}", file=sys.stderr)
        return 1


def _cmd_preferences(settings: Settings) -> int:
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        print("No Wayland/X11 display available for GTK4 Preferences Window.", file=sys.stderr)
        return 1
    system_python = shutil.which("python3", path="/usr/bin")
    if not system_python:
        print("System /usr/bin/python3 (with GTK4 + Libadwaita) not found.", file=sys.stderr)
        return 1
    script = Path(__file__).resolve().parent / "ui" / "preferences_window.py"
    import subprocess

    res = subprocess.run(
        [system_python, str(script), str(settings.ipc_socket_path)],
        check=False,
    )
    return int(res.returncode)


def _cmd_audit(settings: Settings, args: argparse.Namespace) -> int:
    audit_logger = AuditLogger(settings.audit_db_path)
    limit = max(1, int(getattr(args, "limit", 50) or 50))
    tool_name = getattr(args, "tool", None)
    risk_tier = getattr(args, "tier", None)
    outcome = getattr(args, "outcome", None)
    entries = audit_logger.query(
        limit=limit,
        tool_name=tool_name,
        risk_tier=risk_tier,
        outcome=outcome,
    )
    if getattr(args, "json", False):
        print(json.dumps({"count": len(entries), "entries": entries}, indent=2))
        return 0
    if not entries:
        print("No tool audit entries recorded.")
        return 0
    for entry in entries:
        ts = datetime.fromtimestamp(entry["timestamp"]).strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"[{ts}] {entry['tool_name']}  tier={entry['risk_tier']}  "
            f"outcome={entry['outcome']}  ({entry['duration_ms']}ms)  {entry['summary']}"
        )
    return 0


def _cmd_usage(settings: Settings, args: argparse.Namespace) -> int:
    tracker = UsageTracker(settings.usage_db_path)
    days = max(1, int(getattr(args, "days", 30) or 30))
    summary = tracker.get_summary(days=days)
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2))
        return 0

    today = summary["today"]
    period = summary["period"]
    print("=== Gemini Live API Usage Summary ===")
    print(
        f"Today:       {today['sessions']} session(s) · {today['minutes']:.2f} min · "
        f"{today['total_tokens']:,} tokens "
        f"(prompt={today['prompt_tokens']:,}, cached={today['cached_tokens']:,}, "
        f"response={today['response_tokens']:,}, thoughts={today['thought_tokens']:,})"
    )
    print(
        f"Last {days:>2}d:    {period['sessions']} session(s) · {period['minutes']:.2f} min · "
        f"{period['total_tokens']:,} tokens "
        f"(prompt={period['prompt_tokens']:,}, cached={period['cached_tokens']:,}, "
        f"response={period['response_tokens']:,}, thoughts={period['thought_tokens']:,})"
    )
    recent = summary.get("recent_sessions", [])
    if recent:
        print("")
        print("Recent sessions:")
        for sess in recent[:10]:
            ts = datetime.fromtimestamp(sess["started_at"]).strftime("%Y-%m-%d %H:%M")
            print(
                f"  {sess['id']}  [{ts}]  {sess['model']}  "
                f"{sess['duration_seconds']:.1f}s  {sess['total_tokens']:,} tok"
            )
    return 0


def _cmd_location(settings: Settings, args: argparse.Namespace) -> int:
    set_loc = getattr(args, "set", None)
    mode = getattr(args, "mode", None)
    refresh = bool(getattr(args, "refresh", False))
    as_json = bool(getattr(args, "json", False))

    updates: dict[str, Any] = {}
    if set_loc is not None:
        cleaned = str(set_loc).strip()
        if not cleaned:
            print("--set requires a non-empty location string.", file=sys.stderr)
            return 2
        updates["user_location"] = cleaned
        updates["location_mode"] = mode or "manual"
    elif mode is not None:
        updates["location_mode"] = mode
        if mode == "auto":
            updates["user_location"] = ""

    if updates:
        applied_via_ipc = False
        try:
            resp = send_ipc_command(
                settings.ipc_socket_path,
                "update_settings",
                extra={"updates": updates},
            )
            if resp.get("ok"):
                applied_via_ipc = True
        except OSError:
            applied_via_ipc = False

        if not applied_via_ipc:
            try:
                saved = save_preferences(settings.preferences_path, updates)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            for k, v in saved.items():
                setattr(settings, k, v)
        else:
            for k, v in updates.items():
                setattr(settings, k, v)
        refresh = True

    result: dict[str, Any]
    try:
        ipc_resp = send_ipc_command(
            settings.ipc_socket_path,
            "get_location",
            extra={"refresh": refresh},
        )
        if ipc_resp.get("ok"):
            result = {k: v for k, v in ipc_resp.items() if k != "ok"}
        else:
            result = LocationProvider(settings).get_location(refresh=refresh)
    except OSError:
        result = LocationProvider(settings).get_location(refresh=refresh)

    if as_json:
        print(json.dumps(result, indent=2))
        return 0

    status = result.get("status")
    if status == "ok":
        loc = result.get("location") or {}
        print(f"Location: {loc.get('formatted', 'Unknown')}")
        print(f"Mode:     {result.get('location_mode', settings.location_mode)}")
        print(f"Source:   {loc.get('source', 'unknown')}")
        if loc.get("latitude") is not None and loc.get("longitude") is not None:
            acc = loc.get("accuracy_meters")
            acc_str = f" (±{acc:.0f}m)" if isinstance(acc, (int, float)) and acc > 0 else ""
            print(f"Coords:   {loc['latitude']}, {loc['longitude']}{acc_str}")
        if loc.get("timezone"):
            print(f"Timezone: {loc['timezone']}")
        return 0

    print(f"Location status: {status} (mode={result.get('location_mode', settings.location_mode)})")
    if result.get("message"):
        print(result["message"])
    return 0


def cli(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(
        prog="ubuntu-gemini-app",
        description="Hands-free Gemini Live API voice agent for Ubuntu",
    )
    sub = parser.add_subparsers(dest="command", required=False)

    run_p = sub.add_parser("run", help="Start the always-listening voice agent daemon")
    run_p.add_argument("--no-wake-word", action="store_true", help="Trigger only via hotkey/IPC")
    run_p.add_argument("--no-ui", action="store_true", help="Disable GTK4 floating pill")

    sub.add_parser("trigger", help="Wake the daemon (or interrupt Gemini if currently speaking)")
    ptt_p = sub.add_parser(
        "ptt",
        help="Push-to-Talk manual speech control (press, release, or toggle)",
    )
    ptt_p.add_argument(
        "ptt_action",
        choices=["press", "release", "toggle"],
        help="Push-to-Talk action: press (start recording), release (send activity_end), or toggle",
    )
    sub.add_parser("preferences", help="Open the GTK4/Libadwaita Preferences Window")
    audit_p = sub.add_parser("audit", help="Inspect the structured tool invocation audit log")
    audit_p.add_argument("--limit", type=int, default=50, help="Maximum entries to show (default 50)")
    audit_p.add_argument("--tool", default=None, help="Filter by exact tool name")
    audit_p.add_argument("--tier", default=None, help="Filter by risk tier (READ, SAFE_MUTATE, CONFIRM_REQUIRED)")
    audit_p.add_argument("--outcome", default=None, help="Filter by outcome (ok, error, confirmation_required, confirmed, cancelled)")
    audit_p.add_argument("--json", action="store_true", help="Output audit entries as JSON")
    usage_p = sub.add_parser("usage", help="Show Gemini Live session duration and token usage summary")
    usage_p.add_argument("--days", type=int, default=30, help="Rolling summary window in days (default 30)")
    usage_p.add_argument("--json", action="store_true", help="Output usage summary as JSON")
    loc_p = sub.add_parser("location", help="Inspect or configure location awareness (auto, manual, off)")
    loc_p.add_argument("--refresh", action="store_true", help="Force live location re-detection")
    loc_p.add_argument("--set", default=None, help="Set a manual location (e.g. 'Chicago, IL')")
    loc_p.add_argument(
        "--mode",
        choices=["auto", "manual", "off"],
        default=None,
        help="Switch location mode (auto, manual, or off)",
    )
    loc_p.add_argument("--json", action="store_true", help="Output location info as JSON")
    cont_p = sub.add_parser("continue", help="Wake the daemon and continue the last conversation")
    cont_p.add_argument("--session", default=None, help="Optional specific session ID to continue")
    sub.add_parser(
        "dictate",
        help="Toggle Voice Dictation ('Polish & Paste') on the daemon, or run one-shot dictation",
    )
    hist_p = sub.add_parser("history", help="Inspect or clear saved conversation transcripts")
    hist_p.add_argument("--limit", type=int, default=10, help="Number of sessions to display")
    hist_p.add_argument("--session", default=None, help="Show turns for a specific session ID")
    hist_p.add_argument("--clear", action="store_true", help="Delete all saved transcript history")
    sub.add_parser("interrupt", help="Immediately interrupt Gemini mid-sentence and listen")
    sub.add_parser("launch", help="Wake the daemon if running, or start its systemd user service")
    sub.add_parser("stop", help="Stop the currently active voice conversation")
    sub.add_parser("mute", help="Mute the daemon microphone")
    sub.add_parser("unmute", help="Unmute the daemon microphone")
    sub.add_parser("status", help="Print current daemon status as JSON")
    sub.add_parser("check", help="Check environment, PipeWire AEC, API key, and tools")
    sub.add_parser("setup-aec", help="Write PipeWire user echo-cancellation config")
    sub.add_parser("setup-hotkey", help="Print GNOME custom keyboard shortcut instructions")
    sub.add_parser(
        "setup-window-control",
        help="Check GNOME Wayland Window Calls D-Bus status and print setup instructions",
    )
    sub.add_parser("auth-google", help="Sign in to Google Workspace via OAuth2 browser flow")

    install_bridge_p = sub.add_parser(
        "install-chrome-bridge",
        help="Install Chrome Native Messaging host manifest for the local browser extension",
    )
    install_bridge_p.add_argument(
        "--extension-id",
        default=None,
        help="Optional Chrome extension ID override (defaults to chrome-extension/manifest.json key ID)",
    )

    sub.add_parser(
        "chrome-bridge-host",
        help="Run Chrome Native Messaging host shim (invoked automatically by Chrome)",
    )

    browser_status_p = sub.add_parser(
        "browser-status",
        help="Check Chrome Extension Bridge connection status and optionally list open tabs",
    )
    browser_status_p.add_argument("--tabs", action="store_true", help="Also list open Chrome tabs")

    mem_p = sub.add_parser("memory", help="Inspect or manage local persistent personal memories")
    mem_sub = mem_p.add_subparsers(dest="memory_action", required=True)
    mem_list = mem_sub.add_parser("list", help="List saved memories")
    mem_list.add_argument("--category", default=None, help="Filter by category")
    mem_add = mem_sub.add_parser("add", help="Add or update a personal memory")
    mem_add.add_argument("key", help="Unique memory key (e.g. home_city)")
    mem_add.add_argument("value", help="Memory value")
    mem_add.add_argument("--category", default="general", help="Category (default: general)")
    mem_del = mem_sub.add_parser("delete", help="Delete a memory by key")
    mem_del.add_argument("key", help="Memory key to delete")
    mem_sub.add_parser("clear", help="Delete all saved memories")

    routines_p = sub.add_parser("routines", help="List or run declarative voice routines (macros)")
    routines_sub = routines_p.add_subparsers(dest="routines_action", required=True)
    routines_sub.add_parser("list", help="List built-in and custom routines")
    routines_run = routines_sub.add_parser("run", help="Run a routine by slug or name")
    routines_run.add_argument("slug", help="Routine slug or trigger phrase (e.g. focus_mode)")

    reminders_p = sub.add_parser("reminders", help="Manage persistent spoken reminders")
    reminders_sub = reminders_p.add_subparsers(dest="reminders_action", required=True)
    reminders_sub.add_parser("list", help="List pending reminders")
    rem_add = reminders_sub.add_parser("add", help="Schedule a new persistent reminder")
    rem_add.add_argument("message", help="Reminder message to announce when due")
    rem_add.add_argument(
        "--in-minutes",
        type=float,
        default=None,
        help="Minutes from now until the reminder fires",
    )
    rem_add.add_argument(
        "--at-iso",
        default=None,
        help="ISO-8601 local or UTC datetime (e.g. 2026-12-17T15:30:00)",
    )
    rem_cancel = reminders_sub.add_parser("cancel", help="Cancel a pending reminder")
    rem_cancel.add_argument("id", nargs="?", default=None, help="Optional reminder ID (defaults to latest)")

    chat_p = sub.add_parser("chat", help="Run a single interactive Gemini Live session now")
    chat_p.add_argument("--text", default=None, help="Optional initial text message to send")

    args = parser.parse_args(argv)
    settings = load_settings()
    command = args.command or "run"

    if command == "check":
        return _cmd_check(settings)
    if command == "setup-aec":
        return _cmd_setup_aec()
    if command == "setup-hotkey":
        return _cmd_setup_hotkey()
    if command == "setup-window-control":
        return _cmd_setup_window_control()
    if command == "auth-google":
        return _cmd_auth_google(settings)
    if command == "install-chrome-bridge":
        return _cmd_install_chrome_bridge(extension_id=getattr(args, "extension_id", None))
    if command == "chrome-bridge-host":
        from ubuntu_gemini_app.tools.chrome_native_host import main as host_main

        return host_main(["--socket", str(settings.chrome_bridge_socket_path)])
    if command == "browser-status":
        return _cmd_browser_status(settings, list_tabs=bool(getattr(args, "tabs", False)))
    if command == "memory":
        return _cmd_memory(settings, args)
    if command == "routines":
        return _cmd_routines(settings, args)
    if command == "reminders":
        return _cmd_reminders(settings, args)
    if command == "history":
        return _cmd_history(settings, args)
    if command == "ptt":
        return _cmd_ptt(settings, args.ptt_action)
    if command == "preferences":
        return _cmd_preferences(settings)
    if command == "audit":
        return _cmd_audit(settings, args)
    if command == "usage":
        return _cmd_usage(settings, args)
    if command == "location":
        return _cmd_location(settings, args)
    if command == "continue":
        extra = {"session_id": args.session} if getattr(args, "session", None) else None
        try:
            resp = send_ipc_command(settings.ipc_socket_path, "trigger_continue", extra=extra)
            print(json.dumps(resp, indent=2))
            return 0 if resp.get("ok") else 1
        except OSError as exc:
            print(f"Daemon is not running at {settings.ipc_socket_path}: {exc}", file=sys.stderr)
            return 1
    if command == "dictate":
        try:
            resp = send_ipc_command(settings.ipc_socket_path, "toggle_dictation")
            print(json.dumps(resp, indent=2))
            return 0 if resp.get("ok") else 1
        except OSError:
            # Daemon isn't running — run standalone one-shot dictation
            async def _run_one_shot_dictation() -> dict[str, Any]:
                audio = AudioIOStream(
                    backend=settings.audio_backend,
                    input_sample_rate=settings.input_sample_rate,
                    output_sample_rate=settings.output_sample_rate,
                    frame_ms=settings.frame_ms,
                )
                await audio.start()
                dictation = DictationSession(
                    settings,
                    audio,
                    on_status=lambda ev: print(f"[{ev.state.value}] {ev.detail}"),
                )
                loop = asyncio.get_running_loop()
                for sig in (signal.SIGINT, signal.SIGTERM):
                    with contextlib.suppress(NotImplementedError):
                        loop.add_signal_handler(sig, dictation.stop)
                try:
                    return await dictation.run()
                finally:
                    await audio.stop()

            result = asyncio.run(_run_one_shot_dictation())
            print(json.dumps(result, indent=2))
            return 0 if result.get("status") in ("ok", "empty") else 1
    if command == "launch":
        try:
            resp = send_ipc_command(settings.ipc_socket_path, "trigger")
            print(json.dumps(resp, indent=2))
            return 0 if resp.get("ok") else 1
        except OSError:
            import subprocess

            res = subprocess.run(
                ["systemctl", "--user", "start", "ubuntu-gemini-app.service"],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                print("Started ubuntu-gemini-app.service")
                return 0
            # Fallback to running directly if no systemd unit is installed
            command = "run"
    if command in ("trigger", "interrupt", "stop", "mute", "unmute", "status"):
        try:
            resp = send_ipc_command(settings.ipc_socket_path, command)
            print(json.dumps(resp, indent=2))
            return 0 if resp.get("ok") else 1
        except OSError as exc:
            print(f"Daemon is not running at {settings.ipc_socket_path}: {exc}", file=sys.stderr)
            return 1

    if command == "chat":
        async def _run_chat() -> None:
            audio = AudioIOStream(
                backend=settings.audio_backend,
                input_sample_rate=settings.input_sample_rate,
                output_sample_rate=settings.output_sample_rate,
                frame_ms=settings.frame_ms,
            )
            await audio.start()
            bridge_proxy = IPCChromeBridgeProxy(settings.ipc_socket_path)
            mem_store = MemoryStore(settings.memory_db_path)
            hist_store = TranscriptStore(
                settings.history_db_path, max_sessions=settings.history_max_sessions
            )
            audit_logger = AuditLogger(settings.audit_db_path)
            usage_tracker = UsageTracker(settings.usage_db_path)
            loc_provider = LocationProvider(settings)
            if settings.location_mode != "off":
                with contextlib.suppress(Exception):
                    await loc_provider.aget_location(refresh=False)
            audio_env = AudioEnvironmentController()
            effective_echo, _echo_reason = audio_env.resolve_echo_protection(
                settings.echo_protection,
                settings.auto_detect_headphones,
            )
            session_ref: list[GeminiLiveSession | None] = [None]

            async def _send_chat_frame(jpeg_bytes: bytes) -> bool:
                sess = session_ref[0]
                return await sess.send_image_frame(jpeg_bytes) if sess is not None else False

            reg = build_default_registry(
                settings,
                chrome_bridge=bridge_proxy,
                memory_store=mem_store,
                transcript_store=hist_store,
                frame_sender=_send_chat_frame,
                screen_share_controller=_SessionScreenShareProxy(lambda: session_ref[0]),
                audit_logger=audit_logger,
                location_provider=loc_provider,
                get_active_session=lambda: session_ref[0],
            )
            session = GeminiLiveSession(
                settings,
                reg,
                audio,
                on_status=lambda ev: print(f"[{ev.state.value}] {ev.detail}"),
                memory_store=mem_store,
                transcript_store=hist_store,
                location_provider=loc_provider,
                echo_protection_override=effective_echo,
                usage_tracker=usage_tracker,
            )
            session_ref[0] = session
            try:
                audio_env.duck_other_streams(
                    settings.auto_duck_media,
                    settings.duck_volume_percent,
                )
                await session.run(initial_text=args.text)
            finally:
                audio_env.restore_other_streams()
                await audio.stop()

        asyncio.run(_run_chat())
        return 0

    if command == "run":
        if getattr(args, "no_ui", False):
            settings.enable_ui = False
        daemon = VoiceAgentDaemon(settings)

        async def _run_daemon() -> None:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, daemon.request_shutdown)
            await daemon.run(enable_wake_word=not getattr(args, "no_wake_word", False))

        asyncio.run(_run_daemon())
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
