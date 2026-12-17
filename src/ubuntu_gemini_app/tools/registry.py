"""Tool schema generation, plugin interface, and safety-gated routing."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import inspect
import logging
import time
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

    def __init__(
        self,
        safety_gate: SafetyGate | None = None,
        audit_logger: Any | None = None,
    ) -> None:
        if safety_gate is None:
            self.safety_gate = SafetyGate(audit_logger=audit_logger)
        else:
            self.safety_gate = safety_gate
            if audit_logger is not None and self.safety_gate.audit_logger is None:
                self.safety_gate.audit_logger = audit_logger
        self.audit_logger = audit_logger if audit_logger is not None else self.safety_gate.audit_logger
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

    def _record_audit(
        self,
        *,
        tool_name: str,
        risk_tier: str | RiskTier,
        args: dict[str, Any],
        outcome: str,
        duration_ms: int,
        summary: str = "",
    ) -> None:
        if self.audit_logger is None:
            return
        try:
            self.audit_logger.record(
                tool_name=tool_name,
                risk_tier=risk_tier,
                args=args,
                outcome=outcome,
                duration_ms=duration_ms,
                summary=summary,
            )
        except Exception as exc:
            logger.warning("Failed writing tool audit entry for '%s': %s", tool_name, exc)

    async def dispatch(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Route a Gemini tool call through the safety gate and return a JSON-safe dict."""
        started = time.monotonic()
        call_args = dict(args or {})
        tool = self._tools.get(name)
        if tool is None:
            self._record_audit(
                tool_name=name,
                risk_tier="UNKNOWN",
                args=call_args,
                outcome="error",
                duration_ms=int((time.monotonic() - started) * 1000),
                summary=f"Unknown tool: {name}",
            )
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
            self._record_audit(
                tool_name=name,
                risk_tier=risk,
                args=call_args,
                outcome="confirmation_required",
                duration_ms=int((time.monotonic() - started) * 1000),
                summary=pending.summary,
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
            payload = result if isinstance(result, dict) else {"status": "ok", "result": result}
            duration_ms = int((time.monotonic() - started) * 1000)

            # SafetyGate already records 'confirmed' / 'cancelled' under the target tool name
            already_audited_by_gate = (
                name in ("confirm_pending_action", "cancel_pending_action")
                and self.safety_gate.audit_logger is not None
                and payload.get("status") in ("executed", "cancelled")
            )
            if not already_audited_by_gate:
                outcome = "error" if payload.get("status") == "error" else "ok"
                summary_text = str(
                    payload.get("summary")
                    or payload.get("error")
                    or payload.get("message")
                    or f"{name}: {payload.get('status', outcome)}"
                )
                self._record_audit(
                    tool_name=name,
                    risk_tier=risk,
                    args=call_args,
                    outcome=outcome,
                    duration_ms=duration_ms,
                    summary=summary_text,
                )
            return payload
        except Exception as exc:
            logger.exception("Tool '%s' failed", name)
            self._record_audit(
                tool_name=name,
                risk_tier=risk,
                args=call_args,
                outcome="error",
                duration_ms=int((time.monotonic() - started) * 1000),
                summary=str(exc),
            )
            return {"status": "error", "tool": name, "error": str(exc)}
