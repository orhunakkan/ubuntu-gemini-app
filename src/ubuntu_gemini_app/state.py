"""Agent lifecycle states and status event payloads for UI/IPC."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
import time
from typing import Any


class AgentState(str, Enum):
    IDLE = "Idle"
    LISTENING = "Listening"
    THINKING = "Thinking"
    SPEAKING = "Speaking"
    CONFIRMING = "Confirming"
    MUTED = "Muted"
    ERROR = "Error"


@dataclass(slots=True)
class StatusEvent:
    state: AgentState
    detail: str = ""
    transcript_user: str = ""
    transcript_model: str = ""
    pending_token: str | None = None
    pending_summary: str | None = None
    muted: bool = False
    screen_sharing: bool = False
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["state"] = self.state.value
        return payload
