#!/usr/bin/env python3
"""Native Ubuntu Top Bar indicator (StatusNotifierItem + DBusMenu) via Gio.DBus.

Runs with system `/usr/bin/python3` (PyGObject Gio/GLib) with ZERO desktop
windows — appears exclusively in the Ubuntu GNOME Top Bar, never in the Dock
or taskbar.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

STATE_META: dict[str, tuple[str, str, str]] = {
    # state -> (icon_name, fill_color, topbar_label)
    "Idle": ("gemini-voice-idle", "#e2e8f0", ""),
    "Listening": ("gemini-voice-listening", "#22c55e", "Listening"),
    "Thinking": ("gemini-voice-thinking", "#eab308", "Thinking…"),
    "Speaking": ("gemini-voice-speaking", "#60a5fa", "Speaking"),
    "Confirming": ("gemini-voice-confirming", "#f97316", "Confirm?"),
    "Muted": ("gemini-voice-muted", "#94a3b8", "Muted"),
    "Error": ("gemini-voice-error", "#ef4444", "Error"),
}

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="XAyatanaLabel" type="s" access="read"/>
    <property name="XAyatanaLabelGuide" type="s" access="read"/>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
    <signal name="XAyatanaNewLabel">
      <arg name="label" type="s"/>
      <arg name="guide" type="s"/>
    </signal>
  </interface>
</node>
"""

DBUSMENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{sv})"/>
      <arg name="removedProps" type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg name="revision" type="u"/>
      <arg name="parent" type="i"/>
    </signal>
    <signal name="ItemActivationRequested">
      <arg name="id" type="i"/>
      <arg name="timestamp" type="u"/>
    </signal>
  </interface>
</node>
"""


def _ensure_state_icons(icon_dir: Path) -> None:
    """Write crisp 22x22 Gemini sparkle SVGs for each agent state."""
    icon_dir.mkdir(parents=True, exist_ok=True)
    for state, (icon_name, color, _label) in STATE_META.items():
        dot = ""
        if state == "Muted":
            dot = '<line x1="4" y1="20" x2="20" y2="4" stroke="#ef4444" stroke-width="2.2" stroke-linecap="round"/>'
        elif state != "Idle":
            dot = f'<circle cx="19" cy="5" r="3.2" fill="{color}"/>'
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            f'<path d="M12 2.2 C12.8 8.2 15.8 11.2 21.8 12 C15.8 12.8 12.8 15.8 12 21.8 '
            f'C11.2 15.8 8.2 12.8 2.2 12 C8.2 11.2 11.2 8.2 12 2.2 Z" fill="{color}"/>'
            f"{dot}"
            "</svg>\n"
        )
        (icon_dir / f"{icon_name}.svg").write_text(svg, encoding="utf-8")


def _format_usage_today(today: dict | None) -> str:
    if not isinstance(today, dict):
        return "Usage today: 0.0 min · 0 tok"
    dur_sec = float(today.get("duration_seconds") or 0.0)
    tokens = int(today.get("total_tokens") or 0)
    if tokens >= 1_000_000:
        tok_str = f"{tokens / 1_000_000:.1f}M"
    elif tokens >= 1_000:
        tok_str = f"{tokens / 1_000:.1f}k"
    else:
        tok_str = str(tokens)
    return f"Usage today: {dur_sec / 60.0:.1f} min · {tok_str} tok"


class TopBarIndicator:
    """Exports StatusNotifierItem + DBusMenu to Ubuntu GNOME Top Bar."""

    SNI_PATH = "/StatusNotifierItem"
    MENU_PATH = "/MenuBar"

    def __init__(self, socket_path: str) -> None:
        self.socket_path = socket_path
        self.icon_dir = Path.home() / ".cache" / "ubuntu-gemini-app" / "icons"
        _ensure_state_icons(self.icon_dir)

        self.state = "Idle"
        self.detail = "Say 'hey_jarvis' or press hotkey"
        self.pending_token: str | None = None
        self.pending_summary: str | None = None
        self.muted = False
        self.screen_sharing = False
        self.usage_today_label = "Usage today: 0.0 min · 0 tok"
        self.revision = 1
        self._stop = False

        self.loop = GLib.MainLoop()
        self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sni_info = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
        self.menu_info = Gio.DBusNodeInfo.new_for_xml(DBUSMENU_XML).interfaces[0]
        self._reg_ids: list[int] = []

    def start(self) -> int:
        self._reg_ids.append(
            self.conn.register_object(
                self.SNI_PATH,
                self.sni_info,
                self._on_sni_call,
                self._on_sni_get_prop,
                None,
            )
        )
        self._reg_ids.append(
            self.conn.register_object(
                self.MENU_PATH,
                self.menu_info,
                self._on_menu_call,
                self._on_menu_get_prop,
                None,
            )
        )

        self._register_with_watcher()

        # Re-register automatically if GNOME Shell / StatusNotifierWatcher restarts
        self.conn.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            "org.kde.StatusNotifierWatcher",
            Gio.DBusSignalFlags.NONE,
            self._on_watcher_owner_changed,
            None,
        )

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._quit)

        sub_thread = threading.Thread(target=self._subscribe_loop, daemon=True)
        sub_thread.start()

        self.loop.run()
        for rid in self._reg_ids:
            self.conn.unregister_object(rid)
        return 0

    def _quit(self) -> bool:
        self._stop = True
        self.loop.quit()
        return False

    def _register_with_watcher(self) -> None:
        try:
            self.conn.call_sync(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self.SNI_PATH,)),
                None,
                Gio.DBusCallFlags.NONE,
                3000,
                None,
            )
        except Exception:
            pass

    def _on_watcher_owner_changed(
        self, _conn, _sender, _path, _iface, _signal, params, _user_data
    ) -> None:
        _name, _old_owner, new_owner = params.unpack()
        if new_owner:
            self._register_with_watcher()

    # --- StatusNotifierItem D-Bus handlers ---

    def _current_meta(self) -> tuple[str, str, str]:
        return STATE_META.get(self.state, STATE_META["Idle"])

    def _on_sni_get_prop(self, _conn, _sender, _path, _iface, prop_name: str):
        icon_name, _color, label = self._current_meta()
        if prop_name == "Category":
            return GLib.Variant("s", "ApplicationStatus")
        if prop_name == "Id":
            return GLib.Variant("s", "ubuntu-gemini-app")
        if prop_name == "Title":
            return GLib.Variant("s", "Gemini Voice Agent")
        if prop_name == "Status":
            return GLib.Variant("s", "Active")
        if prop_name == "IconName":
            return GLib.Variant("s", icon_name)
        if prop_name == "IconThemePath":
            return GLib.Variant("s", str(self.icon_dir))
        if prop_name == "AttentionIconName":
            return GLib.Variant("s", "gemini-voice-confirming")
        if prop_name == "ItemIsMenu":
            return GLib.Variant("b", False)
        if prop_name == "Menu":
            return GLib.Variant("o", self.MENU_PATH)
        if prop_name == "ToolTip":
            body = f"Confirm: {self.pending_summary}" if self.pending_summary else self.detail
            return GLib.Variant("(sa(iiay)ss)", (icon_name, [], f"Gemini Voice ({self.state})", body))
        if prop_name == "XAyatanaLabel":
            return GLib.Variant("s", label)
        if prop_name == "XAyatanaLabelGuide":
            return GLib.Variant("s", "Listening")
        return None

    def _on_sni_call(self, _conn, _sender, _path, _iface, method: str, _params, invocation):
        if method == "Activate":
            self._send_cmd("trigger")
        elif method == "SecondaryActivate":
            self._send_cmd("toggle_mute")
        invocation.return_value(None)

    # --- DBusMenu handlers ---

    def _menu_items(self) -> dict[int, dict[str, GLib.Variant]]:
        status_text = (
            f"Confirm: {self.pending_summary}"
            if self.pending_summary
            else f"{self.state} — {self.detail}"
        )
        if len(status_text) > 58:
            status_text = status_text[:55] + "…"
        mute_label = "Unmute Microphone" if self.muted else "Mute Microphone"
        share_label = "Stop Screen Share" if self.screen_sharing else "Share Screen"
        items: dict[int, dict[str, GLib.Variant]] = {
            1: {
                "label": GLib.Variant("s", status_text),
                "enabled": GLib.Variant("b", False),
                "visible": GLib.Variant("b", True),
            },
            15: {
                "label": GLib.Variant("s", self.usage_today_label),
                "enabled": GLib.Variant("b", False),
                "visible": GLib.Variant("b", True),
            },
        }
        if self.pending_summary:
            items[10] = {
                "label": GLib.Variant("s", "✓ Approve Pending Action"),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            }
            items[11] = {
                "label": GLib.Variant("s", "✕ Cancel Pending Action"),
                "enabled": GLib.Variant("b", True),
                "visible": GLib.Variant("b", True),
            }
        items.update(
            {
                2: {
                    "type": GLib.Variant("s", "separator"),
                    "visible": GLib.Variant("b", True),
                },
                3: {
                    "label": GLib.Variant("s", "Talk Now"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                12: {
                    "label": GLib.Variant("s", "Continue Last Chat"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                13: {
                    "label": GLib.Variant("s", "Dictate Text"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                14: {
                    "label": GLib.Variant("s", "Open Activity & Captions"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                4: {
                    "label": GLib.Variant("s", mute_label),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                5: {
                    "label": GLib.Variant("s", share_label),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                6: {
                    "label": GLib.Variant("s", "Stop Conversation"),
                    "enabled": GLib.Variant("b", self.state not in ("Idle", "Muted")),
                    "visible": GLib.Variant("b", True),
                },
                7: {
                    "type": GLib.Variant("s", "separator"),
                    "visible": GLib.Variant("b", True),
                },
                16: {
                    "label": GLib.Variant("s", "Preferences…"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                8: {
                    "label": GLib.Variant("s", "Restart Voice Service"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
            }
        )
        return items

    def _build_layout_tuple(self, parent_id: int) -> tuple:
        items = self._menu_items()
        if parent_id == 0:
            children = [
                GLib.Variant("(ia{sv}av)", (item_id, props, []))
                for item_id, props in items.items()
            ]
            return (0, {"children-display": GLib.Variant("s", "submenu")}, children)
        props = items.get(parent_id, {})
        return (parent_id, props, [])

    def _on_menu_get_prop(self, _conn, _sender, _path, _iface, prop_name: str):
        if prop_name == "Version":
            return GLib.Variant("u", 3)
        if prop_name == "TextDirection":
            return GLib.Variant("s", "ltr")
        if prop_name == "Status":
            return GLib.Variant("s", "normal")
        if prop_name == "IconThemePath":
            return GLib.Variant("as", [str(self.icon_dir)])
        return None

    def _on_menu_call(self, _conn, _sender, _path, _iface, method: str, params, invocation):
        try:
            if method == "GetLayout":
                parent_id = params.unpack()[0]
                layout = self._build_layout_tuple(parent_id)
                invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, layout)))
                return
            if method == "GetGroupProperties":
                ids = params.unpack()[0]
                items = self._menu_items()
                result = [(i, items[i]) for i in ids if i in items]
                invocation.return_value(GLib.Variant("(a(ia{sv}))", (result,)))
                return
            if method == "GetProperty":
                item_id, name = params.unpack()
                val = self._menu_items().get(item_id, {}).get(name, GLib.Variant("s", ""))
                invocation.return_value(GLib.Variant("(v)", (val,)))
                return
            if method == "AboutToShow":
                invocation.return_value(GLib.Variant("(b)", (False,)))
                return
            if method == "AboutToShowGroup":
                invocation.return_value(GLib.Variant("(aiai)", ([], [])))
                return
            if method == "Event":
                item_id, event_id, _data, _ts = params.unpack()
                if event_id == "clicked":
                    self._handle_menu_click(item_id)
                invocation.return_value(None)
                return
            if method == "EventGroup":
                for item_id, event_id, _data, _ts in params.unpack()[0]:
                    if event_id == "clicked":
                        self._handle_menu_click(item_id)
                invocation.return_value(GLib.Variant("(ai)", ([],)))
                return
            invocation.return_value(None)
        except Exception as exc:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.Failed", str(exc))

    def _handle_menu_click(self, item_id: int) -> None:
        if item_id == 3:
            self._send_cmd("trigger")
        elif item_id == 4:
            self._send_cmd("toggle_mute")
        elif item_id == 5:
            self._send_cmd("toggle_screen_share")
        elif item_id == 6:
            self._send_cmd("stop")
        elif item_id == 10:
            extra = {"token": self.pending_token} if self.pending_token else None
            self._send_cmd("confirm_pending", extra)
        elif item_id == 11:
            extra = {"token": self.pending_token} if self.pending_token else None
            self._send_cmd("cancel_pending", extra)
        elif item_id == 12:
            self._send_cmd("trigger_continue")
        elif item_id == 13:
            self._send_cmd("toggle_dictation")
        elif item_id == 14:
            self._send_cmd("open_companion")
        elif item_id == 16:
            self._send_cmd("open_preferences")
        elif item_id == 8:
            subprocess.Popen(
                ["systemctl", "--user", "restart", "ubuntu-gemini-app.service"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

    # --- IPC bridge ---

    def _send_cmd(self, cmd: str, extra: dict | None = None) -> None:
        try:
            payload = {"cmd": cmd, **(extra or {})}
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(2.0)
                sock.connect(self.socket_path)
                sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        except OSError:
            pass

    def _refresh_usage_async(self) -> None:
        def _worker() -> None:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(2.0)
                    sock.connect(self.socket_path)
                    sock.sendall((json.dumps({"cmd": "status"}) + "\n").encode("utf-8"))
                    data = b""
                    while not data.endswith(b"\n"):
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                if data:
                    resp = json.loads(data.decode("utf-8"))
                    if isinstance(resp, dict) and "usage_today" in resp:
                        label = _format_usage_today(resp.get("usage_today"))
                        GLib.idle_add(self._apply_usage_label, label)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_usage_label(self, label: str) -> bool:
        if label != self.usage_today_label:
            self.usage_today_label = label
            self.revision += 1
            try:
                self.conn.emit_signal(
                    None,
                    self.MENU_PATH,
                    "com.canonical.dbusmenu",
                    "LayoutUpdated",
                    GLib.Variant("(ui)", (self.revision, 0)),
                )
            except Exception:
                pass
        return False

    def _subscribe_loop(self) -> None:
        self._refresh_usage_async()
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
        GLib.idle_add(self._quit)

    def _apply_status(self, payload: dict) -> bool:
        prev_state = self.state
        self.state = str(payload.get("state", "Idle"))
        self.detail = str(payload.get("detail", "Ready"))
        self.pending_token = payload.get("pending_token")
        self.pending_summary = payload.get("pending_summary")
        self.muted = bool(payload.get("muted", False))
        self.screen_sharing = bool(payload.get("screen_sharing", False))
        if "usage_today" in payload:
            self.usage_today_label = _format_usage_today(payload.get("usage_today"))
        elif self.state == "Idle" and prev_state != "Idle":
            self._refresh_usage_async()
        self.revision += 1

        _icon_name, _color, label = self._current_meta()
        try:
            self.conn.emit_signal(
                None, self.SNI_PATH, "org.kde.StatusNotifierItem", "NewIcon", None
            )
            self.conn.emit_signal(
                None, self.SNI_PATH, "org.kde.StatusNotifierItem", "NewToolTip", None
            )
            self.conn.emit_signal(
                None,
                self.SNI_PATH,
                "org.kde.StatusNotifierItem",
                "XAyatanaNewLabel",
                GLib.Variant("(ss)", (label, "Listening")),
            )
            self.conn.emit_signal(
                None,
                self.MENU_PATH,
                "com.canonical.dbusmenu",
                "LayoutUpdated",
                GLib.Variant("(ui)", (self.revision, 0)),
            )
        except Exception:
            pass
        return False


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: topbar_indicator.py <ipc_socket_path>", file=sys.stderr)
        return 2
    return TopBarIndicator(sys.argv[1]).start()


if __name__ == "__main__":
    raise SystemExit(main())
