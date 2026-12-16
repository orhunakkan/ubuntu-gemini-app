"""Pluggable native app adapters and optional local MCP client bridge."""

from __future__ import annotations

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.tools.native.mcp_bridge import MCPBridgeManager, load_mcp_server_configs
from ubuntu_gemini_app.tools.native.media import MPRISMediaPlugin
from ubuntu_gemini_app.tools.native.terminal import TerminalRunnerPlugin
from ubuntu_gemini_app.tools.native.ubuntu_apps import UbuntuAppsUtilityPlugin
from ubuntu_gemini_app.tools.registry import ToolRegistry


def register_native_plugins(registry: ToolRegistry, settings: Settings) -> None:
    """Register all starter native adapters into the ToolRegistry."""
    registry.register_plugin(TerminalRunnerPlugin())
    registry.register_plugin(MPRISMediaPlugin())
    registry.register_plugin(UbuntuAppsUtilityPlugin())


__all__ = [
    "MCPBridgeManager",
    "MPRISMediaPlugin",
    "TerminalRunnerPlugin",
    "UbuntuAppsUtilityPlugin",
    "load_mcp_server_configs",
    "register_native_plugins",
]
