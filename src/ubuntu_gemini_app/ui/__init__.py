"""Minimal floating status UI and local Unix socket IPC."""

from ubuntu_gemini_app.ui.indicator import (
    IPCServer,
    StatusIndicator,
    send_ipc_command,
)

__all__ = ["IPCServer", "StatusIndicator", "send_ipc_command"]
