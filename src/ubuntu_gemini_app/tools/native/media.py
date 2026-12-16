"""Starter Native Adapter 2: MPRIS Media Controller (Spotify, Chrome/YouTube Music, VLC)."""

from __future__ import annotations

import re
from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin
from ubuntu_gemini_app.tools.system import CommandRunner, default_command_runner


class MPRISMediaPlugin(ToolPlugin):
    """Rich MPRIS D-Bus inspection and playback controls across desktop media players."""

    name = "native_mpris_media"

    def __init__(self, runner: CommandRunner | None = None) -> None:
        self._run = runner or default_command_runner

    def _players(self) -> list[str]:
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

    def _pick_player(self, player: str | None = None) -> str | None:
        players = self._players()
        if not players:
            return None
        if player:
            needle = player.lower()
            for p in players:
                if needle in p.lower():
                    return p
        return players[0]

    def media_list_players(self) -> dict[str, Any]:
        players = self._players()
        return {
            "status": "ok",
            "count": len(players),
            "players": [
                {
                    "bus_name": p,
                    "short_name": p.removeprefix("org.mpris.MediaPlayer2."),
                }
                for p in players
            ],
        }

    def media_seek(self, offset_seconds: int, player: str | None = None) -> dict[str, Any]:
        target = self._pick_player(player)
        if not target:
            return {"status": "noop", "message": "No active MPRIS media player found."}
        microseconds = int(offset_seconds) * 1_000_000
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
                "org.mpris.MediaPlayer2.Player.Seek",
                str(microseconds),
            ],
            None,
        )
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Seek failed"}
        return {"status": "ok", "player": target, "offset_seconds": int(offset_seconds)}

    def media_set_player_volume(
        self, percent: int, player: str | None = None
    ) -> dict[str, Any]:
        target = self._pick_player(player)
        if not target:
            return {"status": "noop", "message": "No active MPRIS media player found."}
        clamped = max(0, min(100, int(percent)))
        scalar = clamped / 100.0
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
                "org.freedesktop.DBus.Properties.Set",
                "org.mpris.MediaPlayer2.Player",
                "Volume",
                f"<double {scalar:.2f}>",
            ],
            None,
        )
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to set player volume"}
        return {"status": "ok", "player": target, "volume_percent": clamped}

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="media_list_players",
                description="List all active desktop media players controllable via MPRIS (Spotify, Chrome, VLC, etc.).",
                parameters={"type": "object", "properties": {}},
                handler=self.media_list_players,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="media_seek",
                description="Seek forward (positive seconds) or backward (negative seconds) in the active media player.",
                parameters={
                    "type": "object",
                    "properties": {
                        "offset_seconds": {"type": "integer"},
                        "player": {"type": "string"},
                    },
                    "required": ["offset_seconds"],
                },
                handler=self.media_seek,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="media_set_player_volume",
                description="Set playback volume (0-100%) on a specific MPRIS media player without changing system volume.",
                parameters={
                    "type": "object",
                    "properties": {
                        "percent": {"type": "integer", "minimum": 0, "maximum": 100},
                        "player": {"type": "string"},
                    },
                    "required": ["percent"],
                },
                handler=self.media_set_player_volume,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
