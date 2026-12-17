"""Screen & active browser-tab vision capture and Gemini Live streaming tools."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import unquote, urlparse

from PIL import Image

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin
from ubuntu_gemini_app.tools.system import CommandRunner, default_command_runner

logger = logging.getLogger(__name__)

# Self-contained helper executed via system `/usr/bin/python3` (PyGObject Gio/GLib)
# to capture a non-interactive Wayland screenshot through XDG Desktop Portal.
_XDG_PORTAL_SCREENSHOT_SCRIPT = r"""
import json, secrets, sys
import gi
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
sender = conn.get_unique_name().lstrip(":").replace(".", "_")
token = "ug_" + secrets.token_hex(6)
req_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
loop = GLib.MainLoop()
outcome = {"error": "Timed out waiting for XDG Screenshot portal response"}

def on_response(_conn, _sender, _path, _iface, _signal, params, _user_data):
    code, results = params.unpack()
    if code == 0 and "uri" in results:
        outcome.clear()
        outcome["uri"] = results["uri"]
    elif code == 1:
        outcome["error"] = "Screenshot request was cancelled or denied by user."
    else:
        outcome["error"] = f"XDG Screenshot portal returned response code {code}."
    loop.quit()

sub_id = conn.signal_subscribe(
    "org.freedesktop.portal.Desktop",
    "org.freedesktop.portal.Request",
    "Response",
    req_path,
    None,
    Gio.DBusSignalFlags.NO_MATCH_RULE,
    on_response,
    None,
)

def on_timeout():
    loop.quit()
    return False

GLib.timeout_add_seconds(8, on_timeout)
try:
    conn.call_sync(
        "org.freedesktop.portal.Desktop",
        "/org/freedesktop/portal/desktop",
        "org.freedesktop.portal.Screenshot",
        "Screenshot",
        GLib.Variant(
            "(sa{sv})",
            (
                "",
                {
                    "interactive": GLib.Variant("b", False),
                    "handle_token": GLib.Variant("s", token),
                },
            ),
        ),
        None,
        Gio.DBusCallFlags.NONE,
        5000,
        None,
    )
    loop.run()
except Exception as exc:
    outcome["error"] = str(exc)
finally:
    conn.signal_unsubscribe(sub_id)

if "uri" in outcome:
    print(json.dumps(outcome))
    sys.exit(0)
print(json.dumps(outcome), file=sys.stderr)
sys.exit(1)
""".strip()

_DATA_URL_PREFIX_RE = re.compile(r"^data:image/[^;]+;base64,", re.IGNORECASE)


class ScreenCaptureError(RuntimeError):
    """Raised when desktop or browser-tab screenshot capture fails."""


def downscale_to_jpeg(
    image_bytes: bytes,
    max_width: int = 1280,
    quality: int = 75,
) -> bytes:
    """Convert raw PNG/JPEG/WebP image bytes to RGB JPEG resized to `max_width`."""
    if not image_bytes:
        raise ScreenCaptureError("Empty image payload received.")
    clamped_quality = max(1, min(100, int(quality)))
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            rgb = img.convert("RGB")
            if max_width > 0 and rgb.width > max_width:
                scale = max_width / float(rgb.width)
                new_height = max(1, round(rgb.height * scale))
                rgb = rgb.resize((int(max_width), new_height), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=clamped_quality, optimize=True)
            return out.getvalue()
    except ScreenCaptureError:
        raise
    except Exception as exc:
        raise ScreenCaptureError(f"Failed to encode screenshot as JPEG: {exc}") from exc


def _extract_portal_file_path(stdout: str) -> Path | None:
    """Parse a file:// URI from JSON or plain text stdout returned by the portal helper."""
    text = (stdout or "").strip()
    if not text:
        return None
    uri = ""
    try:
        data = json.loads(text)
        if isinstance(data, dict) and isinstance(data.get("uri"), str):
            uri = data["uri"].strip()
    except json.JSONDecodeError:
        match = re.search(r"file://[^\s'\"<>)]+", text)
        if match:
            uri = match.group(0)
    if not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return Path(unquote(parsed.path))
    return Path(uri)


class ScreenCaptureBackend:
    """Captures Ubuntu desktop screenshots (XDG Portal / fallbacks) and Chrome tabs."""

    def __init__(
        self,
        runner: CommandRunner | None = None,
        chrome_bridge: Any | None = None,
        *,
        max_width: int = 1280,
        quality: int = 75,
        which_fn: Callable[[str], str | None] | None = None,
    ) -> None:
        self._run = runner or default_command_runner
        self.chrome_bridge = chrome_bridge
        self.max_width = int(max_width)
        self.quality = int(quality)
        self._which = which_fn or shutil.which

    def downscale_to_jpeg(
        self,
        image_bytes: bytes,
        max_width: int | None = None,
        quality: int | None = None,
    ) -> bytes:
        """Convert image bytes to RGB JPEG preserving aspect ratio up to `max_width`."""
        return downscale_to_jpeg(
            image_bytes,
            max_width=self.max_width if max_width is None else max_width,
            quality=self.quality if quality is None else quality,
        )

    def _find_portal_python(self) -> str | None:
        if self._which is shutil.which:
            return shutil.which("python3", path="/usr/bin") or shutil.which("python3")
        return self._which("python3")

    def readiness(self) -> dict[str, Any]:
        """Report which desktop and browser capture backends are available."""
        portal_py = self._find_portal_python()
        has_gdbus = bool(self._which("gdbus"))
        has_gnome_ss = bool(self._which("gnome-screenshot"))
        has_grim = bool(self._which("grim"))
        bridge_connected = bool(
            self.chrome_bridge is not None and getattr(self.chrome_bridge, "is_connected", False)
        )
        desktop_backends: list[str] = []
        if portal_py:
            desktop_backends.append("xdg-portal")
        if has_gnome_ss:
            desktop_backends.append("gnome-screenshot")
        if has_grim:
            desktop_backends.append("grim")
        return {
            "desktop_ready": bool(desktop_backends),
            "desktop_backends": desktop_backends,
            "gdbus_available": has_gdbus,
            "chrome_bridge_connected": bridge_connected,
            "max_width": self.max_width,
        }

    def _capture_via_xdg_portal(self) -> tuple[bytes, str]:
        python_bin = self._find_portal_python()
        if not python_bin:
            raise ScreenCaptureError("System python3 with Gio/GLib is not available for XDG Portal.")

        res = self._run([python_bin, "-c", _XDG_PORTAL_SCREENSHOT_SCRIPT], None)
        if res.returncode != 0:
            detail = res.stderr or res.stdout or f"exit code {res.returncode}"
            raise ScreenCaptureError(f"XDG Desktop Portal screenshot failed: {detail}")

        shot_path = _extract_portal_file_path(res.stdout)
        if shot_path is None or not shot_path.is_file():
            raise ScreenCaptureError(
                f"XDG Desktop Portal did not return a readable screenshot file (output: {res.stdout!r})."
            )
        try:
            raw_bytes = shot_path.read_bytes()
        finally:
            with contextlib.suppress(OSError):
                shot_path.unlink()
        return raw_bytes, "xdg-desktop-portal"

    def _capture_via_cli_binary(self, binary: str, argv_builder: Callable[[str], list[str]]) -> tuple[bytes, str]:
        fd, tmp_name = tempfile.mkstemp(prefix="ubuntu-gemini-shot-", suffix=".png")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            res = self._run(argv_builder(tmp_name), None)
            if res.returncode != 0:
                detail = res.stderr or res.stdout or f"exit code {res.returncode}"
                raise ScreenCaptureError(f"{binary} failed: {detail}")
            if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
                raise ScreenCaptureError(f"{binary} did not write a screenshot file.")
            return tmp_path.read_bytes(), binary
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink()

    def capture_desktop_screen(self) -> tuple[bytes, dict[str, Any]]:
        """Capture full desktop screenshot using XDG Portal with CLI fallbacks."""
        errors: list[str] = []

        # 1. Primary (GNOME Wayland): XDG Desktop Portal org.freedesktop.portal.Screenshot
        try:
            raw_bytes, backend_name = self._capture_via_xdg_portal()
            jpeg_bytes = self.downscale_to_jpeg(raw_bytes)
            return jpeg_bytes, {"source": backend_name, "bytes": len(jpeg_bytes)}
        except ScreenCaptureError as exc:
            errors.append(str(exc))

        # 2. Fallback 1: gnome-screenshot
        gnome_ss = self._which("gnome-screenshot")
        if gnome_ss:
            try:
                raw_bytes, backend_name = self._capture_via_cli_binary(
                    "gnome-screenshot", lambda p: [gnome_ss, "-f", p]
                )
                jpeg_bytes = self.downscale_to_jpeg(raw_bytes)
                return jpeg_bytes, {"source": backend_name, "bytes": len(jpeg_bytes)}
            except ScreenCaptureError as exc:
                errors.append(str(exc))

        # 3. Fallback 2: grim
        grim = self._which("grim")
        if grim:
            try:
                raw_bytes, backend_name = self._capture_via_cli_binary(
                    "grim", lambda p: [grim, p]
                )
                jpeg_bytes = self.downscale_to_jpeg(raw_bytes)
                return jpeg_bytes, {"source": backend_name, "bytes": len(jpeg_bytes)}
            except ScreenCaptureError as exc:
                errors.append(str(exc))

        joined = "; ".join(errors) if errors else "no screenshot backend installed"
        raise ScreenCaptureError(
            "Unable to capture desktop screen. Make sure GNOME Desktop Portal screenshot "
            f"permissions are enabled, or install gnome-screenshot / grim. Details: {joined}"
        )

    async def capture_browser_tab(
        self, tab_id: int | None = None
    ) -> tuple[bytes, dict[str, Any]]:
        """Capture the active Chrome / web-to-app tab via the Chrome Extension Bridge."""
        if self.chrome_bridge is None:
            raise ScreenCaptureError(
                "Chrome extension bridge is not available. Enable the Ubuntu Gemini Browser Bridge "
                "extension in Chrome or use capture_screen for the full desktop."
            )

        try:
            resp = await self.chrome_bridge.request(
                "capture_tab",
                {"tab_id": tab_id, "quality": self.quality},
            )
        except Exception as exc:
            raise ScreenCaptureError(f"Browser tab capture failed: {exc}") from exc

        if not isinstance(resp, dict) or resp.get("status") == "error":
            err = resp.get("error") if isinstance(resp, dict) else "Invalid capture response"
            raise ScreenCaptureError(str(err or "Browser tab capture failed."))

        b64_raw = str(resp.get("image_base64") or "").strip()
        if not b64_raw:
            raise ScreenCaptureError("Chrome extension returned an empty tab screenshot.")

        b64_clean = _DATA_URL_PREFIX_RE.sub("", b64_raw)
        try:
            decoded = base64.b64decode(b64_clean, validate=False)
        except Exception as exc:
            raise ScreenCaptureError(f"Invalid base64 image from Chrome extension: {exc}") from exc

        jpeg_bytes = self._ensure_bounded_jpeg(decoded)
        metadata: dict[str, Any] = {
            "source": "chrome_extension",
            "bytes": len(jpeg_bytes),
            "tab_id": resp.get("tab_id"),
            "title": str(resp.get("title") or ""),
            "url": str(resp.get("url") or ""),
        }
        return jpeg_bytes, metadata

    def _ensure_bounded_jpeg(self, raw_bytes: bytes) -> bytes:
        """Downscale to JPEG if wider than `max_width` or not already JPEG."""
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                if img.format == "JPEG" and img.width <= self.max_width:
                    return raw_bytes
        except Exception:
            pass
        return self.downscale_to_jpeg(raw_bytes)


class VisionPlugin(ToolPlugin):
    """Exposes desktop screenshot, browser-tab screenshot, and periodic screen-share tools."""

    name = "vision"

    def __init__(
        self,
        backend: ScreenCaptureBackend,
        frame_sender: Callable[[bytes], Awaitable[bool]] | None = None,
        screen_share_controller: Any | None = None,
    ) -> None:
        self.backend = backend
        self._frame_sender = frame_sender
        self._screen_share_controller = screen_share_controller

    async def _send_frame(self, jpeg_bytes: bytes) -> bool:
        if self._frame_sender is None:
            return False
        return bool(await self._frame_sender(jpeg_bytes))

    async def capture_screen(self) -> dict[str, Any]:
        try:
            jpeg_bytes, meta = await asyncio.to_thread(self.backend.capture_desktop_screen)
        except ScreenCaptureError as exc:
            return {"status": "error", "error": str(exc)}

        sent = await self._send_frame(jpeg_bytes)
        if not sent:
            return {
                "status": "error",
                "error": "No active Gemini Live session available to receive the screenshot.",
            }
        return {
            "status": "ok",
            "source": meta["source"],
            "bytes": meta["bytes"],
            "note": "Screenshot sent to your visual input; describe or answer based on the image.",
        }

    async def capture_browser_tab(self, tab_id: int | None = None) -> dict[str, Any]:
        try:
            jpeg_bytes, meta = await self.backend.capture_browser_tab(tab_id=tab_id)
        except ScreenCaptureError as exc:
            return {"status": "error", "error": str(exc)}

        sent = await self._send_frame(jpeg_bytes)
        if not sent:
            return {
                "status": "error",
                "error": "No active Gemini Live session available to receive the tab screenshot.",
            }
        return {
            "status": "ok",
            "source": meta["source"],
            "bytes": meta["bytes"],
            "tab_id": meta.get("tab_id"),
            "title": meta.get("title", ""),
            "url": meta.get("url", ""),
            "note": "Screenshot sent to your visual input; describe or answer based on the image.",
        }

    async def toggle_screen_share(
        self,
        enabled: bool,
        source: Literal["desktop", "browser_tab"] = "browser_tab",
        fps: float = 1.0,
    ) -> dict[str, Any]:
        ctrl = self._screen_share_controller
        if ctrl is None:
            return {
                "status": "error",
                "error": "Screen sharing controller is not available in this session.",
            }

        clamped_fps = max(0.2, min(2.0, float(fps)))
        if not enabled:
            stop_fn = getattr(ctrl, "stop_screen_share", None)
            if stop_fn is None:
                return {"status": "error", "error": "Screen sharing controller cannot stop sharing."}
            result = await stop_fn()
            return {"status": "ok", **(result if isinstance(result, dict) else {})}

        start_fn = getattr(ctrl, "start_screen_share", None)
        if start_fn is None:
            return {"status": "error", "error": "Screen sharing controller cannot start sharing."}

        src = source if source in ("desktop", "browser_tab") else "browser_tab"

        async def _capture_frame() -> bytes:
            if src == "desktop":
                jpeg_bytes, _meta = await asyncio.to_thread(self.backend.capture_desktop_screen)
                return jpeg_bytes
            jpeg_bytes, _meta = await self.backend.capture_browser_tab()
            return jpeg_bytes

        result = await start_fn(_capture_frame, fps=clamped_fps)
        merged = dict(result) if isinstance(result, dict) else {}
        merged.setdefault("status", "ok")
        merged["source"] = src
        merged["fps"] = clamped_fps
        return merged

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="capture_screen",
                description=(
                    "Capture a screenshot of the user's full Ubuntu desktop and send it directly "
                    "into your visual input so you can inspect native apps, terminals, or errors."
                ),
                parameters={"type": "object", "properties": {}},
                handler=self.capture_screen,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="capture_browser_tab",
                description=(
                    "Capture a screenshot of the active Google Chrome or web-to-app tab and send "
                    "it directly into your visual input so you can see charts, layouts, or pages."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tab_id": {
                            "type": "integer",
                            "description": "Optional Chrome tab ID from browser_list_tabs. Defaults to the active tab.",
                        }
                    },
                },
                handler=self.capture_browser_tab,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="toggle_screen_share",
                description=(
                    "Start or stop continuous periodic screen sharing (0.2 to 2.0 FPS, default 1.0) "
                    "of either the active browser tab or full desktop during the current session."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "enabled": {
                            "type": "boolean",
                            "description": "True to start periodic screen sharing, False to stop.",
                        },
                        "source": {
                            "type": "string",
                            "enum": ["desktop", "browser_tab"],
                            "description": "Capture source: 'browser_tab' (default) or 'desktop'.",
                        },
                        "fps": {
                            "type": "number",
                            "minimum": 0.2,
                            "maximum": 2.0,
                            "description": "Frame rate between 0.2 and 2.0 FPS (default 1.0).",
                        },
                    },
                    "required": ["enabled"],
                },
                handler=self.toggle_screen_share,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
