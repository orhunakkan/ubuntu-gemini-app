#!/usr/bin/env python3
"""GTK4 + Libadwaita Preferences Window for ubuntu-gemini-app.

Runs with system `/usr/bin/python3` (native PyGObject GTK 4.0 + Adw 1) and
communicates with VoiceAgentDaemon over the 0600 Unix IPC socket without ever
touching `.env` or secret credentials.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

DEFAULT_CURATED_VOICES: list[str] = [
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

THINKING_LEVELS: list[str] = ["minimal", "low", "medium", "high"]
ACTIVATION_MODES: list[str] = ["hybrid", "wake_word", "push_to_talk"]
ECHO_MODES: list[str] = ["auto", "half_duplex", "off"]
BROWSER_BACKENDS: list[str] = ["auto", "extension", "cdp"]
LOCATION_MODES: list[str] = ["auto", "manual", "off"]
CUSTOM_VOICE_LABEL = "Custom…"


def _format_tokens(count: int) -> str:
    n = max(0, int(count))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _format_ts(ts: float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%b %d %H:%M:%S")
    except Exception:
        return ""


class PreferencesApp(Adw.Application):
    """Single-instance Libadwaita PreferencesWindow backed by daemon IPC."""

    def __init__(self, socket_path: str) -> None:
        super().__init__(application_id="io.github.ubuntu_gemini_app.Preferences")
        self.socket_path = socket_path
        self._window: Adw.PreferencesWindow | None = None
        self._voices: list[str] = list(DEFAULT_CURATED_VOICES)
        self._mcp_config_path: str = str(
            Path.home() / ".config" / "ubuntu-gemini-app" / "config.toml"
        )
        self._allowed_dirs: list[str] = []
        self._allowed_dir_rows: list[Gtk.Widget] = []
        self._mcp_rows: list[Gtk.Widget] = []
        self._audit_rows: list[Gtk.Widget] = []

        # Tab 1: Voice & Model widgets
        self._model_row: Adw.EntryRow | None = None
        self._voice_combo: Adw.ComboRow | None = None
        self._custom_voice_row: Adw.EntryRow | None = None
        self._thinking_combo: Adw.ComboRow | None = None
        self._timeout_spin: Adw.SpinRow | None = None
        self._location_mode_combo: Adw.ComboRow | None = None
        self._manual_location_row: Adw.EntryRow | None = None
        self._detected_location_row: Adw.ActionRow | None = None

        # Tab 2: Audio & Activation widgets
        self._activation_combo: Adw.ComboRow | None = None
        self._wake_model_row: Adw.EntryRow | None = None
        self._wake_scale: Gtk.Scale | None = None
        self._wake_value_label: Gtk.Label | None = None
        self._echo_combo: Adw.ComboRow | None = None
        self._barge_spin: Adw.SpinRow | None = None

        # Tab 3: Safety & Files widgets
        self._ttl_spin: Adw.SpinRow | None = None
        self._browser_combo: Adw.ComboRow | None = None
        self._dirs_group: Adw.PreferencesGroup | None = None
        self._new_dir_row: Adw.EntryRow | None = None

        # Tab 4: MCP & Usage widgets
        self._mcp_group: Adw.PreferencesGroup | None = None
        self._usage_today_row: Adw.ActionRow | None = None
        self._usage_period_row: Adw.ActionRow | None = None
        self._audit_group: Adw.PreferencesGroup | None = None

    def do_activate(self) -> None:
        if self._window is not None:
            self._window.present()
            self._load_all()
            return

        win = Adw.PreferencesWindow(application=self)
        win.set_title("Gemini Voice Preferences")
        win.set_default_size(660, 620)
        win.set_search_enabled(True)
        self._window = win

        win.add(self._build_voice_page())
        win.add(self._build_audio_page())
        win.add(self._build_safety_page())
        win.add(self._build_mcp_usage_page())

        win.present()
        self._load_all()

    # --- Page builders ---

    def _make_save_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        row = Adw.ActionRow(
            title="Apply Changes",
            subtitle="Saves to ~/.config/ubuntu-gemini-app/preferences.toml without touching .env",
        )
        save_btn = Gtk.Button(label="Save Preferences")
        save_btn.add_css_class("suggested-action")
        save_btn.set_valign(Gtk.Align.CENTER)
        save_btn.connect("clicked", lambda *_: self._save_settings())
        row.add_suffix(save_btn)
        row.set_activatable_widget(save_btn)
        group.add(row)
        return group

    def _build_voice_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(
            title="Voice & Model",
            icon_name="audio-input-microphone-symbolic",
        )

        group = Adw.PreferencesGroup(
            title="Gemini Live Model & Voice",
            description="Configure model, preset voice, thinking depth, and idle timeout.",
        )

        self._model_row = Adw.EntryRow(title="Live Model")
        self._model_row.set_text("gemini-4-live")
        group.add(self._model_row)

        self._voice_combo = Adw.ComboRow(
            title="Preset Voice",
            subtitle="Select a curated Gemini 4 Live voice or choose Custom…",
        )
        self._voice_combo.set_model(
            Gtk.StringList.new(self._voices + [CUSTOM_VOICE_LABEL])
        )
        self._voice_combo.connect("notify::selected", self._on_voice_combo_changed)
        group.add(self._voice_combo)

        self._custom_voice_row = Adw.EntryRow(title="Custom Voice Name")
        self._custom_voice_row.set_visible(False)
        group.add(self._custom_voice_row)

        self._thinking_combo = Adw.ComboRow(
            title="Thinking Level",
            subtitle="minimal is fastest; low/medium/high enable background reasoning",
        )
        self._thinking_combo.set_model(Gtk.StringList.new(THINKING_LEVELS))
        group.add(self._thinking_combo)

        self._timeout_spin = Adw.SpinRow.new_with_range(5.0, 115.0, 1.0)
        self._timeout_spin.set_title("Inactivity Timeout (seconds)")
        self._timeout_spin.set_subtitle("Auto-sleep after silence (5–115s)")
        self._timeout_spin.set_value(25.0)
        group.add(self._timeout_spin)

        page.add(group)

        loc_group = Adw.PreferencesGroup(
            title="Location Awareness",
            description="Share your location for weather, nearby places, and local questions.",
        )

        self._location_mode_combo = Adw.ComboRow(
            title="Location Mode",
            subtitle="auto (Ubuntu GeoClue2 + IP fallback), manual, or off",
        )
        self._location_mode_combo.set_model(Gtk.StringList.new(LOCATION_MODES))
        loc_group.add(self._location_mode_combo)

        self._manual_location_row = Adw.EntryRow(title="Manual Location (e.g. Chicago, IL)")
        loc_group.add(self._manual_location_row)

        self._detected_location_row = Adw.ActionRow(
            title="Active Location",
            subtitle="Loading…",
        )
        loc_refresh_btn = Gtk.Button(label="Refresh")
        loc_refresh_btn.set_valign(Gtk.Align.CENTER)
        loc_refresh_btn.connect("clicked", lambda *_: self._refresh_location(force=True))
        self._detected_location_row.add_suffix(loc_refresh_btn)
        loc_group.add(self._detected_location_row)

        page.add(loc_group)
        page.add(self._make_save_group())
        return page

    def _build_audio_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(
            title="Audio & Activation",
            icon_name="audio-card-symbolic",
        )

        act_group = Adw.PreferencesGroup(
            title="Activation & Wake Word",
            description="Choose wake word, Push-to-Talk, or hybrid activation.",
        )

        self._activation_combo = Adw.ComboRow(
            title="Activation Mode",
            subtitle="push_to_talk disables local wake-word scanning completely",
        )
        self._activation_combo.set_model(Gtk.StringList.new(ACTIVATION_MODES))
        act_group.add(self._activation_combo)

        self._wake_model_row = Adw.EntryRow(title="Wake Word Model")
        self._wake_model_row.set_text("hey_jarvis")
        act_group.add(self._wake_model_row)

        sens_row = Adw.ActionRow(
            title="Wake Word Sensitivity",
            subtitle="Detection score threshold (0.05–0.99; lower is more sensitive)",
        )
        sens_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sens_box.set_valign(Gtk.Align.CENTER)
        self._wake_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, 0.05, 0.99, 0.01
        )
        self._wake_scale.set_size_request(150, -1)
        self._wake_scale.set_draw_value(False)
        self._wake_scale.set_value(0.50)
        self._wake_value_label = Gtk.Label(label="0.50")
        self._wake_value_label.set_width_chars(5)
        self._wake_scale.connect("value-changed", self._on_wake_scale_changed)
        sens_box.append(self._wake_scale)
        sens_box.append(self._wake_value_label)
        sens_row.add_suffix(sens_box)
        act_group.add(sens_row)

        echo_group = Adw.PreferencesGroup(
            title="Echo Protection & Barge-In",
            description="Echo protection switches apply immediately inside active sessions.",
        )

        self._echo_combo = Adw.ComboRow(
            title="Echo Protection",
            subtitle="auto (AEC + RMS gate), half_duplex (mute while speaking), or off (headphones)",
        )
        self._echo_combo.set_model(Gtk.StringList.new(ECHO_MODES))
        echo_group.add(self._echo_combo)

        self._barge_spin = Adw.SpinRow.new_with_range(0, 32767, 50)
        self._barge_spin.set_title("Barge-In RMS Threshold")
        self._barge_spin.set_subtitle("Mic loudness needed to interrupt playback in auto mode")
        self._barge_spin.set_value(950)
        echo_group.add(self._barge_spin)

        page.add(act_group)
        page.add(echo_group)
        page.add(self._make_save_group())
        return page

    def _build_safety_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(
            title="Safety & Files",
            icon_name="security-high-symbolic",
        )

        safety_group = Adw.PreferencesGroup(
            title="Safety Gate & Browser",
            description="Configure confirmation timeout and Chrome automation backend.",
        )

        self._ttl_spin = Adw.SpinRow.new_with_range(5, 300, 5)
        self._ttl_spin.set_title("Confirmation TTL (seconds)")
        self._ttl_spin.set_subtitle("How long staged CONFIRM_REQUIRED tokens stay valid (5–300s)")
        self._ttl_spin.set_value(60)
        safety_group.add(self._ttl_spin)

        self._browser_combo = Adw.ComboRow(
            title="Browser Backend",
            subtitle="auto (Extension Bridge), extension (strict), or cdp (Playwright)",
        )
        self._browser_combo.set_model(Gtk.StringList.new(BROWSER_BACKENDS))
        safety_group.add(self._browser_combo)

        self._dirs_group = Adw.PreferencesGroup(
            title="Allowed Directories",
            description="File tools are strictly restricted to these local directories.",
        )

        self._new_dir_row = Adw.EntryRow(title="Add Directory (e.g. ~/Projects)")
        add_btn = Gtk.Button(label="Add")
        add_btn.set_valign(Gtk.Align.CENTER)
        add_btn.connect("clicked", lambda *_: self._on_add_dir())
        self._new_dir_row.add_suffix(add_btn)
        self._dirs_group.add(self._new_dir_row)

        page.add(safety_group)
        page.add(self._dirs_group)
        page.add(self._make_save_group())
        return page

    def _build_mcp_usage_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(
            title="MCP & Usage",
            icon_name="utilities-system-monitor-symbolic",
        )

        self._mcp_group = Adw.PreferencesGroup(
            title="Configured MCP Servers",
            description="Loaded from ~/.config/ubuntu-gemini-app/config.toml",
        )
        open_cfg_btn = Gtk.Button(label="Open config.toml")
        open_cfg_btn.set_valign(Gtk.Align.CENTER)
        open_cfg_btn.connect("clicked", lambda *_: self._open_mcp_config())
        self._mcp_group.set_header_suffix(open_cfg_btn)

        usage_group = Adw.PreferencesGroup(
            title="Live API Usage Meter",
            description="Session duration and token counts recorded from Gemini Live usage_metadata.",
        )
        refresh_btn = Gtk.Button(label="Refresh")
        refresh_btn.set_valign(Gtk.Align.CENTER)
        refresh_btn.connect("clicked", lambda *_: self._refresh_usage_and_audit())
        usage_group.set_header_suffix(refresh_btn)

        self._usage_today_row = Adw.ActionRow(
            title="Today",
            subtitle="Loading…",
        )
        self._usage_period_row = Adw.ActionRow(
            title="Last 30 Days",
            subtitle="Loading…",
        )
        usage_group.add(self._usage_today_row)
        usage_group.add(self._usage_period_row)

        self._audit_group = Adw.PreferencesGroup(
            title="Recent Tool Audit Log",
            description="Latest tool invocations (sensitive arguments automatically redacted).",
        )

        page.add(self._mcp_group)
        page.add(usage_group)
        page.add(self._audit_group)
        return page

    # --- UI helpers ---

    def _show_toast(self, message: str) -> None:
        if self._window is not None:
            self._window.add_toast(Adw.Toast.new(message))

    def _on_voice_combo_changed(self, combo: Adw.ComboRow, _pspec: Any) -> None:
        if self._custom_voice_row is None:
            return
        idx = int(combo.get_selected())
        is_custom = idx >= len(self._voices)
        self._custom_voice_row.set_visible(is_custom)

    def _on_wake_scale_changed(self, scale: Gtk.Scale) -> None:
        if self._wake_value_label is not None:
            self._wake_value_label.set_text(f"{scale.get_value():.2f}")

    def _rebuild_allowed_dirs_ui(self) -> None:
        if self._dirs_group is None:
            return
        for row in self._allowed_dir_rows:
            self._dirs_group.remove(row)
        self._allowed_dir_rows.clear()

        if not self._allowed_dirs:
            empty_row = Adw.ActionRow(
                title="No directories configured",
                subtitle="Add at least one folder below (e.g. ~/Documents).",
            )
            self._dirs_group.add(empty_row)
            self._allowed_dir_rows.append(empty_row)
            return

        for directory in list(self._allowed_dirs):
            row = Adw.ActionRow(title=directory)
            rm_btn = Gtk.Button(icon_name="user-trash-symbolic")
            rm_btn.set_tooltip_text(f"Remove {directory}")
            rm_btn.set_valign(Gtk.Align.CENTER)
            rm_btn.add_css_class("flat")
            rm_btn.connect("clicked", lambda _b, d=directory: self._on_remove_dir(d))
            row.add_suffix(rm_btn)
            self._dirs_group.add(row)
            self._allowed_dir_rows.append(row)

    def _on_add_dir(self) -> None:
        if self._new_dir_row is None:
            return
        raw = self._new_dir_row.get_text().strip()
        if not raw:
            return
        if raw not in self._allowed_dirs:
            self._allowed_dirs.append(raw)
            self._rebuild_allowed_dirs_ui()
        self._new_dir_row.set_text("")

    def _on_remove_dir(self, directory: str) -> None:
        self._allowed_dirs = [d for d in self._allowed_dirs if d != directory]
        self._rebuild_allowed_dirs_ui()

    def _open_mcp_config(self) -> None:
        cfg_path = Path(self._mcp_config_path).expanduser()
        try:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            if not cfg_path.exists():
                cfg_path.write_text(
                    "# MCP servers and custom voice routines for ubuntu-gemini-app\n",
                    encoding="utf-8",
                )
            subprocess.Popen(
                ["xdg-open", str(cfg_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._show_toast(f"Failed opening config.toml: {exc}")

    # --- IPC loading & saving ---

    def _load_all(self) -> None:
        self._send_ipc("get_settings", callback=self._apply_loaded_settings)
        self._refresh_location(force=False)
        self._refresh_usage_and_audit()

    def _refresh_location(self, *, force: bool = False) -> None:
        if self._detected_location_row is not None and force:
            self._detected_location_row.set_subtitle("Detecting location…")
        self._send_ipc(
            "get_location",
            {"refresh": force},
            callback=self._render_location,
        )

    def _render_location(self, resp: dict[str, Any]) -> None:
        if self._detected_location_row is None:
            return
        if not resp.get("ok"):
            self._detected_location_row.set_subtitle("Daemon offline")
            return
        status = resp.get("status")
        if status == "disabled":
            self._detected_location_row.set_subtitle("Disabled (location sharing is off)")
            return
        if status == "unconfigured":
            self._detected_location_row.set_subtitle("Manual mode — enter a location above")
            return
        loc = resp.get("location") or {}
        formatted = str(loc.get("formatted") or "Unknown")
        source = str(loc.get("source") or "unknown")
        tz = str(loc.get("timezone") or "")
        extra = f" ({source}" + (f" · {tz}" if tz else "") + ")"
        self._detected_location_row.set_subtitle(f"{formatted}{extra}")

    def _refresh_usage_and_audit(self) -> None:
        self._send_ipc("get_usage", {"days": 30}, callback=self._render_usage)
        self._send_ipc("get_audit_log", {"limit": 15}, callback=self._render_audit)

    @staticmethod
    def _select_combo(combo: Adw.ComboRow | None, options: list[str], value: str) -> None:
        if combo is None:
            return
        try:
            idx = options.index(value)
        except ValueError:
            idx = 0
        combo.set_selected(idx)

    def _apply_loaded_settings(self, resp: dict[str, Any]) -> None:
        if not resp.get("ok"):
            self._show_toast(f"Could not connect to daemon: {resp.get('error', 'offline')}")
            return

        curated = resp.get("curated_voices")
        if isinstance(curated, list) and curated:
            self._voices = [str(v) for v in curated]
            if self._voice_combo is not None:
                self._voice_combo.set_model(
                    Gtk.StringList.new(self._voices + [CUSTOM_VOICE_LABEL])
                )

        if resp.get("mcp_config_path"):
            self._mcp_config_path = str(resp["mcp_config_path"])

        cfg = resp.get("settings") or {}
        if self._model_row is not None:
            self._model_row.set_text(str(cfg.get("gemini_live_model", "gemini-4-live")))

        voice = str(cfg.get("gemini_live_voice", "Kore"))
        if self._voice_combo is not None and self._custom_voice_row is not None:
            if voice in self._voices:
                self._voice_combo.set_selected(self._voices.index(voice))
                self._custom_voice_row.set_visible(False)
                self._custom_voice_row.set_text("")
            else:
                self._voice_combo.set_selected(len(self._voices))
                self._custom_voice_row.set_visible(True)
                self._custom_voice_row.set_text(voice)

        self._select_combo(
            self._thinking_combo,
            THINKING_LEVELS,
            str(cfg.get("gemini_thinking_level", "minimal")),
        )
        if self._timeout_spin is not None:
            self._timeout_spin.set_value(float(cfg.get("inactivity_timeout_seconds", 25.0)))

        self._select_combo(
            self._location_mode_combo,
            LOCATION_MODES,
            str(cfg.get("location_mode", "auto")),
        )
        if self._manual_location_row is not None:
            self._manual_location_row.set_text(str(cfg.get("user_location", "")))

        self._select_combo(
            self._activation_combo,
            ACTIVATION_MODES,
            str(cfg.get("activation_mode", "hybrid")),
        )
        if self._wake_model_row is not None:
            self._wake_model_row.set_text(str(cfg.get("wake_word_model", "hey_jarvis")))
        if self._wake_scale is not None:
            thr = float(cfg.get("wake_word_threshold", 0.5))
            self._wake_scale.set_value(thr)
            if self._wake_value_label is not None:
                self._wake_value_label.set_text(f"{thr:.2f}")

        self._select_combo(
            self._echo_combo,
            ECHO_MODES,
            str(cfg.get("echo_protection", "auto")),
        )
        if self._barge_spin is not None:
            self._barge_spin.set_value(int(cfg.get("barge_in_rms_threshold", 950)))

        if self._ttl_spin is not None:
            self._ttl_spin.set_value(float(cfg.get("confirmation_ttl_seconds", 60.0)))
        self._select_combo(
            self._browser_combo,
            BROWSER_BACKENDS,
            str(cfg.get("browser_backend", "auto")),
        )

        raw_dirs = str(cfg.get("allowed_dirs", "~/Documents:~/Downloads:~/Desktop"))
        self._allowed_dirs = [d.strip() for d in raw_dirs.split(":") if d.strip()]
        self._rebuild_allowed_dirs_ui()

        self._render_mcp_servers(resp.get("mcp_servers") or [])

    def _render_mcp_servers(self, servers: list[dict[str, Any]]) -> None:
        if self._mcp_group is None:
            return
        for row in self._mcp_rows:
            self._mcp_group.remove(row)
        self._mcp_rows.clear()

        if not servers:
            row = Adw.ActionRow(
                title="No MCP servers configured",
                subtitle="Add [mcp_servers.<name>] entries in config.toml.",
            )
            self._mcp_group.add(row)
            self._mcp_rows.append(row)
            return

        for srv in servers:
            name = str(srv.get("name", "unnamed"))
            cmd = str(srv.get("command", ""))
            args = " ".join(str(a) for a in (srv.get("args") or []))
            tier = str(srv.get("risk_tier", "CONFIRM_REQUIRED"))
            row = Adw.ActionRow(
                title=name,
                subtitle=f"{cmd} {args}".strip() + f"  ·  default tier: {tier}",
            )
            self._mcp_group.add(row)
            self._mcp_rows.append(row)

    def _render_usage(self, resp: dict[str, Any]) -> None:
        if not resp.get("ok"):
            if self._usage_today_row is not None:
                self._usage_today_row.set_subtitle("Daemon offline")
            if self._usage_period_row is not None:
                self._usage_period_row.set_subtitle("Daemon offline")
            return

        today = resp.get("today") or {}
        period = resp.get("period") or {}
        days = int(resp.get("days") or 30)

        if self._usage_today_row is not None:
            self._usage_today_row.set_subtitle(
                f"{today.get('sessions', 0)} session(s) · {float(today.get('minutes', 0.0)):.1f} min · "
                f"{_format_tokens(today.get('total_tokens', 0))} tok "
                f"(in={_format_tokens(today.get('prompt_tokens', 0))}, "
                f"cached={_format_tokens(today.get('cached_tokens', 0))}, "
                f"out={_format_tokens(today.get('response_tokens', 0))})"
            )
        if self._usage_period_row is not None:
            self._usage_period_row.set_title(f"Last {days} Days")
            self._usage_period_row.set_subtitle(
                f"{period.get('sessions', 0)} session(s) · {float(period.get('minutes', 0.0)):.1f} min · "
                f"{_format_tokens(period.get('total_tokens', 0))} tok "
                f"(in={_format_tokens(period.get('prompt_tokens', 0))}, "
                f"cached={_format_tokens(period.get('cached_tokens', 0))}, "
                f"out={_format_tokens(period.get('response_tokens', 0))})"
            )

    def _render_audit(self, resp: dict[str, Any]) -> None:
        if self._audit_group is None:
            return
        for row in self._audit_rows:
            self._audit_group.remove(row)
        self._audit_rows.clear()

        entries = resp.get("entries") if resp.get("ok") else None
        if not entries:
            row = Adw.ActionRow(
                title="No tool audit entries yet",
                subtitle="Tool invocations will appear here with sensitive fields redacted.",
            )
            self._audit_group.add(row)
            self._audit_rows.append(row)
            return

        for entry in entries[:15]:
            ts = _format_ts(entry.get("timestamp"))
            tool = str(entry.get("tool_name", ""))
            tier = str(entry.get("risk_tier", ""))
            outcome = str(entry.get("outcome", ""))
            dur = int(entry.get("duration_ms") or 0)
            summary = str(entry.get("summary") or "")
            row = Adw.ActionRow(
                title=f"{tool}  [{outcome}]",
                subtitle=f"{ts} · {tier} · {dur}ms" + (f" — {summary[:90]}" if summary else ""),
            )
            self._audit_group.add(row)
            self._audit_rows.append(row)

    def _collect_updates(self) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        if self._model_row is not None:
            updates["gemini_live_model"] = self._model_row.get_text().strip()

        if self._voice_combo is not None:
            idx = int(self._voice_combo.get_selected())
            if idx < len(self._voices):
                updates["gemini_live_voice"] = self._voices[idx]
            elif self._custom_voice_row is not None:
                updates["gemini_live_voice"] = self._custom_voice_row.get_text().strip()

        if self._thinking_combo is not None:
            idx = int(self._thinking_combo.get_selected())
            updates["gemini_thinking_level"] = THINKING_LEVELS[min(idx, len(THINKING_LEVELS) - 1)]

        if self._timeout_spin is not None:
            updates["inactivity_timeout_seconds"] = float(self._timeout_spin.get_value())

        if self._location_mode_combo is not None:
            idx = int(self._location_mode_combo.get_selected())
            updates["location_mode"] = LOCATION_MODES[min(idx, len(LOCATION_MODES) - 1)]

        if self._manual_location_row is not None:
            updates["user_location"] = self._manual_location_row.get_text().strip()

        if self._activation_combo is not None:
            idx = int(self._activation_combo.get_selected())
            updates["activation_mode"] = ACTIVATION_MODES[min(idx, len(ACTIVATION_MODES) - 1)]

        if self._wake_model_row is not None:
            updates["wake_word_model"] = self._wake_model_row.get_text().strip()

        if self._wake_scale is not None:
            updates["wake_word_threshold"] = round(float(self._wake_scale.get_value()), 2)

        if self._echo_combo is not None:
            idx = int(self._echo_combo.get_selected())
            updates["echo_protection"] = ECHO_MODES[min(idx, len(ECHO_MODES) - 1)]

        if self._barge_spin is not None:
            updates["barge_in_rms_threshold"] = int(self._barge_spin.get_value())

        if self._ttl_spin is not None:
            updates["confirmation_ttl_seconds"] = float(self._ttl_spin.get_value())

        if self._browser_combo is not None:
            idx = int(self._browser_combo.get_selected())
            updates["browser_backend"] = BROWSER_BACKENDS[min(idx, len(BROWSER_BACKENDS) - 1)]

        updates["allowed_dirs"] = ":".join(self._allowed_dirs)
        return updates

    def _save_settings(self) -> None:
        updates = self._collect_updates()

        def _done(resp: dict[str, Any]) -> None:
            if resp.get("ok"):
                restart_keys = resp.get("restart_required") or []
                if restart_keys:
                    joined = ", ".join(str(k) for k in restart_keys)
                    self._show_toast(f"Saved — restart daemon to apply {joined}")
                else:
                    self._show_toast("Preferences saved")
                self._refresh_location(force=False)
            else:
                self._show_toast(f"Save failed: {resp.get('error', 'unknown error')}")

        self._send_ipc("update_settings", {"updates": updates}, callback=_done)

    def _send_ipc(
        self,
        cmd: str,
        extra: dict[str, Any] | None = None,
        callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        def _worker() -> None:
            resp: dict[str, Any] = {"ok": False, "error": "connection failed"}
            try:
                payload = {"cmd": cmd, **(extra or {})}
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(5.0)
                    sock.connect(self.socket_path)
                    sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                    data = b""
                    while not data.endswith(b"\n"):
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                if data:
                    resp = json.loads(data.decode("utf-8"))
            except Exception as exc:
                resp = {"ok": False, "error": str(exc)}
            if callback is not None:
                GLib.idle_add(self._invoke_cb, callback, resp)

        threading.Thread(target=_worker, daemon=True).start()

    @staticmethod
    def _invoke_cb(cb: Callable[[dict[str, Any]], None], resp: dict[str, Any]) -> bool:
        cb(resp)
        return False


def main() -> int:
    if len(sys.argv) < 2:
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        default_sock = (
            os.path.join(runtime_dir, "ubuntu-gemini-app.sock")
            if runtime_dir
            else str(Path.home() / ".cache" / "ubuntu-gemini-app" / "agent.sock")
        )
        socket_path = default_sock
    else:
        socket_path = sys.argv[1]
    app = PreferencesApp(socket_path)
    return app.run([])


if __name__ == "__main__":
    raise SystemExit(main())
