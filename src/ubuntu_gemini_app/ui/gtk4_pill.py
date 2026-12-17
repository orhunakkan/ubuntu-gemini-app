#!/usr/bin/env python3
"""Lightweight GTK4 floating status pill for ubuntu-gemini-app.

Executed with system `/usr/bin/python3` so it uses Ubuntu's native PyGObject + GTK4
bindings without requiring compiled GObject wheels inside the uv Python 3.12 venv.
"""

from __future__ import annotations

import json
import socket
import sys
import threading

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

STATE_COLORS = {
    "Idle": "#64748b",
    "Listening": "#22c55e",
    "Thinking": "#eab308",
    "Speaking": "#3b82f6",
    "Confirming": "#f97316",
    "Muted": "#94a3b8",
    "Error": "#ef4444",
}

CSS = b"""
window.pill-window {
    background-color: rgba(17, 24, 39, 0.92);
    border-radius: 999px;
    border: 1px solid rgba(255, 255, 255, 0.14);
}
label.state-label {
    color: #f8fafc;
    font-weight: 700;
    font-size: 13px;
}
label.detail-label {
    color: #cbd5e1;
    font-size: 12px;
}
button.pill-btn {
    background: rgba(255, 255, 255, 0.10);
    color: #f8fafc;
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
    border: none;
}
button.pill-btn:hover {
    background: rgba(255, 255, 255, 0.22);
}
"""


class GeminiPillApp(Gtk.Application):
    def __init__(self, socket_path: str) -> None:
        super().__init__(application_id="io.github.ubuntu_gemini_app.Indicator")
        self.socket_path = socket_path
        self._stop = False
        self._dot_label: Gtk.Label | None = None
        self._state_label: Gtk.Label | None = None
        self._detail_label: Gtk.Label | None = None
        self._mute_btn: Gtk.Button | None = None
        self._ptt_down: bool = False

    def do_activate(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        win = Gtk.ApplicationWindow(application=self)
        win.set_title("Gemini Voice")
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_default_size(410, 48)
        win.add_css_class("pill-window")

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(14)
        box.set_margin_end(12)

        self._dot_label = Gtk.Label(label="●")
        self._state_label = Gtk.Label(label="Idle")
        self._state_label.add_css_class("state-label")

        self._detail_label = Gtk.Label(label="Say wake word or press hotkey")
        self._detail_label.add_css_class("detail-label")
        self._detail_label.set_ellipsize(3)  # Pango.EllipsizeMode.END
        self._detail_label.set_max_width_chars(34)
        self._detail_label.set_hexpand(True)
        self._detail_label.set_xalign(0.0)

        talk_btn = Gtk.Button(label="Talk")
        talk_btn.add_css_class("pill-btn")
        talk_btn.connect("clicked", lambda *_: self._send_cmd("trigger"))

        ptt_btn = Gtk.Button(label="PTT")
        ptt_btn.add_css_class("pill-btn")
        ptt_btn.set_tooltip_text("Hold to Talk (Push-to-Talk)")
        ptt_gesture = Gtk.GestureClick.new()
        ptt_gesture.set_button(1)
        ptt_gesture.connect("pressed", self._on_ptt_pressed)
        ptt_gesture.connect("released", self._on_ptt_released)
        ptt_gesture.connect("stopped", self._on_ptt_released)
        ptt_btn.add_controller(ptt_gesture)

        self._mute_btn = Gtk.Button(label="Mute")
        self._mute_btn.add_css_class("pill-btn")
        self._mute_btn.connect("clicked", lambda *_: self._send_cmd("toggle_mute"))

        stop_btn = Gtk.Button(label="Stop")
        stop_btn.add_css_class("pill-btn")
        stop_btn.connect("clicked", lambda *_: self._send_cmd("stop"))

        for widget in (
            self._dot_label,
            self._state_label,
            self._detail_label,
            talk_btn,
            ptt_btn,
            self._mute_btn,
            stop_btn,
        ):
            box.append(widget)

        win.set_child(box)
        win.present()

        thread = threading.Thread(target=self._subscribe_loop, daemon=True)
        thread.start()

    def _on_ptt_pressed(self, _gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float) -> None:
        if not self._ptt_down:
            self._ptt_down = True
            self._send_cmd("ptt_press")

    def _on_ptt_released(self, *_args) -> None:
        if self._ptt_down:
            self._ptt_down = False
            self._send_cmd("ptt_release")

    def _send_cmd(self, cmd: str) -> None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(2.0)
                sock.connect(self.socket_path)
                sock.sendall((json.dumps({"cmd": cmd}) + "\n").encode("utf-8"))
        except OSError:
            pass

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
                break
        GLib.idle_add(self.quit)

    def _apply_status(self, payload: dict) -> bool:
        state = str(payload.get("state", "Idle"))
        detail = str(payload.get("detail", ""))
        pending_summary = payload.get("pending_summary")
        muted = bool(payload.get("muted", False))

        color = STATE_COLORS.get(state, "#64748b")
        if self._dot_label is not None:
            self._dot_label.set_markup(f'<span foreground="{color}" size="large">●</span>')
        if self._state_label is not None:
            self._state_label.set_text(state)
        if self._detail_label is not None:
            text = f"Confirm: {pending_summary}" if pending_summary else detail
            self._detail_label.set_text(text or "Ready")
        if self._mute_btn is not None:
            self._mute_btn.set_label("Unmute" if muted else "Mute")
        return False


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: gtk4_pill.py <ipc_socket_path>", file=sys.stderr)
        return 2
    app = GeminiPillApp(sys.argv[1])
    return app.run([])


if __name__ == "__main__":
    raise SystemExit(main())
