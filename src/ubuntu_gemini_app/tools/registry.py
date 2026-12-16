"""Tool schema generation, plugin interface, and safety-gated routing."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import inspect
import logging
from typing import Any, Callable

from google.genai import types

from ubuntu_gemini_app.safety.gate import RiskTier, SafetyGate

logger = logging.getLogger(__name__)


RiskResolver = Callable[[dict[str, Any]], RiskTier]
SummaryBuilder = Callable[[dict[str, Any]], str]


@dataclass(slots=True)
class ToolDefinition:
    """Metadata and execution handler for a single agent tool."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    risk_tier: RiskTier | RiskResolver = RiskTier.READ
    summary_builder: SummaryBuilder | None = None
    non_blocking: bool = True

    def resolve_risk(self, args: dict[str, Any]) -> RiskTier:
        if callable(self.risk_tier):
            return self.risk_tier(args)
        return self.risk_tier

    def describe_action(self, args: dict[str, Any]) -> str:
        if self.summary_builder is not None:
            return self.summary_builder(args)
        arg_text = ", ".join(f"{k}={v!r}" for k, v in args.items())
        return f"{self.name}({arg_text})"

    def to_function_declaration(self) -> types.FunctionDeclaration:
        """Convert to a current google-genai FunctionDeclaration."""
        behavior = types.Behavior.NON_BLOCKING if self.non_blocking else types.Behavior.BLOCKING
        return types.FunctionDeclaration(
            name=self.name,
            description=self.description,
            parameters_json_schema=self.parameters,
            behavior=behavior,
        )


class ToolPlugin(ABC):
    """Base interface for pluggable tool modules and native app adapters."""

    name: str = "unnamed_plugin"

    @abstractmethod
    def get_tools(self) -> list[ToolDefinition]:
        """Return all tool definitions provided by this plugin."""


class ToolRegistry:
    """Central tool registry that generates Gemini declarations and enforces SafetyGate."""

    def __init__(self, safety_gate: SafetyGate | None = None) -> None:
        self.safety_gate = safety_gate or SafetyGate()
        self._tools: dict[str, ToolDefinition] = {}
        self._register_builtin_safety_tools()

    def _register_builtin_safety_tools(self) -> None:
        self.register(
            ToolDefinition(
                name="confirm_pending_action",
                description=(
                    "Execute a previously staged CONFIRM_REQUIRED action ONLY AFTER the user "
                    "has explicitly spoken 'yes' or otherwise clearly confirmed."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "token": {
                            "type": "string",
                            "description": "The pending_action token returned when the action was staged.",
                        }
                    },
                    "required": ["token"],
                },
                handler=self._handle_confirm,
                risk_tier=RiskTier.SAFE_MUTATE,
            )
        )
        self.register(
            ToolDefinition(
                name="cancel_pending_action",
                description=(
                    "Cancel a staged CONFIRM_REQUIRED action when the user says no, stop, or cancel."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "token": {
                            "type": "string",
                            "description": "Optional pending_action token. If omitted, cancels the latest pending action.",
                        }
                    },
                },
                handler=self._handle_cancel,
                risk_tier=RiskTier.SAFE_MUTATE,
            )
        )

    async def _handle_confirm(self, token: str) -> dict[str, Any]:
        return await self.safety_gate.confirm(token)

    def _handle_cancel(self, token: str | None = None) -> dict[str, Any]:
        return self.safety_gate.cancel(token)

    def register(self, tool: ToolDefinition) -> None:
        self._tools[tool.name] = tool

    def register_plugin(self, plugin: ToolPlugin) -> None:
        for tool in plugin.get_tools():
            self.register(tool)

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def list_names(self) -> list[str]:
        return sorted(self._tools.keys())

    def to_genai_tools(self) -> list[types.Tool]:
        """Build the `tools` list for `types.LiveConnectConfig`."""
        declarations = [tool.to_function_declaration() for tool in self._tools.values()]
        if not declarations:
            return []
        return [types.Tool(function_declarations=declarations)]

    async def dispatch(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Route a Gemini tool call through the safety gate and return a JSON-safe dict."""
        call_args = dict(args or {})
        tool = self._tools.get(name)
        if tool is None:
            return {"status": "error", "error": f"Unknown tool: {name}"}

        risk = tool.resolve_risk(call_args)
        if risk == RiskTier.CONFIRM_REQUIRED:
            summary = tool.describe_action(call_args)
            pending = self.safety_gate.stage(
                tool_name=name,
                args=call_args,
                summary=summary,
                execute_fn=tool.handler,
            )
            return {
                "status": "confirmation_required",
                "token": pending.token,
                "summary": pending.summary,
                "expires_in_seconds": int(self.safety_gate.ttl_seconds),
                "instruction": (
                    f"DO NOT execute yet. Ask the user concisely to confirm: '{pending.summary}'. "
                    f"Only call confirm_pending_action(token='{pending.token}') after an explicit 'yes'; "
                    f"if they decline, call cancel_pending_action(token='{pending.token}')."
                ),
            }

        try:
            result = tool.handler(**call_args)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, dict):
                return result
            return {"status": "ok", "result": result}
        except Exception as exc:
            logger.exception("Tool '%s' failed", name)
            return {"status": "error", "tool": name, "error": str(exc)}
