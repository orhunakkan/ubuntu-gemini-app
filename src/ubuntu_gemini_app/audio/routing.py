"""Smart PipeWire audio environment controller: headphone detection & media auto-ducking."""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from ubuntu_gemini_app.tools.system import CommandRunner, default_command_runner

logger = logging.getLogger(__name__)

HEADPHONE_INDICATORS: tuple[str, ...] = (
    "headphone",
    "headset",
    "handsfree",
    "a2dp",
    "bluez",
    "earbuds",
    "earphone",
)

_AGENT_STREAM_INDICATORS: tuple[str, ...] = (
    "pacat",
    "ubuntu-gemini-app",
    "ubuntu_gemini",
    "echo-cancel",
)


def _contains_headphone_indicator(text: str) -> str | None:
    lower = (text or "").lower()
    for token in HEADPHONE_INDICATORS:
        if token in lower:
            return token
    return None


def _parse_plain_sinks(stdout: str) -> list[dict[str, Any]]:
    """Parse `pactl list sinks` plain text output into normalized sink dicts."""
    sinks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_ports = False

    for raw_line in stdout.splitlines():
        line = raw_line.rstrip()
        if line.startswith("Sink #"):
            if current is not None:
                sinks.append(current)
            current = {
                "name": "",
                "description": "",
                "active_port": "",
                "ports": {},
                "properties": {},
            }
            in_ports = False
            continue
        if current is None:
            continue

        stripped = line.strip()
        if stripped.startswith("Name:"):
            current["name"] = stripped.split(":", 1)[1].strip()
            in_ports = False
        elif stripped.startswith("Description:"):
            current["description"] = stripped.split(":", 1)[1].strip()
            in_ports = False
        elif stripped.startswith("Active Port:"):
            current["active_port"] = stripped.split(":", 1)[1].strip()
            in_ports = False
        elif stripped == "Ports:":
            in_ports = True
        elif stripped.startswith("Properties:") or stripped.startswith("Formats:"):
            in_ports = False
        elif in_ports and ":" in stripped:
            port_name, port_desc = stripped.split(":", 1)
            current["ports"][port_name.strip()] = port_desc.strip()
        elif "=" in stripped:
            k, v = stripped.split("=", 1)
            key = k.strip()
            val = v.strip().strip('"')
            current["properties"][key] = val

    if current is not None:
        sinks.append(current)
    return sinks


def _extract_volume_percent_from_json(volume_obj: Any) -> int | None:
    if not isinstance(volume_obj, dict):
        return None
    percents: list[int] = []
    for ch_data in volume_obj.values():
        if isinstance(ch_data, dict):
            vp = str(ch_data.get("value_percent") or "")
            m = re.search(r"(\d+)\s*%", vp)
            if m:
                percents.append(int(m.group(1)))
    if not percents:
        return None
    return max(percents)


def _parse_plain_sink_inputs(stdout: str) -> list[dict[str, Any]]:
    """Parse `pactl list sink-inputs` plain text output into normalized dicts."""
    streams: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for raw_line in stdout.splitlines():
        line = raw_line.rstrip()
        m_idx = re.match(r"^Sink Input #(\d+)", line)
        if m_idx:
            if current is not None:
                streams.append(current)
            current = {
                "index": int(m_idx.group(1)),
                "volume_percent": None,
                "properties": {},
            }
            continue
        if current is None:
            continue

        stripped = line.strip()
        if stripped.startswith("Volume:"):
            percents = [int(p) for p in re.findall(r"(\d+)\s*%", stripped)]
            if percents:
                current["volume_percent"] = max(percents)
        elif "=" in stripped:
            k, v = stripped.split("=", 1)
            current["properties"][k.strip()] = v.strip().strip('"')

    if current is not None:
        streams.append(current)
    return streams


class AudioEnvironmentController:
    """Detects headphones for full-duplex mode and auto-ducks/pauses media during sessions."""

    def __init__(self, runner: CommandRunner | None = None) -> None:
        self._run = runner or default_command_runner
        self._ducked_streams: dict[int, int] = {}
        self._paused_players: list[str] = []

    def _list_sinks(self) -> list[dict[str, Any]] | None:
        json_res = self._run(["pactl", "--format=json", "list", "sinks"], None)
        if json_res.returncode == 0 and json_res.stdout:
            try:
                parsed = json.loads(json_res.stdout)
                if isinstance(parsed, list):
                    normalized: list[dict[str, Any]] = []
                    for item in parsed:
                        if not isinstance(item, dict):
                            continue
                        ports_map: dict[str, str] = {}
                        for p in item.get("ports") or []:
                            if isinstance(p, dict) and p.get("name"):
                                ports_map[str(p["name"])] = (
                                    f"{p.get('description', '')} {p.get('type', '')}".strip()
                                )
                        normalized.append(
                            {
                                "name": str(item.get("name") or ""),
                                "description": str(item.get("description") or ""),
                                "active_port": str(item.get("active_port") or ""),
                                "ports": ports_map,
                                "properties": dict(item.get("properties") or {}),
                            }
                        )
                    return normalized
            except json.JSONDecodeError:
                pass

        text_res = self._run(["pactl", "list", "sinks"], None)
        if text_res.returncode != 0:
            return None
        return _parse_plain_sinks(text_res.stdout)

    def detect_headphones(self) -> tuple[bool, str]:
        """Inspect default PipeWire/PulseAudio sink to detect headphones or BT headsets."""
        def_res = self._run(["pactl", "get-default-sink"], None)
        if def_res.returncode != 0 or not def_res.stdout.strip():
            return False, "pactl unavailable"

        default_sink = def_res.stdout.strip().splitlines()[0].strip()

        sinks = self._list_sinks()
        target_sink: dict[str, Any] | None = None
        if sinks:
            for sink in sinks:
                if sink.get("name") == default_sink:
                    target_sink = sink
                    break

        if target_sink is not None:
            active_port = str(target_sink.get("active_port") or "")
            ports = target_sink.get("ports") or {}
            active_port_desc = str(ports.get(active_port, "")) if active_port else ""
            props = target_sink.get("properties") or {}
            form_factor = str(props.get("device.form_factor") or "")
            sink_name = str(target_sink.get("name") or default_sink)
            sink_desc = str(target_sink.get("description") or "")

            for label, value in (
                ("active_port", active_port),
                ("port_description", active_port_desc),
                ("device.form_factor", form_factor),
                ("sink_name", sink_name),
                ("sink_description", sink_desc),
            ):
                hit = _contains_headphone_indicator(value)
                if hit:
                    return True, f"{label} matched '{hit}' ({value})"

            port_info = active_port or form_factor or sink_name
            return False, f"speaker/output sink active ({port_info})"

        # Fallback: inspect default sink name directly if list sinks was unavailable
        hit = _contains_headphone_indicator(default_sink)
        if hit:
            return True, f"default sink matched '{hit}' ({default_sink})"
        return False, f"default sink '{default_sink}'"

    def resolve_echo_protection(
        self,
        configured_mode: str,
        auto_detect: bool,
    ) -> tuple[str, str]:
        """Resolve effective echo protection mode without overriding explicit settings."""
        if configured_mode != "auto" or not auto_detect:
            return configured_mode, "explicit config"
        is_headphones, reason = self.detect_headphones()
        if is_headphones:
            return "off", f"headphones detected -> full-duplex ({reason})"
        return "auto", f"speakers active -> AEC + RMS gate ({reason})"

    def _list_sink_inputs(self) -> list[dict[str, Any]]:
        json_res = self._run(["pactl", "--format=json", "list", "sink-inputs"], None)
        if json_res.returncode == 0 and json_res.stdout:
            try:
                parsed = json.loads(json_res.stdout)
                if isinstance(parsed, list):
                    normalized: list[dict[str, Any]] = []
                    for item in parsed:
                        if not isinstance(item, dict) or "index" not in item:
                            continue
                        normalized.append(
                            {
                                "index": int(item["index"]),
                                "volume_percent": _extract_volume_percent_from_json(
                                    item.get("volume")
                                ),
                                "properties": dict(item.get("properties") or {}),
                            }
                        )
                    return normalized
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

        text_res = self._run(["pactl", "list", "sink-inputs"], None)
        if text_res.returncode != 0:
            return []
        return _parse_plain_sink_inputs(text_res.stdout)

    @staticmethod
    def _is_agent_stream(properties: dict[str, Any]) -> bool:
        app_name = str(properties.get("application.name") or "").lower()
        app_binary = str(properties.get("application.process.binary") or "").lower()
        node_name = str(properties.get("node.name") or "").lower()
        media_name = str(properties.get("media.name") or "").lower()
        pid = str(properties.get("application.process.id") or "").strip()

        combined = " ".join((app_name, app_binary, node_name, media_name))
        if any(marker in combined for marker in _AGENT_STREAM_INDICATORS):
            return True

        if app_binary.startswith("python"):
            if pid and pid == str(os.getpid()):
                return True
            if any(tok in combined for tok in ("gemini", "sounddevice", "portaudio")):
                return True

        return False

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

    def duck_other_streams(self, mode: str, duck_percent: int) -> dict[str, Any]:
        """Duck non-agent PipeWire streams or pause playing MPRIS media players."""
        normalized_mode = (mode or "off").strip().lower()
        clamped_pct = max(0, min(100, int(duck_percent)))

        if normalized_mode == "off":
            return {"status": "noop", "mode": "off"}

        if normalized_mode == "duck":
            streams = self._list_sink_inputs()
            ducked_now: dict[int, int] = {}
            for stream in streams:
                idx = int(stream["index"])
                props = stream.get("properties") or {}
                if self._is_agent_stream(props):
                    continue
                orig_vol = stream.get("volume_percent")
                if orig_vol is None or orig_vol <= clamped_pct:
                    continue
                res = self._run(
                    ["pactl", "set-sink-input-volume", str(idx), f"{clamped_pct}%"],
                    None,
                )
                if res.returncode == 0:
                    if idx not in self._ducked_streams:
                        self._ducked_streams[idx] = int(orig_vol)
                    ducked_now[idx] = int(orig_vol)
            return {
                "status": "ok",
                "mode": "duck",
                "duck_percent": clamped_pct,
                "ducked_count": len(ducked_now),
                "ducked_streams": ducked_now,
            }

        if normalized_mode == "pause":
            players = self._list_mpris_players()
            paused_now: list[str] = []
            for player in players:
                status_res = self._run(
                    [
                        "gdbus",
                        "call",
                        "--session",
                        "--dest",
                        player,
                        "--object-path",
                        "/org/mpris/MediaPlayer2",
                        "--method",
                        "org.freedesktop.DBus.Properties.Get",
                        "org.mpris.MediaPlayer2.Player",
                        "PlaybackStatus",
                    ],
                    None,
                )
                if status_res.returncode != 0:
                    continue
                if "'Playing'" in status_res.stdout or '"Playing"' in status_res.stdout:
                    pause_res = self._run(
                        [
                            "gdbus",
                            "call",
                            "--session",
                            "--dest",
                            player,
                            "--object-path",
                            "/org/mpris/MediaPlayer2",
                            "--method",
                            "org.mpris.MediaPlayer2.Player.Pause",
                        ],
                        None,
                    )
                    if pause_res.returncode == 0:
                        if player not in self._paused_players:
                            self._paused_players.append(player)
                        paused_now.append(player)
            return {
                "status": "ok",
                "mode": "pause",
                "paused_count": len(paused_now),
                "paused_players": paused_now,
            }

        return {"status": "noop", "mode": normalized_mode}

    def restore_other_streams(self) -> None:
        """Restore exact prior sink-input volumes and resume paused MPRIS players."""
        for idx, orig_vol in list(self._ducked_streams.items()):
            try:
                self._run(
                    ["pactl", "set-sink-input-volume", str(idx), f"{orig_vol}%"],
                    None,
                )
            except Exception as exc:
                logger.debug("Failed to restore sink-input #%d: %s", idx, exc)
        self._ducked_streams.clear()

        for player in list(self._paused_players):
            try:
                self._run(
                    [
                        "gdbus",
                        "call",
                        "--session",
                        "--dest",
                        player,
                        "--object-path",
                        "/org/mpris/MediaPlayer2",
                        "--method",
                        "org.mpris.MediaPlayer2.Player.Play",
                    ],
                    None,
                )
            except Exception as exc:
                logger.debug("Failed to resume MPRIS player %s: %s", player, exc)
        self._paused_players.clear()
