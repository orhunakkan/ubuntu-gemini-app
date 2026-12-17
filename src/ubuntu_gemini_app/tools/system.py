"""Ubuntu system controls: audio devices, focus/power/battery, display, connectivity, MPRIS media, timers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from difflib import SequenceMatcher
import json
import logging
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time
from typing import Any, Callable, Literal

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin

logger = logging.getLogger(__name__)

_AUDIO_GENERIC_TOKENS = frozenset(
    {
        "headphones",
        "headphone",
        "headset",
        "earbuds",
        "earphones",
        "speakers",
        "speaker",
        "microphone",
        "mic",
        "audio",
        "output",
        "input",
        "device",
        "sink",
        "source",
    }
)

_UPOWER_STATES: dict[int, str] = {
    0: "unknown",
    1: "charging",
    2: "discharging",
    3: "empty",
    4: "fully-charged",
    5: "pending-charge",
    6: "pending-discharge",
}

_VALID_POWER_PROFILES = frozenset({"power-saver", "balanced", "performance"})
_VALID_POWER_ACTIONS = frozenset({"suspend", "reboot", "poweroff"})


def _normalize_match_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _parse_wpctl_status_devices(stdout: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse `wpctl status` output into `(outputs, inputs)` device lists."""
    outputs: list[dict[str, Any]] = []
    inputs: list[dict[str, Any]] = []
    in_audio = False
    section: str | None = None

    for raw_line in stdout.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue

        # Top-level sections in `wpctl status`: Audio, Video, Settings
        if stripped in ("Audio", "Video", "Settings"):
            in_audio = stripped == "Audio"
            section = None
            continue

        if not in_audio:
            continue

        cleaned = stripped.lstrip("│├└─ \t")
        if cleaned == "Sinks:":
            section = "sinks"
            continue
        if cleaned == "Sources:":
            section = "sources"
            continue
        if cleaned.endswith(":") and ("├─" in stripped or "└─" in stripped or not cleaned[0].isdigit()):
            section = None
            continue

        if section not in ("sinks", "sources"):
            continue

        m = re.match(r"^(\*?)\s*(\d+)\.\s+(.+?)(?:\s+\[vol:[^\]]*\])?$", cleaned)
        if not m:
            continue
        is_default = m.group(1) == "*"
        dev_id = int(m.group(2))
        desc = m.group(3).strip()
        if section == "sources" and (
            desc.lower().startswith("monitor of ") or desc.lower().endswith(".monitor")
        ):
            continue

        item: dict[str, Any] = {
            "id": dev_id,
            "name": "",
            "description": desc,
            "is_default": is_default,
            "active_port": "",
        }
        if section == "sinks":
            outputs.append(item)
        else:
            inputs.append(item)

    return outputs, inputs


def _score_audio_device(query: str, device: dict[str, Any]) -> float:
    q_raw = query.strip()
    q_norm = _normalize_match_text(q_raw)
    if not q_norm:
        return 0.0

    dev_id_str = "" if device.get("id") is None else str(device["id"]).strip()
    name_norm = _normalize_match_text(str(device.get("name") or ""))
    desc_norm = _normalize_match_text(str(device.get("description") or ""))
    port_norm = _normalize_match_text(str(device.get("active_port") or ""))

    # Exact match on id, name, or description
    if dev_id_str and q_raw == dev_id_str:
        return 1.0
    if q_norm in (name_norm, desc_norm):
        return 1.0

    # Direct substring match
    for field in (desc_norm, name_norm, port_norm):
        if field and (q_norm in field or field in q_norm):
            return 0.92

    combined = " ".join(p for p in (desc_norm, name_norm, port_norm) if p)
    combined_tokens = set(combined.split())
    q_tokens = q_norm.split()

    best = 0.0
    for field in (desc_norm, name_norm, port_norm):
        if field:
            best = max(best, SequenceMatcher(None, q_norm, field).ratio())

    if q_tokens and combined_tokens:
        def _token_match_score(tok: str) -> float:
            if tok in combined_tokens or any(
                (len(tok) >= 3 and (ct.startswith(tok) or tok.startswith(ct)))
                for ct in combined_tokens
            ):
                return 1.0
            tok_best = max(SequenceMatcher(None, tok, ct).ratio() for ct in combined_tokens)
            return tok_best if tok_best >= 0.78 else 0.0

        matched_score = sum(_token_match_score(tok) for tok in q_tokens)
        token_overlap_score = (matched_score / len(q_tokens)) * 0.9

        # Handle queries like "sony headphones" matching "Sony WH-1000XM5",
        # while preventing "bose speakers" from falsely matching generic "speaker" ports.
        specific_tokens = [t for t in q_tokens if t not in _AUDIO_GENERIC_TOKENS]
        if specific_tokens:
            spec_score = sum(_token_match_score(tok) for tok in specific_tokens)
            if spec_score == 0.0:
                return min(best, 0.35)
            spec_ratio = spec_score / len(specific_tokens)
            if spec_ratio >= 0.99:
                best = max(best, 0.85)
            else:
                best = max(best, spec_ratio * 0.75)
            best = max(best, token_overlap_score)
        else:
            best = max(best, token_overlap_score)

    return best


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
        power_supply_dir: Path | None = None,
    ) -> None:
        self._run = runner or default_command_runner
        self._on_timer_done = on_timer_done
        self._power_supply_dir = power_supply_dir or Path("/sys/class/power_supply")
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

    def _list_pactl_devices(self, kind: Literal["sinks", "sources"]) -> list[dict[str, Any]] | None:
        default_cmd = "get-default-sink" if kind == "sinks" else "get-default-source"
        def_res = self._run(["pactl", default_cmd], None)
        default_name = (
            def_res.stdout.strip().splitlines()[0].strip()
            if def_res.returncode == 0 and def_res.stdout.strip()
            else ""
        )

        res = self._run(["pactl", "--format=json", "list", kind], None)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            parsed = json.loads(res.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, list):
            return None

        devices: list[dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if kind == "sources":
                monitor_source = str(item.get("monitor_source") or "").strip()
                if name.lower().endswith(".monitor") or (
                    monitor_source and monitor_source.lower() != "n/a"
                ):
                    continue
            devices.append(
                {
                    "id": item.get("index"),
                    "name": name,
                    "description": str(item.get("description") or name),
                    "is_default": bool(default_name and name == default_name),
                    "active_port": str(item.get("active_port") or ""),
                }
            )
        return devices

    def list_audio_devices(
        self, device_type: Literal["all", "output", "input"] = "all"
    ) -> dict[str, Any]:
        dtype = (device_type or "all").strip().lower()
        if dtype not in ("all", "output", "input"):
            return {
                "status": "error",
                "error": f"Invalid device_type '{device_type}'. Use: all, output, or input.",
            }

        want_out = dtype in ("all", "output")
        want_in = dtype in ("all", "input")

        outputs: list[dict[str, Any]] | None = self._list_pactl_devices("sinks") if want_out else []
        inputs: list[dict[str, Any]] | None = self._list_pactl_devices("sources") if want_in else []

        # Fallback to `wpctl status` if pactl JSON failed for any requested category
        if outputs is None or inputs is None:
            wp_res = self._run(["wpctl", "status"], None)
            if wp_res.returncode != 0:
                return {
                    "status": "error",
                    "error": wp_res.stderr or "Failed to list audio devices via pactl and wpctl.",
                }
            wp_outputs, wp_inputs = _parse_wpctl_status_devices(wp_res.stdout)
            if outputs is None:
                outputs = wp_outputs
            if inputs is None:
                inputs = wp_inputs

        return {
            "status": "ok",
            "outputs": outputs if want_out else [],
            "inputs": inputs if want_in else [],
        }

    def set_audio_device(
        self, query: str, device_type: Literal["output", "input"] = "output"
    ) -> dict[str, Any]:
        dtype = (device_type or "output").strip().lower()
        if dtype not in ("output", "input"):
            return {
                "status": "error",
                "error": f"Invalid device_type '{device_type}'. Use: output or input.",
            }
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            return {"status": "error", "error": "Device query cannot be empty."}

        listed = self.list_audio_devices(dtype)  # type: ignore[arg-type]
        if listed.get("status") != "ok":
            return listed

        candidates = listed["outputs"] if dtype == "output" else listed["inputs"]
        if not candidates:
            return {"status": "not_found", "device_type": dtype, "available": []}

        scored = sorted(
            ((_score_audio_device(cleaned_query, dev), dev) for dev in candidates),
            key=lambda pair: -pair[0],
        )
        best_score, matched = scored[0]
        if best_score < 0.45:
            return {
                "status": "not_found",
                "device_type": dtype,
                "query": cleaned_query,
                "available": candidates,
            }

        dev_name = str(matched.get("name") or "").strip()
        dev_id = matched.get("id")
        res: CommandResult | None = None
        if dev_name:
            subcmd = "set-default-sink" if dtype == "output" else "set-default-source"
            res = self._run(["pactl", subcmd, dev_name], None)
            if res.returncode != 0 and dev_id is not None:
                res = self._run(["wpctl", "set-default", str(dev_id)], None)
        elif dev_id is not None:
            res = self._run(["wpctl", "set-default", str(dev_id)], None)
        else:
            return {"status": "error", "error": "Matched device has neither name nor numeric ID."}

        if res.returncode != 0:
            return {
                "status": "error",
                "error": res.stderr or f"Failed to switch {dtype} audio device.",
            }

        return {
            "status": "ok",
            "device_type": dtype,
            "selected": matched,
        }

    # --- GNOME Focus, Night Light, Power Profiles, Battery & Session Power ---

    def get_do_not_disturb(self) -> dict[str, Any]:
        res = self._run(
            ["gsettings", "get", "org.gnome.desktop.notifications", "show-banners"], None
        )
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to read Do Not Disturb"}
        show_banners = res.stdout.strip().lower() == "true"
        return {
            "status": "ok",
            "do_not_disturb": not show_banners,
            "show_banners": show_banners,
        }

    def set_do_not_disturb(self, enabled: bool) -> dict[str, Any]:
        dnd = bool(enabled)
        show_banners = not dnd
        res = self._run(
            [
                "gsettings",
                "set",
                "org.gnome.desktop.notifications",
                "show-banners",
                "true" if show_banners else "false",
            ],
            None,
        )
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to set Do Not Disturb"}
        return {
            "status": "ok",
            "do_not_disturb": dnd,
            "show_banners": show_banners,
        }

    def set_night_light(
        self, enabled: bool, temperature: int | None = None
    ) -> dict[str, Any]:
        res = self._run(
            [
                "gsettings",
                "set",
                "org.gnome.settings-daemon.plugins.color",
                "night-light-enabled",
                "true" if enabled else "false",
            ],
            None,
        )
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to set Night Light"}

        out: dict[str, Any] = {"status": "ok", "night_light_enabled": bool(enabled)}
        if temperature is not None:
            clamped = max(1700, min(6500, int(temperature)))
            temp_res = self._run(
                [
                    "gsettings",
                    "set",
                    "org.gnome.settings-daemon.plugins.color",
                    "night-light-temperature",
                    str(clamped),
                ],
                None,
            )
            if temp_res.returncode != 0:
                return {
                    "status": "error",
                    "error": temp_res.stderr or "Failed to set Night Light temperature",
                }
            out["temperature"] = clamped
        return out

    def _read_battery_upower(self) -> tuple[bool, dict[str, Any] | None] | None:
        res = self._run(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                "org.freedesktop.UPower",
                "--object-path",
                "/org/freedesktop/UPower/devices/DisplayDevice",
                "--method",
                "org.freedesktop.DBus.Properties.GetAll",
                "org.freedesktop.UPower.Device",
            ],
            None,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None

        text = res.stdout
        present_m = re.search(r"'IsPresent':\s*<(true|false)>", text, re.IGNORECASE)
        if not present_m:
            return None
        is_present = present_m.group(1).lower() == "true"
        if not is_present:
            return False, None

        pct_m = re.search(r"'Percentage':\s*<(?:double\s+)?([0-9.]+)>", text)
        state_m = re.search(r"'State':\s*<(?:uint32\s+)?(\d+)>", text)
        tte_m = re.search(r"'TimeToEmpty':\s*<(?:int64\s+)?(-?\d+)>", text)
        ttf_m = re.search(r"'TimeToFull':\s*<(?:int64\s+)?(-?\d+)>", text)

        state_code = int(state_m.group(1)) if state_m else 0
        return True, {
            "percentage": round(float(pct_m.group(1)), 1) if pct_m else None,
            "state": _UPOWER_STATES.get(state_code, "unknown"),
            "time_to_empty_seconds": int(tte_m.group(1)) if tte_m else 0,
            "time_to_full_seconds": int(ttf_m.group(1)) if ttf_m else 0,
            "source": "upower",
        }

    def _read_battery_sysfs(self) -> tuple[bool, dict[str, Any] | None]:
        if not self._power_supply_dir.is_dir():
            return False, None
        for bat_dir in sorted(self._power_supply_dir.glob("BAT*")):
            cap_file = bat_dir / "capacity"
            status_file = bat_dir / "status"
            if not cap_file.is_file():
                continue
            try:
                cap_raw = cap_file.read_text(encoding="utf-8").strip()
                pct = round(float(cap_raw), 1)
            except (OSError, ValueError):
                continue
            raw_status = ""
            if status_file.is_file():
                try:
                    raw_status = status_file.read_text(encoding="utf-8").strip().lower()
                except OSError:
                    raw_status = ""
            state = "fully-charged" if raw_status == "full" else (raw_status or "unknown")
            return True, {
                "percentage": pct,
                "state": state,
                "device": bat_dir.name,
                "source": "sysfs",
            }
        return False, None

    def get_power_status(self) -> dict[str, Any]:
        get_res = self._run(["powerprofilesctl", "get"], None)
        list_res = self._run(["powerprofilesctl", "list"], None)

        active_profile = get_res.stdout.strip() if get_res.returncode == 0 and get_res.stdout.strip() else None
        available_profiles: list[str] = []
        if list_res.returncode == 0:
            for line in list_res.stdout.splitlines():
                m = re.match(r"^\s{0,2}\*?\s*([a-z0-9-]+):\s*$", line)
                if m:
                    prof = m.group(1).strip()
                    if prof in _VALID_POWER_PROFILES and prof not in available_profiles:
                        available_profiles.append(prof)

        upower = self._read_battery_upower()
        if upower is not None:
            has_battery, battery = upower
        else:
            has_battery, battery = self._read_battery_sysfs()

        return {
            "status": "ok",
            "power_profile": active_profile,
            "available_profiles": available_profiles,
            "has_battery": has_battery,
            "battery": battery,
        }

    def set_power_profile(self, profile: str) -> dict[str, Any]:
        norm = re.sub(r"[\s_]+", "-", (profile or "").strip().lower())
        if norm not in _VALID_POWER_PROFILES:
            return {
                "status": "error",
                "error": (
                    f"Invalid power profile '{profile}'. "
                    "Use one of: power-saver, balanced, performance."
                ),
            }
        res = self._run(["powerprofilesctl", "set", norm], None)
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or f"Failed to set power profile '{norm}'"}
        return {"status": "ok", "power_profile": norm}

    def lock_screen(self) -> dict[str, Any]:
        res = self._run(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                "org.gnome.ScreenSaver",
                "--object-path",
                "/org/gnome/ScreenSaver",
                "--method",
                "org.gnome.ScreenSaver.Lock",
            ],
            None,
        )
        if res.returncode == 0:
            return {"status": "ok", "locked": True, "backend": "gnome-screensaver"}
        res2 = self._run(["loginctl", "lock-session"], None)
        if res2.returncode == 0:
            return {"status": "ok", "locked": True, "backend": "loginctl"}
        return {"status": "error", "error": res2.stderr or res.stderr or "Failed to lock screen"}

    def system_power_action(self, action: str) -> dict[str, Any]:
        norm = (action or "").strip().lower()
        if norm not in _VALID_POWER_ACTIONS:
            return {
                "status": "error",
                "error": f"Invalid power action '{action}'. Use one of: suspend, reboot, poweroff.",
            }
        res = self._run(["systemctl", norm], None)
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or f"Failed to run systemctl {norm}"}
        return {"status": "ok", "action": norm}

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
                name="list_audio_devices",
                description=(
                    "List available PipeWire audio output devices (speakers/headphones) and "
                    "input microphones (excluding loopback monitor sources)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "device_type": {
                            "type": "string",
                            "enum": ["all", "output", "input"],
                            "description": "Filter by 'all' (default), 'output', or 'input'.",
                        }
                    },
                },
                handler=c.list_audio_devices,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="set_audio_device",
                description=(
                    "Switch the default PipeWire audio output (speakers/headphones) or input "
                    "(microphone) by fuzzy-matching device name, description, or ID."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Device name, brand, description, or ID (e.g. 'Sony headphones', 'Yeti').",
                        },
                        "device_type": {
                            "type": "string",
                            "enum": ["output", "input"],
                            "description": "Whether to switch 'output' (default) or 'input' microphone.",
                        },
                    },
                    "required": ["query"],
                },
                handler=c.set_audio_device,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="get_do_not_disturb",
                description="Check whether Ubuntu GNOME Do Not Disturb mode is currently enabled.",
                parameters={"type": "object", "properties": {}},
                handler=c.get_do_not_disturb,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="set_do_not_disturb",
                description="Enable (true) or disable (false) Ubuntu GNOME Do Not Disturb mode.",
                parameters={
                    "type": "object",
                    "properties": {"enabled": {"type": "boolean"}},
                    "required": ["enabled"],
                },
                handler=c.set_do_not_disturb,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="set_night_light",
                description=(
                    "Enable or disable GNOME Night Light warm screen filter and optionally set "
                    "color temperature in Kelvin (1700 to 6500)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "temperature": {
                            "type": "integer",
                            "minimum": 1700,
                            "maximum": 6500,
                            "description": "Optional color temperature in Kelvin (1700–6500).",
                        },
                    },
                    "required": ["enabled"],
                },
                handler=c.set_night_light,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="get_power_status",
                description="Check current Ubuntu power profile, available profiles, and laptop battery status.",
                parameters={"type": "object", "properties": {}},
                handler=c.get_power_status,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="set_power_profile",
                description="Switch Ubuntu power profile between power-saver, balanced, and performance.",
                parameters={
                    "type": "object",
                    "properties": {
                        "profile": {
                            "type": "string",
                            "enum": ["power-saver", "balanced", "performance"],
                        }
                    },
                    "required": ["profile"],
                },
                handler=c.set_power_profile,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="lock_screen",
                description="Lock the Ubuntu GNOME desktop screen immediately.",
                parameters={"type": "object", "properties": {}},
                handler=c.lock_screen,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="system_power_action",
                description=(
                    "Suspend, reboot, or power off the Ubuntu computer (high impact — requires "
                    "explicit user confirmation)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["suspend", "reboot", "poweroff"],
                        }
                    },
                    "required": ["action"],
                },
                handler=c.system_power_action,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: f"Execute system power action: {a.get('action')}",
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
