#!/usr/bin/env python3
"""GTK4 + Libadwaita Companion Activity Window for ubuntu-gemini-app.

Runs with system `/usr/bin/python3` (native PyGObject GTK 4.0 + Adw 1) and
communicates exclusively with VoiceAgentDaemon over the 0600 Unix IPC socket.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango  # noqa: E402

STATE_COLORS: dict[str, str] = {
    "Idle": "#64748b",
    "Listening": "#22c55e",
    "Thinking": "#eab308",
    "Speaking": "#3b82f6",
    "Confirming": "#f97316",
    "Muted": "#94a3b8",
    "Error": "#ef4444",
}

CSS = b"""
.state-pill {
    padding: 4px 10px;
    border-radius: 999px;
    background-color: alpha(currentColor, 0.10);
    font-weight: 700;
    font-size: 12px;
}
.confirm-card {
    background-color: rgba(249, 115, 22, 0.16);
    border: 1px solid rgba(249, 115, 22, 0.65);
    border-radius: 12px;
    padding: 12px;
}
.confirm-title {
    font-weight: 700;
    color: #f97316;
}
.bubble-user {
    background-color: alpha(@accent_bg_color, 0.18);
    border-radius: 12px;
    padding: 10px 12px;
}
.bubble-model {
    background-color: alpha(currentColor, 0.06);
    border: 1px solid alpha(currentColor, 0.10);
    border-radius: 12px;
    padding: 10px 12px;
}
.bubble-tool {
    background-color: alpha(currentColor, 0.04);
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
}
.role-label {
    font-weight: 700;
    font-size: 12px;
    opacity: 0.75;
}
.chip-btn {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 12px;
}
.history-row {
    padding: 8px 10px;
}
"""

_FENCED_CODE_RE = re.compile(r"```(?:[A-Za-z0-9_.+-]+)?\s*\n?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_URL_RE = re.compile(r"https?://[^\s<>'\"`\]\)]+")
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])(?:~/[^\s'\"`<>),;!?]+|/home/[A-Za-z0-9._-]+(?:/[^\s'\"`<>),;!?]+)*)"
)


def _strip_trailing_punct(value: str) -> str:
    cleaned = value
    while cleaned and cleaned[-1] in ".,;:!?":
        cleaned = cleaned[:-1]
    while cleaned.endswith(")") and cleaned.count(")") > cleaned.count("("):
        cleaned = cleaned[:-1]
    while cleaned.endswith("]") and cleaned.count("]") > cleaned.count("["):
        cleaned = cleaned[:-1]
    return cleaned


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _extract_copyables(text: str) -> dict[str, list[str]]:
    if not text:
        return {"urls": [], "code": [], "paths": []}
    code_snippets: list[str] = []

    def _collect_fenced(match: re.Match[str]) -> str:
        body = match.group(1).strip()
        if body:
            code_snippets.append(body)
        return " "

    without_fenced = _FENCED_CODE_RE.sub(_collect_fenced, text)
    for m in _INLINE_CODE_RE.finditer(without_fenced):
        snippet = m.group(1).strip()
        if snippet:
            code_snippets.append(snippet)

    urls: list[str] = []
    for m in _URL_RE.finditer(text):
        url = _strip_trailing_punct(m.group(0))
        if url and len(url) > len("http://"):
            urls.append(url)

    text_without_urls = _URL_RE.sub(" ", text)
    paths: list[str] = []
    for m in _PATH_RE.finditer(text_without_urls):
        candidate = _strip_trailing_punct(m.group(0))
        if candidate and candidate not in ("~/", "/home"):
            paths.append(candidate)

    return {
        "urls": _dedupe(urls),
        "code": _dedupe(code_snippets),
        "paths": _dedupe(paths),
    }


def _truncate(text: str, max_len: int = 40) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def _format_ts(ts: float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%b %d, %H:%M")
    except Exception:
        return ""


class CompanionApp(Adw.Application):
    """Single-instance Libadwaita Companion Window for live captions, history, and SafetyGate."""

    def __init__(self, socket_path: str) -> None:
        super().__init__(application_id="io.github.ubuntu_gemini_app.Companion")
        self.socket_path = socket_path
        self._stop = False
        self._subscribed = False
        self._window: Adw.ApplicationWindow | None = None
        self._toast_overlay: Adw.ToastOverlay | None = None
        self._view_stack: Adw.ViewStack | None = None

        # State badge & toolbar buttons
        self._state_badge: Gtk.Label | None = None
        self._detail_label: Gtk.Label | None = None
        self._mute_btn: Gtk.Button | None = None
        self._stop_btn: Gtk.Button | None = None

        # Confirmation banner widgets
        self._confirm_box: Gtk.Box | None = None
        self._confirm_summary_label: Gtk.Label | None = None
        self._approve_btn: Gtk.Button | None = None
        self._cancel_btn: Gtk.Button | None = None
        self._pending_token: str | None = None

        # Live captions tracking
        self._live_scroll: Gtk.ScrolledWindow | None = None
        self._live_box: Gtk.Box | None = None
        self._last_user_text: str = ""
        self._last_model_text: str = ""
        self._active_user_label: Gtk.Label | None = None
        self._active_model_label: Gtk.Label | None = None
        self._active_model_chips: Gtk.FlowBox | None = None
        self._copy_last_btn: Gtk.Button | None = None

        # History view widgets
        self._sessions_list: Gtk.ListBox | None = None
        self._history_turns_box: Gtk.Box | None = None
        self._history_header_label: Gtk.Label | None = None
        self._continue_selected_btn: Gtk.Button | None = None
        self._selected_session_id: str | None = None
        self._session_rows: dict[Gtk.ListBoxRow, str] = {}

    def do_activate(self) -> None:
        if self._window is not None:
            self._window.present()
            self._refresh_history()
            return

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        win = Adw.ApplicationWindow(application=self)
        win.set_title("Gemini Voice Companion")
        win.set_default_size(580, 660)
        win.connect("close-request", self._on_close_request)
        self._window = win

        toolbar_view = Adw.ToolbarView()

        # HeaderBar with state badge + ViewSwitcher + Refresh
        header = Adw.HeaderBar()
        self._state_badge = Gtk.Label()
        self._state_badge.add_css_class("state-pill")
        self._set_state_badge("Idle")
        header.pack_start(self._state_badge)

        self._view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self._view_stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic")
        refresh_btn.set_tooltip_text("Refresh History")
        refresh_btn.connect("clicked", lambda *_: self._refresh_history())
        header.pack_end(refresh_btn)

        toolbar_view.add_top_bar(header)

        # Quick controls + Confirm Banner + ViewStack container
        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root_box.set_margin_top(10)
        root_box.set_margin_bottom(10)
        root_box.set_margin_start(12)
        root_box.set_margin_end(12)

        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        talk_btn = Gtk.Button(label="Talk")
        talk_btn.add_css_class("suggested-action")
        talk_btn.connect("clicked", lambda *_: self._send_ipc("trigger"))

        self._mute_btn = Gtk.Button(label="Mute")
        self._mute_btn.connect("clicked", lambda *_: self._send_ipc("toggle_mute"))

        dictate_btn = Gtk.Button(label="Dictate")
        dictate_btn.connect("clicked", lambda *_: self._send_ipc("toggle_dictation"))

        continue_btn = Gtk.Button(label="Continue Last")
        continue_btn.connect("clicked", lambda *_: self._trigger_continue(None))

        self._stop_btn = Gtk.Button(label="Stop")
        self._stop_btn.set_sensitive(False)
        self._stop_btn.connect("clicked", lambda *_: self._send_ipc("stop"))

        for btn in (talk_btn, self._mute_btn, dictate_btn, continue_btn, self._stop_btn):
            controls.append(btn)
        root_box.append(controls)

        # Confirmation Action Banner (visible only when pending_token is set)
        self._confirm_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._confirm_box.add_css_class("confirm-card")
        self._confirm_box.set_visible(False)

        confirm_title = Gtk.Label(label="Confirm Action")
        confirm_title.add_css_class("confirm-title")
        confirm_title.set_xalign(0.0)

        self._confirm_summary_label = Gtk.Label(label="")
        self._confirm_summary_label.set_wrap(True)
        self._confirm_summary_label.set_xalign(0.0)
        self._confirm_summary_label.set_selectable(True)

        confirm_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._approve_btn = Gtk.Button(label="Approve")
        self._approve_btn.add_css_class("suggested-action")
        self._approve_btn.connect("clicked", self._on_approve_clicked)

        self._cancel_btn = Gtk.Button(label="Cancel")
        self._cancel_btn.add_css_class("destructive-action")
        self._cancel_btn.connect("clicked", self._on_cancel_clicked)

        confirm_actions.append(self._approve_btn)
        confirm_actions.append(self._cancel_btn)

        self._confirm_box.append(confirm_title)
        self._confirm_box.append(self._confirm_summary_label)
        self._confirm_box.append(confirm_actions)
        root_box.append(self._confirm_box)

        # Tab 1: Live Transcript & Copyables
        live_page = self._build_live_tab()
        self._view_stack.add_titled_with_icon(
            live_page, "live", "Live", "audio-input-microphone-symbolic"
        )

        # Tab 2: History Browser
        history_page = self._build_history_tab()
        self._view_stack.add_titled_with_icon(
            history_page, "history", "History", "document-open-recent-symbolic"
        )

        self._view_stack.set_vexpand(True)
        self._view_stack.connect("notify::visible-child-name", self._on_tab_changed)
        root_box.append(self._view_stack)

        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_child(root_box)
        toolbar_view.set_content(self._toast_overlay)
        win.set_content(toolbar_view)
        win.present()

        if not self._subscribed:
            self._subscribed = True
            threading.Thread(target=self._subscribe_loop, daemon=True).start()
        self._refresh_history()

    def _build_live_tab(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page.set_vexpand(True)

        self._detail_label = Gtk.Label(label="Ready — say wake word or click Talk")
        self._detail_label.add_css_class("dim-label")
        self._detail_label.set_xalign(0.0)
        self._detail_label.set_ellipsize(Pango.EllipsizeMode.END)
        page.append(self._detail_label)

        self._live_scroll = Gtk.ScrolledWindow()
        self._live_scroll.set_vexpand(True)
        self._live_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._live_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._live_box.set_margin_top(4)
        self._live_box.set_margin_bottom(8)
        self._live_scroll.set_child(self._live_box)
        page.append(self._live_scroll)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._copy_last_btn = Gtk.Button(label="Copy Last Response")
        self._copy_last_btn.set_sensitive(False)
        self._copy_last_btn.connect("clicked", self._on_copy_last_clicked)

        clear_btn = Gtk.Button(label="Clear View")
        clear_btn.connect("clicked", self._on_clear_live_view)

        footer.append(self._copy_last_btn)
        footer.append(clear_btn)
        page.append(footer)
        return page

    def _build_history_tab(self) -> Gtk.Widget:
        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        paned.set_vexpand(True)
        paned.set_position(200)

        sessions_scroll = Gtk.ScrolledWindow()
        sessions_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._sessions_list = Gtk.ListBox()
        self._sessions_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._sessions_list.add_css_class("boxed-list")
        self._sessions_list.connect("row-selected", self._on_session_selected)
        sessions_scroll.set_child(self._sessions_list)
        paned.set_start_child(sessions_scroll)

        detail_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        detail_container.set_margin_top(8)

        detail_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._history_header_label = Gtk.Label(label="Select a session to inspect turns")
        self._history_header_label.add_css_class("dim-label")
        self._history_header_label.set_xalign(0.0)
        self._history_header_label.set_hexpand(True)
        self._history_header_label.set_ellipsize(Pango.EllipsizeMode.END)

        self._continue_selected_btn = Gtk.Button(label="Continue This Chat")
        self._continue_selected_btn.add_css_class("suggested-action")
        self._continue_selected_btn.set_sensitive(False)
        self._continue_selected_btn.connect(
            "clicked", lambda *_: self._trigger_continue(self._selected_session_id)
        )

        detail_header.append(self._history_header_label)
        detail_header.append(self._continue_selected_btn)
        detail_container.append(detail_header)

        turns_scroll = Gtk.ScrolledWindow()
        turns_scroll.set_vexpand(True)
        turns_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._history_turns_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        turns_scroll.set_child(self._history_turns_box)
        detail_container.append(turns_scroll)

        paned.set_end_child(detail_container)
        return paned

    def _on_close_request(self, _win: Adw.ApplicationWindow) -> bool:
        self._stop = True
        self.quit()
        return False

    def _on_tab_changed(self, stack: Adw.ViewStack, _pspec: Any) -> None:
        if stack.get_visible_child_name() == "history":
            self._refresh_history()

    def _show_toast(self, message: str) -> None:
        if self._toast_overlay is not None:
            self._toast_overlay.add_toast(Adw.Toast.new(message))

    def _set_state_badge(self, state: str) -> None:
        if self._state_badge is None:
            return
        color = STATE_COLORS.get(state, "#64748b")
        escaped = GLib.markup_escape_text(state)
        self._state_badge.set_markup(
            f'<span foreground="{color}">●</span> {escaped}'
        )

    def _copy_to_clipboard(self, text: str, label: str = "Copied to clipboard") -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        display = Gdk.Display.get_default()
        if display is not None:
            try:
                display.get_clipboard().set(cleaned)
            except Exception:
                pass
        if shutil.which("wl-copy"):
            try:
                proc = subprocess.Popen(
                    ["wl-copy"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                assert proc.stdin is not None
                proc.stdin.write(cleaned.encode("utf-8"))
                proc.stdin.close()
            except OSError:
                pass
        self._show_toast(label)

    def _open_uri(self, uri: str) -> None:
        target = os.path.expanduser(uri) if uri.startswith("~/") else uri
        try:
            subprocess.Popen(
                ["xdg-open", target],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._show_toast(f"Failed to open: {exc}")

    def _populate_copyable_chips(self, chips_box: Gtk.FlowBox, text: str) -> None:
        child = chips_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            chips_box.remove(child)
            child = nxt

        found = _extract_copyables(text)
        has_any = False

        for url in found["urls"][:6]:
            has_any = True
            open_btn = Gtk.Button(label=f"Open {_truncate(url, 28)}")
            open_btn.add_css_class("chip-btn")
            open_btn.set_tooltip_text(url)
            open_btn.connect("clicked", lambda _b, u=url: self._open_uri(u))
            chips_box.append(open_btn)

            copy_btn = Gtk.Button(label="Copy URL")
            copy_btn.add_css_class("chip-btn")
            copy_btn.set_tooltip_text(url)
            copy_btn.connect(
                "clicked", lambda _b, u=url: self._copy_to_clipboard(u, "URL copied")
            )
            chips_box.append(copy_btn)

        for snippet in found["code"][:4]:
            has_any = True
            btn = Gtk.Button(label=f"Copy `{_truncate(snippet, 24)}`")
            btn.add_css_class("chip-btn")
            btn.set_tooltip_text(snippet)
            btn.connect(
                "clicked",
                lambda _b, s=snippet: self._copy_to_clipboard(s, "Code snippet copied"),
            )
            chips_box.append(btn)

        for path_str in found["paths"][:4]:
            has_any = True
            btn = Gtk.Button(label=f"Copy {_truncate(path_str, 26)}")
            btn.add_css_class("chip-btn")
            btn.set_tooltip_text(path_str)
            btn.connect(
                "clicked",
                lambda _b, p=path_str: self._copy_to_clipboard(p, "Path copied"),
            )
            chips_box.append(btn)

        chips_box.set_visible(has_any)

    def _create_bubble(
        self, role: str, text: str, include_chips: bool = False
    ) -> tuple[Gtk.Box, Gtk.Label, Gtk.FlowBox | None]:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        if role == "user":
            card.add_css_class("bubble-user")
            title = "You"
        elif role == "tool":
            card.add_css_class("bubble-tool")
            title = "Tool"
        else:
            card.add_css_class("bubble-model")
            title = "Gemini"

        role_lbl = Gtk.Label(label=title)
        role_lbl.add_css_class("role-label")
        role_lbl.set_xalign(0.0)
        card.append(role_lbl)

        body_lbl = Gtk.Label(label=text)
        body_lbl.set_wrap(True)
        body_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        body_lbl.set_xalign(0.0)
        body_lbl.set_selectable(True)
        card.append(body_lbl)

        chips: Gtk.FlowBox | None = None
        if include_chips:
            chips = Gtk.FlowBox()
            chips.set_selection_mode(Gtk.SelectionMode.NONE)
            chips.set_row_spacing(4)
            chips.set_column_spacing(6)
            chips.set_max_children_per_line(4)
            chips.set_visible(False)
            self._populate_copyable_chips(chips, text)
            card.append(chips)

        return card, body_lbl, chips

    def _scroll_live_bottom(self) -> bool:
        if self._live_scroll is not None:
            vadj = self._live_scroll.get_vadjustment()
            vadj.set_value(vadj.get_upper() - vadj.get_page_size())
        return False

    def _on_copy_last_clicked(self, _btn: Gtk.Button) -> None:
        if self._last_model_text:
            self._copy_to_clipboard(self._last_model_text, "Last response copied")

    def _on_clear_live_view(self, _btn: Gtk.Button) -> None:
        if self._live_box is None:
            return
        child = self._live_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._live_box.remove(child)
            child = nxt
        self._active_user_label = None
        self._active_model_label = None
        self._active_model_chips = None
        self._last_user_text = ""
        self._last_model_text = ""
        if self._copy_last_btn is not None:
            self._copy_last_btn.set_sensitive(False)

    def _on_approve_clicked(self, _btn: Gtk.Button) -> None:
        token = self._pending_token
        if not token:
            return
        if self._approve_btn is not None:
            self._approve_btn.set_sensitive(False)
        if self._cancel_btn is not None:
            self._cancel_btn.set_sensitive(False)

        def _done(resp: dict[str, Any]) -> None:
            if resp.get("ok"):
                self._show_toast("Action approved & executed")
            else:
                self._show_toast(f"Approve failed: {resp.get('error', 'unknown')}")
            if self._approve_btn is not None:
                self._approve_btn.set_sensitive(True)
            if self._cancel_btn is not None:
                self._cancel_btn.set_sensitive(True)

        self._send_ipc("confirm_pending", {"token": token}, callback=_done)

    def _on_cancel_clicked(self, _btn: Gtk.Button) -> None:
        token = self._pending_token
        if self._approve_btn is not None:
            self._approve_btn.set_sensitive(False)
        if self._cancel_btn is not None:
            self._cancel_btn.set_sensitive(False)

        def _done(resp: dict[str, Any]) -> None:
            if resp.get("ok"):
                self._show_toast("Action cancelled")
            else:
                self._show_toast(f"Cancel failed: {resp.get('error', 'unknown')}")
            if self._approve_btn is not None:
                self._approve_btn.set_sensitive(True)
            if self._cancel_btn is not None:
                self._cancel_btn.set_sensitive(True)

        extra = {"token": token} if token else None
        self._send_ipc("cancel_pending", extra, callback=_done)

    def _trigger_continue(self, session_id: str | None) -> None:
        extra = {"session_id": session_id} if session_id else None

        def _done(resp: dict[str, Any]) -> None:
            if resp.get("ok"):
                self._show_toast("Continuing conversation…")
                if self._view_stack is not None:
                    self._view_stack.set_visible_child_name("live")
            else:
                self._show_toast(f"Continue failed: {resp.get('error', 'unknown')}")

        self._send_ipc("trigger_continue", extra, callback=_done)

    # --- History tab ---

    def _refresh_history(self) -> None:
        self._send_ipc("get_history", {"limit": 20}, callback=self._render_sessions)

    def _render_sessions(self, resp: dict[str, Any]) -> None:
        if self._sessions_list is None:
            return
        child = self._sessions_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._sessions_list.remove(child)
            child = nxt
        self._session_rows.clear()

        sessions = resp.get("sessions") if isinstance(resp, dict) else None
        if not sessions:
            row = Gtk.ListBoxRow()
            lbl = Gtk.Label(label="No saved conversations yet.")
            lbl.add_css_class("dim-label")
            lbl.set_margin_top(12)
            lbl.set_margin_bottom(12)
            row.set_child(lbl)
            row.set_selectable(False)
            self._sessions_list.append(row)
            return

        for sess in sessions:
            sid = str(sess.get("id", ""))
            summary = str(sess.get("summary") or "Voice session")
            turns = int(sess.get("turn_count") or 0)
            ts = _format_ts(sess.get("started_at"))

            row = Gtk.ListBoxRow()
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            box.add_css_class("history-row")

            title = Gtk.Label(label=_truncate(summary, 64))
            title.set_xalign(0.0)
            title.set_ellipsize(Pango.EllipsizeMode.END)

            meta = Gtk.Label(label=f"{ts}  •  {turns} turn(s)  •  {sid[:8]}")
            meta.add_css_class("dim-label")
            meta.set_xalign(0.0)

            box.append(title)
            box.append(meta)
            row.set_child(box)
            self._session_rows[row] = sid
            self._sessions_list.append(row)

    def _on_session_selected(
        self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None
    ) -> None:
        if row is None or row not in self._session_rows:
            self._selected_session_id = None
            if self._continue_selected_btn is not None:
                self._continue_selected_btn.set_sensitive(False)
            return
        sid = self._session_rows[row]
        self._selected_session_id = sid
        if self._continue_selected_btn is not None:
            self._continue_selected_btn.set_sensitive(True)
        if self._history_header_label is not None:
            self._history_header_label.set_text(f"Session {sid[:8]}…")
        self._send_ipc(
            "get_history",
            {"session_id": sid, "limit": 50},
            callback=self._render_session_turns,
        )

    def _render_session_turns(self, resp: dict[str, Any]) -> None:
        if self._history_turns_box is None:
            return
        child = self._history_turns_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._history_turns_box.remove(child)
            child = nxt

        turns = resp.get("turns") if isinstance(resp, dict) else None
        if not turns:
            lbl = Gtk.Label(label="No turns recorded in this session.")
            lbl.add_css_class("dim-label")
            lbl.set_xalign(0.0)
            self._history_turns_box.append(lbl)
            return

        for turn in turns:
            role = str(turn.get("role", "model"))
            text = str(turn.get("text", ""))
            if role == "tool" and turn.get("tool_name"):
                text = f"{turn['tool_name']}: {text}"
            card, _lbl, _chips = self._create_bubble(
                role, text, include_chips=(role == "model")
            )
            self._history_turns_box.append(card)

    # --- IPC client ---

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

    def _subscribe_loop(self) -> None:
        while not self._stop:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.connect(self.socket_path)
                    sock.sendall((json.dumps({"cmd": "subscribe"}) + "\n").encode("utf-8"))
                    reader = sock.makefile("r", encoding="utf-8")
                    for line in reader:
                        if self._stop:
                            break
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            payload = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        GLib.idle_add(self._apply_status, payload)
            except OSError:
                if self._stop or not os.path.exists(self.socket_path):
                    break
                time.sleep(0.5)
        GLib.idle_add(self.quit)

    def _apply_status(self, payload: dict[str, Any]) -> bool:
        state = str(payload.get("state", "Idle"))
        detail = str(payload.get("detail", ""))
        user_tx = str(payload.get("transcript_user") or "").strip()
        model_tx = str(payload.get("transcript_model") or "").strip()
        pending_token = payload.get("pending_token")
        pending_summary = payload.get("pending_summary")
        muted = bool(payload.get("muted", False))

        self._set_state_badge(state)
        if self._detail_label is not None:
            self._detail_label.set_text(detail or state)
        if self._mute_btn is not None:
            self._mute_btn.set_label("Unmute" if muted else "Mute")
        if self._stop_btn is not None:
            self._stop_btn.set_sensitive(state not in ("Idle", "Muted"))

        # Update confirmation banner
        self._pending_token = str(pending_token) if pending_token else None
        if self._confirm_box is not None and self._confirm_summary_label is not None:
            if self._pending_token and pending_summary:
                self._confirm_summary_label.set_text(f"Confirm Action: {pending_summary}")
                self._confirm_box.set_visible(True)
                if self._approve_btn is not None:
                    self._approve_btn.set_sensitive(True)
                if self._cancel_btn is not None:
                    self._cancel_btn.set_sensitive(True)
            else:
                self._confirm_box.set_visible(False)

        # Update live transcript bubbles
        updated_live = False
        if self._live_box is not None:
            if user_tx and user_tx != self._last_user_text:
                if (
                    self._active_user_label is not None
                    and user_tx.startswith(self._last_user_text)
                    and self._last_user_text
                ):
                    self._active_user_label.set_text(user_tx)
                else:
                    card, lbl, _chips = self._create_bubble("user", user_tx, include_chips=False)
                    self._live_box.append(card)
                    self._active_user_label = lbl
                    self._active_model_label = None
                    self._active_model_chips = None
                self._last_user_text = user_tx
                updated_live = True

            if model_tx and model_tx != self._last_model_text:
                if (
                    self._active_model_label is not None
                    and model_tx.startswith(self._last_model_text)
                    and self._last_model_text
                ):
                    self._active_model_label.set_text(model_tx)
                    if self._active_model_chips is not None:
                        self._populate_copyable_chips(self._active_model_chips, model_tx)
                else:
                    card, lbl, chips = self._create_bubble("model", model_tx, include_chips=True)
                    self._live_box.append(card)
                    self._active_model_label = lbl
                    self._active_model_chips = chips
                    self._active_user_label = None
                self._last_model_text = model_tx
                if self._copy_last_btn is not None:
                    self._copy_last_btn.set_sensitive(True)
                updated_live = True

        if updated_live:
            GLib.idle_add(self._scroll_live_bottom)

        if state == "Idle":
            self._active_user_label = None
            self._active_model_label = None
            self._active_model_chips = None
            if self._view_stack is not None and self._view_stack.get_visible_child_name() == "history":
                self._refresh_history()

        return False


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: companion_window.py <ipc_socket_path>", file=sys.stderr)
        return 2
    app = CompanionApp(sys.argv[1])
    return app.run([])


if __name__ == "__main__":
    raise SystemExit(main())
