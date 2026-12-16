"""Ubuntu system controls: volume, brightness, dark mode, Wi-Fi, Bluetooth, MPRIS media, timers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
import secrets
import shutil
import subprocess
import time
from typing import Any, Callable

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[list[str], str | None], CommandResult]


def default_command_runner(argv: list[str], stdin_text: str | None = None) -> CommandResult:
    try:
        proc = subprocess.run(
            argv,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return CommandResult(proc.returncode, proc.stdout.strip(), proc.stderr.strip())
    except FileNotFoundError:
        return CommandResult(127, "", f"Command not found: {argv[0]}")
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"Command timed out: {' '.join(argv)}")


@dataclass(slots=True)
class ActiveTimer:
    timer_id: str
    label: str
    duration_seconds: float
    ends_at: float
    task: asyncio.Task[None] | None = None


class UbuntuSystemController:
    """Executes Ubuntu GNOME / PipeWire / NetworkManager / MPRIS system controls."""

    def __init__(
        self,
        runner: CommandRunner | None = None,
        on_timer_done: Callable[[str], Any] | None = None,
    ) -> None:
        self._run = runner or default_command_runner
        self._on_timer_done = on_timer_done
        self._timers: dict[str, ActiveTimer] = {}

    # --- Audio (wpctl) ---

    def get_volume(self) -> dict[str, Any]:
        res = self._run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], None)
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to read volume"}
        match = re.search(r"Volume:\s*([0-9.]+)", res.stdout)
        if not match:
            return {"status": "error", "error": f"Unexpected wpctl output: {res.stdout}"}
        percent = round(float(match.group(1)) * 100)
        muted = "[MUTED]" in res.stdout
        return {"status": "ok", "volume_percent": percent, "muted": muted}

    def set_volume(self, percent: int) -> dict[str, Any]:
        clamped = max(0, min(100, int(percent)))
        scalar = f"{clamped / 100.0:.2f}"
        res = self._run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", scalar], None)
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to set volume"}
        return {"status": "ok", "volume_percent": clamped}

    def set_mute(self, muted: bool) -> dict[str, Any]:
        flag = "1" if muted else "0"
        res = self._run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", flag], None)
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to set mute"}
        return {"status": "ok", "muted": bool(muted)}

    # --- Display & Theme (gsettings + GNOME D-Bus) ---

    def get_dark_mode(self) -> dict[str, Any]:
        res = self._run(
            ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"], None
        )
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to read color-scheme"}
        scheme = res.stdout.strip().strip("'\"")
        return {"status": "ok", "dark_mode": scheme == "prefer-dark", "color_scheme": scheme}

    def set_dark_mode(self, enabled: bool) -> dict[str, Any]:
        scheme = "prefer-dark" if enabled else "default"
        res = self._run(
            ["gsettings", "set", "org.gnome.desktop.interface", "color-scheme", scheme], None
        )
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to set color-scheme"}
        return {"status": "ok", "dark_mode": bool(enabled), "color_scheme": scheme}

    def set_brightness(self, percent: int) -> dict[str, Any]:
        clamped = max(1, min(100, int(percent)))
        # 1. Try GNOME SettingsDaemon Power Screen D-Bus
        res = self._run(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                "org.gnome.SettingsDaemon.Power",
                "--object-path",
                "/org/gnome/SettingsDaemon/Power",
                "--method",
                "org.freedesktop.DBus.Properties.Set",
                "org.gnome.SettingsDaemon.Power.Screen",
                "Brightness",
                f"<int32 {clamped}>",
            ],
            None,
        )
        if res.returncode == 0:
            return {"status": "ok", "brightness_percent": clamped, "backend": "gnome-power-dbus"}

        # 2. Fallback to brightnessctl if installed
        if shutil.which("brightnessctl"):
            res2 = self._run(["brightnessctl", "set", f"{clamped}%"], None)
            if res2.returncode == 0:
                return {"status": "ok", "brightness_percent": clamped, "backend": "brightnessctl"}

        return {
            "status": "unsupported",
            "error": (
                "Display brightness control is unavailable on this monitor "
                f"(GNOME D-Bus: {res.stderr or 'no backlight interface'})."
            ),
        }

    # --- Connectivity (nmcli / bluetoothctl) ---

    def toggle_wifi(self, enabled: bool) -> dict[str, Any]:
        state = "on" if enabled else "off"
        res = self._run(["nmcli", "radio", "wifi", state], None)
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to toggle Wi-Fi"}
        return {"status": "ok", "wifi_enabled": bool(enabled)}

    def toggle_bluetooth(self, enabled: bool) -> dict[str, Any]:
        state = "on" if enabled else "off"
        res = self._run(["bluetoothctl", "power", state], None)
        combined = f"{res.stdout} {res.stderr}".lower()
        if "no default controller" in combined:
            return {
                "status": "unsupported",
                "error": "No Bluetooth controller available on this machine.",
            }
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to toggle Bluetooth"}
        return {"status": "ok", "bluetooth_enabled": bool(enabled)}

    def get_network_status(self) -> dict[str, Any]:
        wifi_res = self._run(["nmcli", "radio", "wifi"], None)
        dev_res = self._run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"], None
        )
        bt_res = self._run(["bluetoothctl", "show"], None)

        devices: list[dict[str, str]] = []
        if dev_res.returncode == 0:
            for line in dev_res.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 4:
                    devices.append(
                        {
                            "device": parts[0],
                            "type": parts[1],
                            "state": parts[2],
                            "connection": parts[3],
                        }
                    )

        bt_powered = None
        if bt_res.returncode == 0:
            m = re.search(r"Powered:\s*(yes|no)", bt_res.stdout, re.IGNORECASE)
            if m:
                bt_powered = m.group(1).lower() == "yes"

        return {
            "status": "ok",
            "wifi_radio": wifi_res.stdout.strip() if wifi_res.returncode == 0 else "unknown",
            "bluetooth_powered": bt_powered,
            "devices": devices,
        }

    # --- MPRIS Media Control ---

    def _list_mpris_players(self) -> list[str]:
        res = self._run(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                "org.freedesktop.DBus",
                "--object-path",
                "/org/freedesktop/DBus",
                "--method",
                "org.freedesktop.DBus.ListNames",
            ],
            None,
        )
        if res.returncode != 0:
            return []
        return re.findall(r"org\.mpris\.MediaPlayer2\.[A-Za-z0-9._-]+", res.stdout)

    def media_control(self, action: str, player: str | None = None) -> dict[str, Any]:
        normalized = action.strip().lower().replace("-", "_")
        valid_methods = {
            "play": "Play",
            "pause": "Pause",
            "play_pause": "PlayPause",
            "toggle": "PlayPause",
            "next": "Next",
            "previous": "Previous",
            "stop": "Stop",
            "now_playing": "NOW_PLAYING",
        }
        if normalized not in valid_methods:
            return {
                "status": "error",
                "error": f"Unknown media action '{action}'. Use: {', '.join(sorted(valid_methods))}",
            }

        players = self._list_mpris_players()
        if not players:
            return {"status": "noop", "message": "No active media players found via MPRIS."}

        target = players[0]
        if player:
            needle = player.lower()
            for p in players:
                if needle in p.lower():
                    target = p
                    break

        if normalized == "now_playing":
            meta = self._run(
                [
                    "gdbus",
                    "call",
                    "--session",
                    "--dest",
                    target,
                    "--object-path",
                    "/org/mpris/MediaPlayer2",
                    "--method",
                    "org.freedesktop.DBus.Properties.Get",
                    "org.mpris.MediaPlayer2.Player",
                    "Metadata",
                ],
                None,
            )
            status_res = self._run(
                [
                    "gdbus",
                    "call",
                    "--session",
                    "--dest",
                    target,
                    "--object-path",
                    "/org/mpris/MediaPlayer2",
                    "--method",
                    "org.freedesktop.DBus.Properties.Get",
                    "org.mpris.MediaPlayer2.Player",
                    "PlaybackStatus",
                ],
                None,
            )
            title_m = re.search(r"'xesam:title':\s*<'([^']*)'>", meta.stdout)
            artist_m = re.search(r"'xesam:artist':\s*<\['([^']*)'", meta.stdout)
            status_m = re.search(r"<'([^']*)'>", status_res.stdout)
            return {
                "status": "ok",
                "player": target,
                "playback_status": status_m.group(1) if status_m else "Unknown",
                "title": title_m.group(1) if title_m else "",
                "artist": artist_m.group(1) if artist_m else "",
                "all_players": players,
            }

        method = valid_methods[normalized]
        res = self._run(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                target,
                "--object-path",
                "/org/mpris/MediaPlayer2",
                "--method",
                f"org.mpris.MediaPlayer2.Player.{method}",
            ],
            None,
        )
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or f"MPRIS {method} failed"}
        return {"status": "ok", "action": normalized, "player": target}

    # --- Timers & Desktop Notifications ---

    async def set_timer(self, seconds: int, label: str = "Timer") -> dict[str, Any]:
        secs = int(seconds)
        if secs <= 0:
            return {"status": "error", "error": "Timer duration must be greater than 0 seconds."}
        timer_id = f"tmr_{secrets.token_hex(3)}"
        ends_at = time.time() + secs

        async def _countdown() -> None:
            try:
                await asyncio.sleep(secs)
                self._run(
                    [
                        "notify-send",
                        "--app-name=Gemini Voice Agent",
                        f"Timer Complete: {label}",
                        f"Your {secs}-second timer '{label}' has finished.",
                    ],
                    None,
                )
                if self._on_timer_done is not None:
                    cb_res = self._on_timer_done(label)
                    if asyncio.iscoroutine(cb_res):
                        await cb_res
            except asyncio.CancelledError:
                pass
            finally:
                self._timers.pop(timer_id, None)

        task = asyncio.create_task(_countdown())
        self._timers[timer_id] = ActiveTimer(
            timer_id=timer_id,
            label=label,
            duration_seconds=secs,
            ends_at=ends_at,
            task=task,
        )
        return {
            "status": "ok",
            "timer_id": timer_id,
            "label": label,
            "seconds": secs,
        }

    def list_timers(self) -> dict[str, Any]:
        now = time.time()
        items = [
            {
                "timer_id": t.timer_id,
                "label": t.label,
                "remaining_seconds": max(0, int(round(t.ends_at - now))),
            }
            for t in self._timers.values()
        ]
        return {"status": "ok", "timers": items}

    def cancel_timer(self, timer_id: str | None = None) -> dict[str, Any]:
        if not self._timers:
            return {"status": "noop", "message": "No active timers."}
        tid = timer_id or list(self._timers.keys())[-1]
        timer = self._timers.pop(tid, None)
        if timer is None:
            return {"status": "error", "error": f"Timer '{tid}' not found."}
        if timer.task and not timer.task.done():
            timer.task.cancel()
        return {"status": "cancelled", "timer_id": tid, "label": timer.label}


class UbuntuSystemPlugin(ToolPlugin):
    """Exposes Ubuntu audio, display, connectivity, media, and timer controls."""

    name = "ubuntu_system"

    def __init__(self, controller: UbuntuSystemController | None = None) -> None:
        self.controller = controller or UbuntuSystemController()

    def get_tools(self) -> list[ToolDefinition]:
        c = self.controller
        return [
            ToolDefinition(
                name="get_volume",
                description="Get the current system speaker volume percentage and mute status.",
                parameters={"type": "object", "properties": {}},
                handler=c.get_volume,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="set_volume",
                description="Set system speaker volume to a percentage between 0 and 100.",
                parameters={
                    "type": "object",
                    "properties": {
                        "percent": {"type": "integer", "minimum": 0, "maximum": 100}
                    },
                    "required": ["percent"],
                },
                handler=c.set_volume,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="set_mute",
                description="Mute or unmute system audio output.",
                parameters={
                    "type": "object",
                    "properties": {"muted": {"type": "boolean"}},
                    "required": ["muted"],
                },
                handler=c.set_mute,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="set_dark_mode",
                description="Switch Ubuntu GNOME between dark mode (true) and light mode (false).",
                parameters={
                    "type": "object",
                    "properties": {"enabled": {"type": "boolean"}},
                    "required": ["enabled"],
                },
                handler=c.set_dark_mode,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="set_brightness",
                description="Set display brightness percentage (1 to 100) via GNOME D-Bus.",
                parameters={
                    "type": "object",
                    "properties": {
                        "percent": {"type": "integer", "minimum": 1, "maximum": 100}
                    },
                    "required": ["percent"],
                },
                handler=c.set_brightness,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="toggle_wifi",
                description="Turn Wi-Fi on (true) or off (false).",
                parameters={
                    "type": "object",
                    "properties": {"enabled": {"type": "boolean"}},
                    "required": ["enabled"],
                },
                handler=c.toggle_wifi,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="toggle_bluetooth",
                description="Turn Bluetooth on (true) or off (false).",
                parameters={
                    "type": "object",
                    "properties": {"enabled": {"type": "boolean"}},
                    "required": ["enabled"],
                },
                handler=c.toggle_bluetooth,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="get_network_status",
                description="Inspect Wi-Fi, Bluetooth, and active network connections.",
                parameters={"type": "object", "properties": {}},
                handler=c.get_network_status,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="media_control",
                description=(
                    "Control media playback across Spotify, Chrome/YouTube Music, VLC, etc. "
                    "Actions: play, pause, play_pause, next, previous, stop, now_playing."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "play",
                                "pause",
                                "play_pause",
                                "next",
                                "previous",
                                "stop",
                                "now_playing",
                            ],
                        },
                        "player": {
                            "type": "string",
                            "description": "Optional player filter (e.g. 'spotify', 'chromium').",
                        },
                    },
                    "required": ["action"],
                },
                handler=c.media_control,
                risk_tier=lambda args: (
                    RiskTier.READ if str(args.get("action", "")).lower() == "now_playing" else RiskTier.SAFE_MUTATE
                ),
            ),
            ToolDefinition(
                name="set_timer",
                description="Start a countdown timer that triggers a desktop notification when finished.",
                parameters={
                    "type": "object",
                    "properties": {
                        "seconds": {"type": "integer", "minimum": 1},
                        "label": {"type": "string", "description": "Short label for the timer."},
                    },
                    "required": ["seconds"],
                },
                handler=c.set_timer,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="list_timers",
                description="List active countdown timers and remaining seconds.",
                parameters={"type": "object", "properties": {}},
                handler=c.list_timers,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="cancel_timer",
                description="Cancel a running timer by timer_id (or the latest timer if omitted).",
                parameters={
                    "type": "object",
                    "properties": {"timer_id": {"type": "string"}},
                },
                handler=c.cancel_timer,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
