"""Local Unix-socket IPC server and GTK4 status indicator launcher."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import shutil
import socket
from typing import Any, Awaitable, Callable

from ubuntu_gemini_app.state import AgentState, StatusEvent

logger = logging.getLogger(__name__)

CommandHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class IPCServer:
    """JSON-lines Unix domain socket server for hotkey triggers and live UI status."""

    def __init__(
        self,
        socket_path: Path,
        command_handler: CommandHandler,
        status_enricher: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.socket_path = socket_path
        self._command_handler = command_handler
        self._status_enricher = status_enricher
        self._server: asyncio.AbstractServer | None = None
        self._subscribers: set[asyncio.StreamWriter] = set()
        self._latest_event = StatusEvent(state=AgentState.IDLE, detail="Standing by")

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            with contextlib.suppress(OSError):
                self.socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(self.socket_path)
        )
        os.chmod(self.socket_path, 0o600)
        logger.info("IPC socket listening at %s", self.socket_path)

    async def stop(self) -> None:
        for writer in list(self._subscribers):
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
        self._subscribers.clear()

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        if self.socket_path.exists():
            with contextlib.suppress(OSError):
                self.socket_path.unlink()

    def publish_status(self, event: StatusEvent) -> None:
        """Broadcast a StatusEvent to all subscribed UI clients."""
        self._latest_event = event
        encoded = (json.dumps(event.to_dict()) + "\n").encode("utf-8")
        stale: list[asyncio.StreamWriter] = []
        for writer in list(self._subscribers):
            if writer.is_closing():
                stale.append(writer)
                continue
            try:
                writer.write(encoded)
            except Exception:
                stale.append(writer)
        for writer in stale:
            self._subscribers.discard(writer)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        is_subscriber = False
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not raw:
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                writer.write(b'{"ok": false, "error": "invalid json"}\n')
                await writer.drain()
                return

            cmd = str(payload.get("cmd", "")).strip()
            if cmd == "subscribe":
                is_subscriber = True
                self._subscribers.add(writer)
                writer.write(
                    (json.dumps(self._latest_event.to_dict()) + "\n").encode("utf-8")
                )
                await writer.drain()
                # Hold connection open until client closes
                await reader.read()
                return

            if cmd == "status":
                resp = {"ok": True, **self._latest_event.to_dict()}
                if self._status_enricher is not None:
                    try:
                        extra_status = self._status_enricher()
                        if isinstance(extra_status, dict):
                            for k, v in extra_status.items():
                                resp.setdefault(k, v)
                    except Exception as exc:
                        logger.debug("Status enricher failed: %s", exc)
            else:
                resp = await self._command_handler(cmd, payload)
            writer.write((json.dumps(resp) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception as exc:
            logger.debug("IPC client error: %s", exc)
        finally:
            if is_subscriber:
                self._subscribers.discard(writer)
            if not writer.is_closing():
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()


def send_ipc_command(
    socket_path: Path,
    cmd: str,
    extra: dict[str, Any] | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Synchronously send a single command to the running daemon over Unix socket."""
    payload = {"cmd": cmd, **(extra or {})}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(socket_path))
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    if not data:
        return {"ok": False, "error": "empty response"}
    return json.loads(data.decode("utf-8"))


class StatusIndicator:
    """Manages the Top Bar StatusNotifierItem indicator (default) or optional GTK4 pill."""

    def __init__(
        self,
        socket_path: Path,
        enabled: bool = True,
        mode: str = "topbar",
    ) -> None:
        self.socket_path = socket_path
        self.enabled = enabled
        self.mode = mode
        self._proc: asyncio.subprocess.Process | None = None

    @staticmethod
    def _has_display() -> bool:
        return bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))

    async def start(self) -> None:
        if not self.enabled or not self._has_display():
            return
        system_python = shutil.which("python3", path="/usr/bin")
        if not system_python:
            logger.info("System /usr/bin/python3 not found; skipping UI indicator.")
            return
        script_name = "gtk4_pill.py" if self.mode == "pill" else "topbar_indicator.py"
        indicator_script = Path(__file__).with_name(script_name)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                system_python,
                str(indicator_script),
                str(self.socket_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            logger.info("Started %s indicator (pid=%s)", self.mode, self._proc.pid)
        except Exception as exc:
            logger.warning("Could not launch %s indicator: %s", self.mode, exc)
            self._proc = None

    async def stop(self) -> None:
        if self._proc is None:
            return
        if self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()
        self._proc = None
