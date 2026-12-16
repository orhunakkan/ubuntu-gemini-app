"""Local Chrome Extension Bridge server (Unix socket + Native Messaging manifest)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import time
from typing import Any
import uuid

from ubuntu_gemini_app.ui.indicator import send_ipc_command

logger = logging.getLogger(__name__)

NATIVE_HOST_NAME = "io.github.orhunakkan.ubuntu_gemini_bridge"
DEFAULT_EXTENSION_ID = "kdafaigknfjaflocfmlmebifjgggmmbk"
MAX_BRIDGE_LINE_BYTES = 2 * 1024 * 1024  # 2 MiB line safety cap


class ChromeBridgeError(RuntimeError):
    """Raised when the Chrome extension bridge returns an error or times out."""


class ChromeBridgeNotConnectedError(ChromeBridgeError):
    """Raised when no Chrome extension bridge client is currently connected."""


def compute_extension_id_from_key(public_key_b64: str) -> str:
    """Compute Chrome's deterministic 32-char extension ID from a manifest `key`."""
    der = base64.b64decode(public_key_b64.strip())
    digest = hashlib.sha256(der).digest()[:16]
    return "".join(chr(ord("a") + (b >> 4)) + chr(ord("a") + (b & 0x0F)) for b in digest)


def get_extension_id_from_manifest(manifest_path: Path) -> str:
    """Extract and compute the deterministic extension ID from chrome-extension/manifest.json."""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    key = data.get("key")
    if isinstance(key, str) and key.strip():
        return compute_extension_id_from_key(key)
    return DEFAULT_EXTENSION_ID


def build_native_messaging_manifest(
    host_executable: Path,
    extension_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Build Chrome's NativeMessagingHosts JSON manifest for the bridge shim."""
    ids = [eid.strip() for eid in (extension_ids or [DEFAULT_EXTENSION_ID]) if eid.strip()]
    if not ids:
        ids = [DEFAULT_EXTENSION_ID]
    return {
        "name": NATIVE_HOST_NAME,
        "description": "Ubuntu Gemini Voice Agent local Chrome extension bridge",
        "path": str(host_executable),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{eid}/" for eid in dict.fromkeys(ids)],
    }


def default_native_messaging_dirs(home: Path | None = None) -> list[Path]:
    """Return user NativeMessagingHosts directories for installed Chrome-family browsers."""
    base = home or Path.home()
    chrome_dir = base / ".config" / "google-chrome" / "NativeMessagingHosts"
    dirs = [chrome_dir]
    # Also register for Chromium if the user has a Chromium config directory
    chromium_root = base / ".config" / "chromium"
    if chromium_root.is_dir():
        dirs.append(chromium_root / "NativeMessagingHosts")
    return dirs


def install_native_messaging_manifests(
    host_executable: Path,
    extension_ids: list[str] | None = None,
    target_dirs: list[Path] | None = None,
) -> list[Path]:
    """Write the Native Messaging host manifest into Chrome's NativeMessagingHosts dir(s)."""
    manifest = build_native_messaging_manifest(host_executable, extension_ids=extension_ids)
    written: list[Path] = []
    for directory in target_dirs or default_native_messaging_dirs():
        directory.mkdir(parents=True, exist_ok=True)
        dest = directory / f"{NATIVE_HOST_NAME}.json"
        dest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.chmod(dest, 0o644)
        written.append(dest)
    return written


def remove_native_messaging_manifests(target_dirs: list[Path] | None = None) -> list[Path]:
    """Remove installed Native Messaging host manifests."""
    removed: list[Path] = []
    for directory in target_dirs or default_native_messaging_dirs():
        dest = directory / f"{NATIVE_HOST_NAME}.json"
        if dest.exists():
            dest.unlink()
            removed.append(dest)
    return removed


def find_installed_manifests(home: Path | None = None) -> list[Path]:
    """Return paths to currently installed Native Messaging manifests."""
    found: list[Path] = []
    for directory in default_native_messaging_dirs(home=home):
        dest = directory / f"{NATIVE_HOST_NAME}.json"
        if dest.is_file():
            found.append(dest)
    return found


class ChromeExtensionBridgeServer:
    """Async 0600 Unix-socket RPC server bridged to the Chrome MV3 extension."""

    def __init__(self, socket_path: Path) -> None:
        self.socket_path = Path(socket_path)
        self._server: asyncio.AbstractServer | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._client_info: dict[str, Any] = {}
        self._connected_at: float | None = None

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.is_connected,
            "socket_path": str(self.socket_path),
            "extension_id": self._client_info.get("extension_id"),
            "extension_version": self._client_info.get("version"),
            "connected_at": self._connected_at,
        }

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            with contextlib.suppress(OSError):
                self.socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
            limit=MAX_BRIDGE_LINE_BYTES,
        )
        os.chmod(self.socket_path, 0o600)
        logger.info("Chrome extension bridge socket listening at %s", self.socket_path)

    async def stop(self) -> None:
        self._fail_all_pending(ChromeBridgeNotConnectedError("Chrome extension bridge stopped."))
        if self._writer is not None:
            writer = self._writer
            self._writer = None
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self.socket_path.exists():
            with contextlib.suppress(OSError):
                self.socket_path.unlink()

    def _fail_all_pending(self, exc: Exception) -> None:
        for req_id, fut in list(self._pending.items()):
            if not fut.done():
                fut.set_exception(exc)
            self._pending.pop(req_id, None)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        # Replace any previous stale connection cleanly
        old_writer = self._writer
        self._writer = writer
        self._connected_at = time.time()
        self._client_info = {}
        if old_writer is not None and old_writer is not writer:
            self._fail_all_pending(
                ChromeBridgeError("Chrome extension reconnected while request was in flight.")
            )
            with contextlib.suppress(Exception):
                old_writer.close()

        logger.info("Chrome extension bridge client connected")
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                if len(raw) > MAX_BRIDGE_LINE_BYTES:
                    logger.warning("Dropping oversized Chrome bridge frame (%d bytes)", len(raw))
                    continue
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    logger.debug("Invalid JSON from Chrome bridge client: %s", exc)
                    continue
                if not isinstance(msg, dict):
                    continue
                await self._dispatch_incoming(msg, writer)
        except Exception as exc:
            logger.debug("Chrome bridge client loop ended: %s", exc)
        finally:
            if self._writer is writer:
                self._writer = None
                self._connected_at = None
                self._client_info = {}
                self._fail_all_pending(
                    ChromeBridgeNotConnectedError("Chrome extension bridge disconnected.")
                )
                logger.info("Chrome extension bridge client disconnected")
            if not writer.is_closing():
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def _dispatch_incoming(
        self, msg: dict[str, Any], writer: asyncio.StreamWriter
    ) -> None:
        msg_type = msg.get("type")
        if msg_type == "hello":
            self._client_info = {
                "extension_id": msg.get("extension_id"),
                "version": msg.get("version"),
                "capabilities": msg.get("capabilities", []),
            }
            logger.info(
                "Chrome extension handshake: id=%s version=%s",
                self._client_info.get("extension_id"),
                self._client_info.get("version"),
            )
            await self._send_raw(
                writer,
                {"type": "hello_ack", "host": NATIVE_HOST_NAME, "protocol": 1},
            )
            return

        if msg_type == "ping":
            await self._send_raw(writer, {"type": "pong", "bridge_connected": True})
            return

        if msg_type == "response":
            req_id = str(msg.get("id", ""))
            fut = self._pending.pop(req_id, None)
            if fut is None or fut.done():
                return
            if msg.get("ok"):
                result = msg.get("result")
                if isinstance(result, dict):
                    fut.set_result(result)
                else:
                    fut.set_result({"status": "ok", "result": result})
            else:
                error_text = str(msg.get("error") or "Chrome extension request failed")
                fut.set_exception(ChromeBridgeError(error_text))

    async def _send_raw(self, writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        encoded = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        async with self._write_lock:
            writer.write(encoded)
            await writer.drain()

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Send an RPC request to the connected Chrome extension and await its response."""
        writer = self._writer
        if writer is None or writer.is_closing():
            raise ChromeBridgeNotConnectedError(
                "Chrome extension bridge is not connected. Make sure Google Chrome is running "
                "and the Ubuntu Gemini Browser Bridge extension is enabled in chrome://extensions."
            )

        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        payload = {
            "type": "request",
            "id": req_id,
            "method": method,
            "params": params or {},
        }
        try:
            await self._send_raw(writer, payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise ChromeBridgeError(
                f"Timed out waiting for Chrome extension response to '{method}' after {timeout:.0f}s."
            ) from exc
        except Exception:
            self._pending.pop(req_id, None)
            raise


class IPCChromeBridgeProxy:
    """Routes Chrome bridge RPC calls through a running daemon's control IPC socket.

    Used by one-shot CLI invocations (`ubuntu-gemini-app chat`, `browser-status`)
    when the background `ubuntu-gemini-app.service` daemon already owns the bridge socket.
    """

    def __init__(self, ipc_socket_path: Path) -> None:
        self.ipc_socket_path = Path(ipc_socket_path)

    @property
    def is_connected(self) -> bool:
        try:
            resp = send_ipc_command(self.ipc_socket_path, "chrome_bridge_status", timeout=1.5)
            return bool(resp.get("ok") and resp.get("connected"))
        except OSError:
            return False

    def status(self) -> dict[str, Any]:
        try:
            return send_ipc_command(self.ipc_socket_path, "chrome_bridge_status", timeout=1.5)
        except OSError as exc:
            return {"ok": False, "connected": False, "error": str(exc)}

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            return send_ipc_command(
                self.ipc_socket_path,
                "chrome_bridge_rpc",
                extra={"method": method, "params": params or {}, "timeout": timeout},
                timeout=timeout + 2.0,
            )

        try:
            resp = await asyncio.to_thread(_call)
        except OSError as exc:
            raise ChromeBridgeNotConnectedError(
                f"Could not reach ubuntu-gemini-app daemon IPC at {self.ipc_socket_path}: {exc}"
            ) from exc

        if not resp.get("ok"):
            err = str(resp.get("error") or "Chrome bridge RPC failed")
            if resp.get("not_connected"):
                raise ChromeBridgeNotConnectedError(err)
            raise ChromeBridgeError(err)
        result = resp.get("result")
        return result if isinstance(result, dict) else {"status": "ok", "result": result}
