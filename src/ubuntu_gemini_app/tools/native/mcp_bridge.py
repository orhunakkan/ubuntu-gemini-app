"""Optional MCP Client bridge: loads local MCP servers from config.toml into ToolRegistry."""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass, field
import logging
from pathlib import Path
import tomllib
from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolRegistry

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class MCPServerConfig:
    """Configuration for one stdio MCP server defined in config.toml."""

    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    default_risk_tier: RiskTier = RiskTier.CONFIRM_REQUIRED


def load_mcp_server_configs(config_path: Path) -> list[MCPServerConfig]:
    """Parse `[mcp_servers.<name>]` entries from a TOML file if it exists."""
    if not config_path.is_file():
        return []
    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    servers_tbl = raw.get("mcp_servers", {})
    if not isinstance(servers_tbl, dict):
        return []

    configs: list[MCPServerConfig] = []
    for name, entry in servers_tbl.items():
        if not isinstance(entry, dict) or not entry.get("command"):
            continue
        tier_str = str(entry.get("risk_tier", "CONFIRM_REQUIRED")).upper()
        try:
            risk = RiskTier(tier_str)
        except ValueError:
            risk = RiskTier.CONFIRM_REQUIRED
        configs.append(
            MCPServerConfig(
                name=str(name),
                command=str(entry["command"]),
                args=[str(a) for a in entry.get("args", [])],
                env={str(k): str(v) for k, v in (entry.get("env") or {}).items()},
                default_risk_tier=risk,
            )
        )
    return configs


class MCPBridgeManager:
    """Connects to configured stdio MCP servers and exposes their tools in ToolRegistry."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self._stack = AsyncExitStack()
        self._sessions: dict[str, Any] = {}

    async def connect_and_register(self, registry: ToolRegistry) -> list[str]:
        """Connect to every configured MCP server and register its discovered tools."""
        configs = load_mcp_server_configs(self.config_path)
        if not configs:
            return []

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        registered_names: list[str] = []
        for cfg in configs:
            try:
                params = StdioServerParameters(
                    command=cfg.command,
                    args=cfg.args,
                    env=cfg.env or None,
                )
                read_stream, write_stream = await self._stack.enter_async_context(
                    stdio_client(params)
                )
                session = await self._stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )
                await session.initialize()
                self._sessions[cfg.name] = session

                tools_resp = await session.list_tools()
                for remote_tool in getattr(tools_resp, "tools", []) or []:
                    namespaced = f"mcp_{cfg.name}_{remote_tool.name}"
                    schema = getattr(remote_tool, "inputSchema", None) or {
                        "type": "object",
                        "properties": {},
                    }
                    desc = getattr(remote_tool, "description", "") or f"MCP tool {remote_tool.name}"
                    annotations = getattr(remote_tool, "annotations", None)
                    is_read_only = bool(getattr(annotations, "readOnlyHint", False))
                    risk = RiskTier.READ if is_read_only else cfg.default_risk_tier

                    async def _call_remote(
                        _sess=session,
                        _tool_name=remote_tool.name,
                        **kwargs: Any,
                    ) -> dict[str, Any]:
                        result = await _sess.call_tool(_tool_name, arguments=kwargs)
                        texts = [
                            getattr(c, "text", str(c))
                            for c in (getattr(result, "content", []) or [])
                        ]
                        return {
                            "status": "error" if getattr(result, "isError", False) else "ok",
                            "content": "\n".join(texts),
                        }

                    registry.register(
                        ToolDefinition(
                            name=namespaced,
                            description=f"[MCP:{cfg.name}] {desc}",
                            parameters=schema,
                            handler=_call_remote,
                            risk_tier=risk,
                            summary_builder=lambda a, _n=namespaced: f"Run MCP tool '{_n}' with {a}",
                        )
                    )
                    registered_names.append(namespaced)
            except Exception as exc:
                logger.warning("Failed connecting to MCP server '%s': %s", cfg.name, exc)
        return registered_names

    async def close(self) -> None:
        await self._stack.aclose()
        self._sessions.clear()
