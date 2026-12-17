"""Risk-tiered safety confirmation gate with short-lived pending action tokens."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import inspect
import secrets
import time
from typing import Any, Awaitable, Callable


class RiskTier(str, Enum):
    """Risk classification for every agent tool."""

    READ = "READ"
    SAFE_MUTATE = "SAFE_MUTATE"
    CONFIRM_REQUIRED = "CONFIRM_REQUIRED"


@dataclass(slots=True)
class PendingAction:
    """A high-impact action paused until explicit spoken confirmation."""

    token: str
    tool_name: str
    args: dict[str, Any]
    summary: str
    execute_fn: Callable[..., Any]
    created_at: float
    expires_at: float
    consumed: bool = False

    def is_expired(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return current >= self.expires_at


@dataclass
class SafetyGate:
    """Holds CONFIRM_REQUIRED actions in a short-lived queue until confirmed."""

    ttl_seconds: float = 60.0
    clock: Callable[[], float] = time.monotonic
    on_pending_changed: Callable[[PendingAction | None], None] | None = None
    audit_logger: Any | None = None
    _pending: dict[str, PendingAction] = field(default_factory=dict)

    def purge_expired(self) -> list[str]:
        """Remove and return tokens of expired pending actions."""
        now = self.clock()
        expired = [tok for tok, action in self._pending.items() if action.is_expired(now)]
        for tok in expired:
            del self._pending[tok]
        if expired and not self._pending and self.on_pending_changed:
            self.on_pending_changed(None)
        return expired

    def stage(
        self,
        *,
        tool_name: str,
        args: dict[str, Any],
        summary: str,
        execute_fn: Callable[..., Any],
    ) -> PendingAction:
        """Store a CONFIRM_REQUIRED action without executing it."""
        self.purge_expired()
        now = self.clock()
        token = f"act_{secrets.token_hex(4)}"
        action = PendingAction(
            token=token,
            tool_name=tool_name,
            args=dict(args),
            summary=summary,
            execute_fn=execute_fn,
            created_at=now,
            expires_at=now + self.ttl_seconds,
        )
        self._pending[token] = action
        if self.on_pending_changed:
            self.on_pending_changed(action)
        return action

    def list_pending(self) -> list[PendingAction]:
        self.purge_expired()
        return list(self._pending.values())

    def get(self, token: str) -> PendingAction | None:
        self.purge_expired()
        return self._pending.get(token)

    async def confirm(self, token: str) -> dict[str, Any]:
        """Execute a pending action exactly once if valid and not expired."""
        self.purge_expired()
        action = self._pending.get(token)
        if action is None:
            return {
                "status": "error",
                "error": (
                    f"Confirmation token '{token}' was not found or has expired. "
                    "Please request the action again if the user still wants it."
                ),
            }
        if action.consumed:
            return {
                "status": "error",
                "error": f"Confirmation token '{token}' has already been used.",
            }

        action.consumed = True
        del self._pending[token]
        if self.on_pending_changed:
            next_pending = next(iter(self._pending.values()), None)
            self.on_pending_changed(next_pending)

        started = time.monotonic()
        try:
            result = action.execute_fn(**action.args)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            if self.audit_logger is not None:
                duration_ms = int((time.monotonic() - started) * 1000)
                try:
                    self.audit_logger.record(
                        tool_name=action.tool_name,
                        risk_tier=RiskTier.CONFIRM_REQUIRED,
                        args=action.args,
                        outcome="error",
                        duration_ms=duration_ms,
                        summary=str(exc),
                    )
                except Exception:
                    pass
            raise

        if self.audit_logger is not None:
            duration_ms = int((time.monotonic() - started) * 1000)
            try:
                self.audit_logger.record(
                    tool_name=action.tool_name,
                    risk_tier=RiskTier.CONFIRM_REQUIRED,
                    args=action.args,
                    outcome="confirmed",
                    duration_ms=duration_ms,
                    summary=action.summary,
                )
            except Exception:
                pass

        return {
            "status": "executed",
            "tool": action.tool_name,
            "summary": action.summary,
            "result": result,
        }

    def cancel(self, token: str | None = None) -> dict[str, Any]:
        """Cancel a specific pending action or the most recent pending action."""
        self.purge_expired()
        if not self._pending:
            return {"status": "noop", "message": "There are no pending actions to cancel."}

        if token is None:
            # Cancel most recent pending action
            latest_token = list(self._pending.keys())[-1]
            action = self._pending.pop(latest_token)
        else:
            action = self._pending.pop(token, None)
            if action is None:
                return {
                    "status": "error",
                    "error": f"No active pending action for token '{token}'.",
                }

        if self.on_pending_changed:
            next_pending = next(iter(self._pending.values()), None)
            self.on_pending_changed(next_pending)
        if self.audit_logger is not None:
            try:
                self.audit_logger.record(
                    tool_name=action.tool_name,
                    risk_tier=RiskTier.CONFIRM_REQUIRED,
                    args=action.args,
                    outcome="cancelled",
                    duration_ms=0,
                    summary=action.summary,
                )
            except Exception:
                pass
        return {
            "status": "cancelled",
            "token": action.token,
            "tool": action.tool_name,
            "summary": action.summary,
        }

    def clear(self) -> None:
        self._pending.clear()
        if self.on_pending_changed:
            self.on_pending_changed(None)
