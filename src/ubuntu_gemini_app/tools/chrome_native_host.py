#!/usr/bin/env python3
"""Chrome Native Messaging host shim forwarding Chrome stdio <-> local Unix socket.

This module intentionally uses ONLY the Python standard library so Chrome can
launch it directly with `/usr/bin/python3` in milliseconds with minimal memory.

Wire protocol:
- Chrome side (stdin/stdout): 4-byte little-endian uint32 length + UTF-8 JSON.
- Daemon side (0600 Unix domain socket): newline-delimited UTF-8 JSON (JSONL).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import struct
import sys
import threading
import time
from typing import Any, BinaryIO

MAX_NATIVE_MESSAGE_BYTES = 1024 * 1024  # Chrome native messaging 1 MiB limit


def default_bridge_socket_path() -> Path:
    """Resolve the default 0600 Unix domain socket path for the Chrome bridge."""
    override = os.environ.get("CHROME_BRIDGE_SOCKET_PATH")
    if override:
        return Path(override).expanduser()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir) / "ubuntu-gemini-chrome-bridge.sock"
    return Path.home() / ".cache" / "ubuntu-gemini-app" / "chrome-bridge.sock"


def encode_native_message(payload: dict[str, Any]) -> bytes:
    """Encode a JSON-serializable dict using Chrome Native Messaging framing."""
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_NATIVE_MESSAGE_BYTES:
        raise ValueError(
            f"Native message exceeds {MAX_NATIVE_MESSAGE_BYTES} byte limit ({len(raw)} bytes)"
        )
    return struct.pack("<I", len(raw)) + raw


def read_native_message(stream: BinaryIO) -> dict[str, Any] | None:
    """Read a single length-prefixed JSON message from Chrome stdin.

    Returns None on clean EOF.
    """
    header = _read_exact(stream, 4)
    if not header:
        return None
    if len(header) < 4:
        return None
    (length,) = struct.unpack("<I", header)
    if length == 0 or length > MAX_NATIVE_MESSAGE_BYTES:
        raise ValueError(f"Invalid native message length: {length}")
    body = _read_exact(stream, length)
    if len(body) < length:
        return None
    decoded = json.loads(body.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("Native message JSON root must be an object")
    return decoded


def write_native_message(stream: BinaryIO, payload: dict[str, Any]) -> None:
    """Write a single length-prefixed JSON message to Chrome stdout."""
    stream.write(encode_native_message(payload))
    stream.flush()


def _read_exact(stream: BinaryIO, count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class NativeMessagingShim:
    """Bridges Chrome Native Messaging stdio to the daemon's Unix domain socket.

    Automatically reconnects to the daemon socket if the daemon restarts or
    starts after Chrome, and replays the extension's `hello` handshake.
    Exits cleanly as soon as Chrome closes stdin.
    """

    def __init__(
        self,
        socket_path: Path,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
        reconnect_interval: float = 1.0,
    ) -> None:
        self.socket_path = Path(socket_path)
        self._stdin = stdin if stdin is not None else sys.stdin.buffer
        self._stdout = stdout if stdout is not None else sys.stdout.buffer
        self._reconnect_interval = max(0.1, float(reconnect_interval))

        self._stop_event = threading.Event()
        self._stdout_lock = threading.Lock()
        self._sock_lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._last_hello: dict[str, Any] | None = None
        self._connected_reported = False

    def _send_to_chrome(self, payload: dict[str, Any]) -> None:
        with self._stdout_lock:
            try:
                write_native_message(self._stdout, payload)
            except (BrokenPipeError, OSError, ValueError):
                self._stop_event.set()

    def _send_to_daemon(self, payload: dict[str, Any]) -> bool:
        encoded = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        with self._sock_lock:
            sock = self._sock
            if sock is None:
                return False
            try:
                sock.sendall(encoded)
                return True
            except OSError:
                self._close_socket_locked()
                return False

    def _close_socket_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _socket_loop(self) -> None:
        while not self._stop_event.is_set():
            sock: socket.socket | None = None
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(2.0)
                sock.connect(str(self.socket_path))
                sock.settimeout(1.0)
            except OSError:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                if self._connected_reported:
                    self._connected_reported = False
                    self._send_to_chrome({"type": "bridge_status", "connected": False})
                self._stop_event.wait(self._reconnect_interval)
                continue

            with self._sock_lock:
                self._sock = sock
                hello = self._last_hello or {
                    "type": "hello",
                    "extension_id": "unknown",
                    "version": "unknown",
                }
            self._send_to_daemon(hello)
            self._connected_reported = True
            self._send_to_chrome({"type": "bridge_status", "connected": True})

            buf = b""
            try:
                while not self._stop_event.is_set():
                    try:
                        chunk = sock.recv(65536)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if not line.strip():
                            continue
                        try:
                            msg = json.loads(line.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if isinstance(msg, dict):
                            self._send_to_chrome(msg)
            finally:
                with self._sock_lock:
                    if self._sock is sock:
                        self._close_socket_locked()
                if not self._stop_event.is_set() and self._connected_reported:
                    self._connected_reported = False
                    self._send_to_chrome({"type": "bridge_status", "connected": False})
                if not self._stop_event.is_set():
                    self._stop_event.wait(self._reconnect_interval)

    def run(self) -> int:
        """Run the bidirectional bridge until Chrome closes stdin."""
        sock_thread = threading.Thread(
            target=self._socket_loop,
            name="chrome-bridge-socket",
            daemon=True,
        )
        sock_thread.start()

        try:
            while not self._stop_event.is_set():
                try:
                    msg = read_native_message(self._stdin)
                except ValueError as exc:
                    self._send_to_chrome({"type": "error", "error": str(exc)})
                    continue
                except OSError:
                    break

                if msg is None:
                    break

                msg_type = msg.get("type")
                if msg_type == "hello":
                    self._last_hello = msg
                if msg_type == "ping":
                    is_up = self._sock is not None
                    if not is_up:
                        self._send_to_chrome({"type": "pong", "bridge_connected": False})
                        continue
                self._send_to_daemon(msg)
        finally:
            self._stop_event.set()
            with self._sock_lock:
                self._close_socket_locked()
            sock_thread.join(timeout=2.0)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Chrome Native Messaging host shim for ubuntu-gemini-app"
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Path to the daemon's Chrome bridge Unix domain socket",
    )
    # Chrome passes the extension origin (and sometimes parent window handle) as positional args.
    args, _unknown = parser.parse_known_args(argv)
    socket_path = Path(args.socket).expanduser() if args.socket else default_bridge_socket_path()
    shim = NativeMessagingShim(socket_path=socket_path)
    return shim.run()


if __name__ == "__main__":
    raise SystemExit(main())
