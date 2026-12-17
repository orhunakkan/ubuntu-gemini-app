"""Main daemon entrypoint and CLI for ubuntu-gemini-app."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import sys
from typing import Any, Awaitable, Callable

from ubuntu_gemini_app.audio.io_stream import (
    AudioIOStream,
    check_pipewire_aec,
    configure_pipewire_aec,
)
from ubuntu_gemini_app.audio.routing import AudioEnvironmentController
from ubuntu_gemini_app.audio.wake_word import WakeWordDetector
from ubuntu_gemini_app.config import Settings, load_settings
from ubuntu_gemini_app.live.session import GeminiLiveSession
from ubuntu_gemini_app.memory import MemoryPlugin, MemoryStore
from ubuntu_gemini_app.safety.gate import SafetyGate
from ubuntu_gemini_app.state import AgentState, StatusEvent
from ubuntu_gemini_app.tools.chrome_bridge import (
    ChromeBridgeError,
    ChromeBridgeNotConnectedError,
    ChromeExtensionBridgeServer,
    DEFAULT_EXTENSION_ID,
    IPCChromeBridgeProxy,
    find_installed_manifests,
    get_extension_id_from_manifest,
    install_native_messaging_manifests,
)
from ubuntu_gemini_app.tools.registry import ToolRegistry
from ubuntu_gemini_app.tools.vision import (
    ScreenCaptureBackend,
    ScreenCaptureError,
    VisionPlugin,
)
from ubuntu_gemini_app.ui.indicator import IPCServer, StatusIndicator, send_ipc_command

logger = logging.getLogger(__name__)


class _SessionScreenShareProxy:
    """Delegates VisionPlugin screen-share start/stop to whichever Live session is active."""

    def __init__(self, get_session: Callable[[], GeminiLiveSession | None]) -> None:
        self._get_session = get_session

    async def start_screen_share(
        self,
        capture_fn: Callable[[], Awaitable[bytes]],
        fps: float = 1.0,
    ) -> dict[str, Any]:
        session = self._get_session()
        if session is None:
            return {"status": "error", "error": "No active Gemini Live session."}
        return await session.start_screen_share(capture_fn, fps=fps)

    async def stop_screen_share(self) -> dict[str, Any]:
        session = self._get_session()
        if session is None:
            return {"status": "ok", "screen_sharing": False, "was_active": False}
        return await session.stop_screen_share()


def build_default_registry(
    settings: Settings,
    on_pending_changed=None,
    chrome_bridge: Any | None = None,
    memory_store: MemoryStore | None = None,
    vision_backend: ScreenCaptureBackend | None = None,
    frame_sender: Callable[[bytes], Awaitable[bool]] | None = None,
    screen_share_controller: Any | None = None,
) -> ToolRegistry:
    """Create the ToolRegistry with SafetyGate and all available tool plugins."""
    gate = SafetyGate(
        ttl_seconds=settings.confirmation_ttl_seconds,
        on_pending_changed=on_pending_changed,
    )
    registry = ToolRegistry(safety_gate=gate)

    # Persistent personal memory plugin
    store = memory_store or MemoryStore(settings.memory_db_path)
    registry.register_plugin(MemoryPlugin(store))

    # Screen & browser-tab vision plugin
    if settings.enable_vision:
        backend = vision_backend or ScreenCaptureBackend(
            chrome_bridge=chrome_bridge,
            max_width=settings.vision_max_width,
        )
        registry.register_plugin(
            VisionPlugin(
                backend=backend,
                frame_sender=frame_sender,
                screen_share_controller=screen_share_controller,
            )
        )

    # Register optional Slice 2-4 plugins if modules are present
    try:
        from ubuntu_gemini_app.tools.apps import AppLauncherPlugin

        registry.register_plugin(AppLauncherPlugin())
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.system import UbuntuSystemPlugin

        registry.register_plugin(UbuntuSystemPlugin())
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.files import LocalFilesPlugin

        registry.register_plugin(LocalFilesPlugin(allowed_dirs=settings.allowed_dir_paths))
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.workspace import GoogleWorkspacePlugin

        registry.register_plugin(GoogleWorkspacePlugin(settings=settings))
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.browser import BrowserControlPlugin

        registry.register_plugin(
            BrowserControlPlugin(settings=settings, chrome_bridge=chrome_bridge)
        )
    except ImportError:
        pass

    try:
        from ubuntu_gemini_app.tools.native import register_native_plugins

        register_native_plugins(registry, settings=settings)
    except ImportError:
        pass

    return registry


class VoiceAgentDaemon:
    """Runs always-listening local wake word + IPC hotkey trigger + Gemini Live session."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._active_session: GeminiLiveSession | None = None
        self._audio: AudioIOStream | None = None
        self._ipc = IPCServer(settings.ipc_socket_path, self._handle_ipc_command)
        self._indicator = StatusIndicator(
            settings.ipc_socket_path,
            enabled=settings.enable_ui,
            mode=settings.ui_mode,
        )
        self._chrome_bridge = ChromeExtensionBridgeServer(settings.chrome_bridge_socket_path)
        self._memory_store = MemoryStore(settings.memory_db_path)
        self._audio_env = AudioEnvironmentController()
        self._vision_backend = ScreenCaptureBackend(
            chrome_bridge=self._chrome_bridge,
            max_width=settings.vision_max_width,
        )
        self._pending_initial_capture = False
        self._pending_screen_share: tuple[str, float] | None = None
        self._registry = build_default_registry(
            settings,
            chrome_bridge=self._chrome_bridge,
            memory_store=self._memory_store,
            vision_backend=self._vision_backend,
            frame_sender=self._send_live_frame,
            screen_share_controller=_SessionScreenShareProxy(lambda: self._active_session),
        )
        self._mcp_bridge = None

    async def _send_live_frame(self, jpeg_bytes: bytes) -> bool:
        if self._active_session is None:
            return False
        return await self._active_session.send_image_frame(jpeg_bytes)

    def _make_capture_fn(self, source: str) -> Callable[[], Awaitable[bytes]]:
        src = source if source in ("desktop", "browser_tab") else "desktop"

        async def _capture() -> bytes:
            if src == "browser_tab":
                jpeg_bytes, _meta = await self._vision_backend.capture_browser_tab()
                return jpeg_bytes
            jpeg_bytes, _meta = await asyncio.to_thread(
                self._vision_backend.capture_desktop_screen
            )
            return jpeg_bytes

        return _capture

    def _on_status(self, event: StatusEvent) -> None:
        logger.info("[%s] %s", event.state.value, event.detail)
        self._ipc.publish_status(event)

    async def _handle_ipc_command(self, cmd: str, payload: dict[str, Any]) -> dict[str, Any]:
        if cmd == "trigger":
            if self._active_session is not None:
                await self._active_session.interrupt_speaking()
                return {"ok": True, "action": "interrupted"}
            self._wake_event.set()
            return {"ok": True, "action": "triggered"}
        if cmd == "interrupt":
            if self._active_session is not None:
                await self._active_session.interrupt_speaking()
                return {"ok": True, "action": "interrupted"}
            return {"ok": True, "action": "idle"}
        if cmd == "stop":
            if self._active_session is not None:
                self._active_session.request_stop()
            return {"ok": True, "action": "stopped_session"}
        if cmd == "mute":
            if self._audio is not None:
                self._audio.set_muted(True)
            self._on_status(StatusEvent(state=AgentState.MUTED, detail="Microphone muted", muted=True))
            return {"ok": True, "muted": True}
        if cmd == "unmute":
            if self._audio is not None:
                self._audio.set_muted(False)
            self._on_status(StatusEvent(state=AgentState.LISTENING, detail="Microphone unmuted", muted=False))
            return {"ok": True, "muted": False}
        if cmd == "toggle_mute":
            new_muted = not (self._audio.muted if self._audio else False)
            if self._audio is not None:
                self._audio.set_muted(new_muted)
            state = AgentState.MUTED if new_muted else (
                AgentState.LISTENING if self._active_session else AgentState.IDLE
            )
            self._on_status(
                StatusEvent(
                    state=state,
                    detail="Microphone muted" if new_muted else "Microphone active",
                    muted=new_muted,
                )
            )
            return {"ok": True, "muted": new_muted}
        if cmd == "chrome_bridge_status":
            return {"ok": True, **self._chrome_bridge.status()}
        if cmd == "chrome_bridge_rpc":
            method = str(payload.get("method") or "").strip()
            params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
            timeout = float(payload.get("timeout") or 15.0)
            if not method:
                return {"ok": False, "error": "method is required"}
            try:
                result = await self._chrome_bridge.request(method, params, timeout=timeout)
                return {"ok": True, "result": result}
            except ChromeBridgeNotConnectedError as exc:
                return {"ok": False, "not_connected": True, "error": str(exc)}
            except ChromeBridgeError as exc:
                return {"ok": False, "error": str(exc)}
        if cmd == "capture_screen":
            if not self.settings.enable_vision:
                return {"ok": False, "error": "Vision is disabled (ENABLE_VISION=false)."}
            if self._active_session is not None:
                try:
                    jpeg_bytes, meta = await asyncio.to_thread(
                        self._vision_backend.capture_desktop_screen
                    )
                    sent = await self._active_session.send_image_frame(jpeg_bytes)
                    if not sent:
                        return {"ok": False, "error": "Active session is not connected yet."}
                    return {
                        "ok": True,
                        "action": "captured",
                        "source": meta["source"],
                        "bytes": meta["bytes"],
                    }
                except ScreenCaptureError as exc:
                    return {"ok": False, "error": str(exc)}
            self._pending_initial_capture = True
            self._wake_event.set()
            return {"ok": True, "action": "waking_to_capture"}
        if cmd == "toggle_screen_share":
            if not self.settings.enable_vision:
                return {"ok": False, "error": "Vision is disabled (ENABLE_VISION=false)."}
            enabled = payload.get("enabled")
            source = str(payload.get("source") or "desktop")
            fps = float(payload.get("fps") or self.settings.screen_share_fps)
            if self._active_session is not None:
                should_enable = (
                    (not self._active_session.is_screen_sharing)
                    if enabled is None
                    else bool(enabled)
                )
                if not should_enable:
                    res = await self._active_session.stop_screen_share()
                    return {"ok": True, **res}
                res = await self._active_session.start_screen_share(
                    self._make_capture_fn(source),
                    fps=fps,
                )
                return {"ok": True, "source": source, **res}
            should_enable = True if enabled is None else bool(enabled)
            if should_enable:
                self._pending_screen_share = (source, fps)
                self._wake_event.set()
                return {
                    "ok": True,
                    "screen_sharing": True,
                    "source": source,
                    "action": "waking_for_screen_share",
                }
            self._pending_screen_share = None
            return {"ok": True, "screen_sharing": False}
        if cmd == "shutdown":
            self.request_shutdown()
            return {"ok": True, "action": "shutting_down"}
        return {"ok": False, "error": f"Unknown command: {cmd}"}

    def request_shutdown(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._active_session is not None:
            self._active_session.request_stop()

    async def run(self, *, enable_wake_word: bool = True) -> None:
        self.settings.ensure_api_key()
        await self._ipc.start()
        await self._chrome_bridge.start()
        await self._indicator.start()

        try:
            from ubuntu_gemini_app.tools.native.mcp_bridge import MCPBridgeManager

            self._mcp_bridge = MCPBridgeManager(self.settings.mcp_config_path)
            mcp_tools = await self._mcp_bridge.connect_and_register(self._registry)
            if mcp_tools:
                logger.info("Registered %d MCP tools: %s", len(mcp_tools), ", ".join(mcp_tools))
        except Exception as exc:
            logger.warning("MCP bridge skipped: %s", exc)

        self._audio = AudioIOStream(
            backend=self.settings.audio_backend,
            input_sample_rate=self.settings.input_sample_rate,
            output_sample_rate=self.settings.output_sample_rate,
            frame_ms=self.settings.frame_ms,
        )
        await self._audio.start()

        detector: WakeWordDetector | None = None
        if enable_wake_word:
            detector = WakeWordDetector(
                self.settings.wake_word_model,
                threshold=self.settings.wake_word_threshold,
                cooldown_seconds=self.settings.wake_word_cooldown_seconds,
            )
            detector.load()

        self._on_status(
            StatusEvent(
                state=AgentState.IDLE,
                detail=(
                    f"Say '{self.settings.wake_word_model}' or press hotkey"
                    if enable_wake_word
                    else "Waiting for hotkey trigger"
                ),
            )
        )

        try:
            while not self._stop_event.is_set():
                await self._wait_for_wake(detector)
                if self._stop_event.is_set():
                    break
                self._wake_event.clear()

                effective_echo, echo_reason = self._audio_env.resolve_echo_protection(
                    self.settings.echo_protection,
                    self.settings.auto_detect_headphones,
                )
                logger.info(
                    "Resolved echo protection: %s (%s)", effective_echo, echo_reason
                )

                pending_capture = self._pending_initial_capture
                self._pending_initial_capture = False
                pending_share = self._pending_screen_share
                self._pending_screen_share = None

                async def _on_connected(active_sess: GeminiLiveSession) -> None:
                    if pending_capture:
                        try:
                            jpeg_bytes, _meta = await asyncio.to_thread(
                                self._vision_backend.capture_desktop_screen
                            )
                            await active_sess.send_image_frame(jpeg_bytes)
                        except Exception as exc:
                            logger.warning("Pending initial screen capture failed: %s", exc)
                    if pending_share is not None:
                        share_src, share_fps = pending_share
                        await active_sess.start_screen_share(
                            self._make_capture_fn(share_src),
                            fps=share_fps,
                        )

                session = GeminiLiveSession(
                    self.settings,
                    self._registry,
                    self._audio,
                    on_status=self._on_status,
                    memory_store=self._memory_store,
                    echo_protection_override=effective_echo,
                )
                self._active_session = session
                try:
                    self._audio_env.duck_other_streams(
                        self.settings.auto_duck_media,
                        self.settings.duck_volume_percent,
                    )
                    await session.run(
                        on_connected=_on_connected if (pending_capture or pending_share) else None
                    )
                except Exception as exc:
                    logger.error("Live session ended with error: %s", exc)
                    await asyncio.sleep(1.0)
                finally:
                    self._audio_env.restore_other_streams()
                    self._active_session = None
                    if detector is not None:
                        detector.reset()
        finally:
            if self._mcp_bridge is not None:
                with contextlib.suppress(Exception):
                    await self._mcp_bridge.close()
            await self._audio.stop()
            await self._indicator.stop()
            await self._chrome_bridge.stop()
            await self._ipc.stop()

    async def _wait_for_wake(self, detector: WakeWordDetector | None) -> None:
        """Listen locally at zero API cost until wake word or IPC trigger fires."""
        if detector is None or self._audio is None:
            await self._wake_event.wait()
            return

        async def scan_mic() -> None:
            assert self._audio is not None
            async for frame in self._audio.read_frames():
                if self._stop_event.is_set() or self._wake_event.is_set():
                    return
                detection = detector.process_frame(frame)
                if detection is not None:
                    logger.info(
                        "Wake word detected: %s (score=%.2f)",
                        detection.model_name,
                        detection.score,
                    )
                    self._wake_event.set()
                    return

        mic_task = asyncio.create_task(scan_mic())
        wake_task = asyncio.create_task(self._wake_event.wait())
        stop_task = asyncio.create_task(self._stop_event.wait())
        try:
            await asyncio.wait(
                [mic_task, wake_task, stop_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (mic_task, wake_task, stop_task):
                if not t.done():
                    t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t


def _cmd_check(settings: Settings) -> int:
    print("=== Ubuntu Gemini Voice Agent Environment Check ===")
    try:
        settings.ensure_api_key()
        print("[OK] GEMINI_API_KEY configured")
    except RuntimeError as exc:
        print(f"[MISSING] {exc}")

    aec = check_pipewire_aec()
    print(f"[{'OK' if aec.aec_active else 'INFO'}] PipeWire AEC: {aec.recommendation}")

    audio_env = AudioEnvironmentController()
    hp_detected, hp_reason = audio_env.detect_headphones()
    eff_echo, echo_reason = audio_env.resolve_echo_protection(
        settings.echo_protection,
        settings.auto_detect_headphones,
    )
    print(
        f"[{'OK' if hp_detected else 'INFO'}] Headphones: "
        f"{'detected' if hp_detected else 'not detected'} ({hp_reason})"
    )
    print(
        f"[INFO] Effective echo protection: {eff_echo} "
        f"(configured={settings.echo_protection}, auto_detect={settings.auto_detect_headphones}; {echo_reason})"
    )
    print(
        f"[INFO] Media auto-ducking: mode={settings.auto_duck_media}, "
        f"duck_volume={settings.duck_volume_percent}%"
    )
    print(f"[INFO] Live model: {settings.gemini_live_model} (voice={settings.gemini_live_voice})")
    print(f"[INFO] Google Search grounding: {'enabled' if settings.enable_google_search else 'disabled'}")
    print(f"[INFO] Wake word: {settings.wake_word_model} (threshold={settings.wake_word_threshold})")
    print(f"[INFO] IPC socket: {settings.ipc_socket_path}")
    print(f"[INFO] Chrome bridge socket: {settings.chrome_bridge_socket_path} (backend={settings.browser_backend})")
    manifests = find_installed_manifests()
    bridge_proxy = IPCChromeBridgeProxy(settings.ipc_socket_path)
    bridge_status = bridge_proxy.status()
    print(
        f"[{'OK' if bridge_status.get('connected') else 'INFO'}] Chrome Extension Bridge: "
        f"manifest_installed={bool(manifests)}, connected={bool(bridge_status.get('connected'))}"
    )

    vision_backend = ScreenCaptureBackend(
        chrome_bridge=bridge_proxy,
        max_width=settings.vision_max_width,
    )
    vision_info = vision_backend.readiness()
    print(
        f"[{'OK' if (settings.enable_vision and vision_info['desktop_ready']) else 'INFO'}] Vision: "
        f"enabled={settings.enable_vision}, desktop_backends={vision_info['desktop_backends']}, "
        f"chrome_tab_ready={vision_info['chrome_bridge_connected']}, "
        f"max_width={settings.vision_max_width}px, proactive_video={settings.enable_proactive_video}"
    )

    mem_store = MemoryStore(settings.memory_db_path)
    print(f"[OK] Personal memory: {mem_store.count()} saved item(s) at {settings.memory_db_path}")

    print(f"[INFO] Allowed file dirs: {[str(p) for p in settings.allowed_dir_paths]}")
    reg = build_default_registry(settings, memory_store=mem_store, vision_backend=vision_backend)
    print(f"[OK] Registered tools ({len(reg.list_names())}): {', '.join(reg.list_names())}")
    try:
        from ubuntu_gemini_app.tools.workspace import WorkspaceAuthManager

        ws_status = WorkspaceAuthManager(settings).status()
        print(
            f"[{'OK' if ws_status['token_present'] else 'INFO'}] Google Workspace OAuth: "
            f"client_json={ws_status['client_json_exists']}, signed_in={ws_status['token_present']}"
        )
    except ImportError:
        pass
    return 0


def _cmd_auth_google(settings: Settings) -> int:
    from ubuntu_gemini_app.tools.workspace import WorkspaceAuthError, WorkspaceAuthManager

    mgr = WorkspaceAuthManager(settings)
    try:
        _creds, backend = mgr.authenticate_interactive()
        print(f"Google Workspace OAuth succeeded! Refresh token stored via: {backend}")
        return 0
    except WorkspaceAuthError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _cmd_setup_aec() -> int:
    path = configure_pipewire_aec()
    print(f"Wrote PipeWire AEC configuration to: {path}")
    print("Restart PipeWire to activate it:")
    print("  systemctl --user restart pipewire pipewire-pulse")
    return 0


def _cmd_install_chrome_bridge(extension_id: str | None = None) -> int:
    project_dir = Path(__file__).resolve().parents[2]
    manifest_json = project_dir / "chrome-extension" / "manifest.json"
    resolved_id = (extension_id or "").strip()
    if not resolved_id:
        resolved_id = (
            get_extension_id_from_manifest(manifest_json)
            if manifest_json.is_file()
            else DEFAULT_EXTENSION_ID
        )

    bin_dir = Path.home() / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    host_wrapper = bin_dir / "ubuntu-gemini-chrome-host"
    native_script = Path(__file__).resolve().parent / "tools" / "chrome_native_host.py"
    python_bin = shutil.which("python3", path="/usr/bin") or sys.executable
    host_wrapper.write_text(
        f"#!/usr/bin/env bash\nexec {python_bin!s} \"{native_script}\" \"$@\"\n",
        encoding="utf-8",
    )
    os.chmod(host_wrapper, 0o755)

    written = install_native_messaging_manifests(
        host_executable=host_wrapper,
        extension_ids=[resolved_id],
    )
    print(f"Installed Chrome Native Messaging host wrapper: {host_wrapper}")
    for path in written:
        print(f"Installed Native Messaging manifest:          {path}")
    print(f"Allowed Chrome extension ID:                  {resolved_id}")
    print("")
    print("Next steps in Google Chrome:")
    print("  1. Open chrome://extensions and enable Developer mode.")
    print("  2. Click 'Load unpacked' and select:")
    print(f"     {project_dir / 'chrome-extension'}")
    print("  3. Verify the extension badge turns green ('ON') or run: ubuntu-gemini-app browser-status")
    return 0


def _cmd_browser_status(settings: Settings, list_tabs: bool = False) -> int:
    manifests = [str(p) for p in find_installed_manifests()]
    proxy = IPCChromeBridgeProxy(settings.ipc_socket_path)
    status = proxy.status()
    out: dict[str, Any] = {
        "browser_backend": settings.browser_backend,
        "manifests": manifests,
        "bridge": status,
    }
    if list_tabs and status.get("connected"):
        try:
            out["tabs_result"] = asyncio.run(proxy.request("list_tabs", {}, timeout=10.0))
        except Exception as exc:
            out["tabs_error"] = str(exc)
    print(json.dumps(out, indent=2))
    return 0 if status.get("connected") else 1


def _cmd_setup_hotkey() -> int:
    project_dir = Path(__file__).resolve().parents[2]
    print("To bind a GNOME global keyboard shortcut:")
    print("  1. Open Settings -> Keyboard -> View and Customize Shortcuts -> Custom Shortcuts")
    print("  2. Add a shortcut with command:")
    print(f"     uv run --project {project_dir} ubuntu-gemini-app trigger")
    print("  3. Assign a convenient hotkey such as Super+G or Super+Space.")
    return 0


def _cmd_memory(settings: Settings, args: argparse.Namespace) -> int:
    store = MemoryStore(settings.memory_db_path)
    action = getattr(args, "memory_action", None) or "list"
    if action == "list":
        category = getattr(args, "category", None)
        items = store.recall(category=category, limit=100)
        if not items:
            print("No memories saved.")
            return 0
        for item in items:
            print(f"[{item['category']}] {item['key']}: {item['value']}")
        return 0
    if action == "add":
        rec = store.remember(
            key=args.key,
            value=args.value,
            category=getattr(args, "category", "general") or "general",
        )
        print(f"Saved [{rec['category']}] {rec['key']}: {rec['value']}")
        return 0
    if action == "delete":
        deleted = store.forget(args.key)
        if deleted:
            print(f"Deleted memory '{args.key.strip().lower()}'.")
            return 0
        print(f"Memory '{args.key}' not found.", file=sys.stderr)
        return 1
    if action == "clear":
        removed = store.clear()
        print(f"Cleared {removed} memory item(s).")
        return 0
    print(f"Unknown memory subcommand: {action}", file=sys.stderr)
    return 2


def cli(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(
        prog="ubuntu-gemini-app",
        description="Hands-free Gemini Live API voice agent for Ubuntu",
    )
    sub = parser.add_subparsers(dest="command", required=False)

    run_p = sub.add_parser("run", help="Start the always-listening voice agent daemon")
    run_p.add_argument("--no-wake-word", action="store_true", help="Trigger only via hotkey/IPC")
    run_p.add_argument("--no-ui", action="store_true", help="Disable GTK4 floating pill")

    sub.add_parser("trigger", help="Wake the daemon (or interrupt Gemini if currently speaking)")
    sub.add_parser("interrupt", help="Immediately interrupt Gemini mid-sentence and listen")
    sub.add_parser("launch", help="Wake the daemon if running, or start its systemd user service")
    sub.add_parser("stop", help="Stop the currently active voice conversation")
    sub.add_parser("mute", help="Mute the daemon microphone")
    sub.add_parser("unmute", help="Unmute the daemon microphone")
    sub.add_parser("status", help="Print current daemon status as JSON")
    sub.add_parser("check", help="Check environment, PipeWire AEC, API key, and tools")
    sub.add_parser("setup-aec", help="Write PipeWire user echo-cancellation config")
    sub.add_parser("setup-hotkey", help="Print GNOME custom keyboard shortcut instructions")
    sub.add_parser("auth-google", help="Sign in to Google Workspace via OAuth2 browser flow")

    install_bridge_p = sub.add_parser(
        "install-chrome-bridge",
        help="Install Chrome Native Messaging host manifest for the local browser extension",
    )
    install_bridge_p.add_argument(
        "--extension-id",
        default=None,
        help="Optional Chrome extension ID override (defaults to chrome-extension/manifest.json key ID)",
    )

    sub.add_parser(
        "chrome-bridge-host",
        help="Run Chrome Native Messaging host shim (invoked automatically by Chrome)",
    )

    browser_status_p = sub.add_parser(
        "browser-status",
        help="Check Chrome Extension Bridge connection status and optionally list open tabs",
    )
    browser_status_p.add_argument("--tabs", action="store_true", help="Also list open Chrome tabs")

    mem_p = sub.add_parser("memory", help="Inspect or manage local persistent personal memories")
    mem_sub = mem_p.add_subparsers(dest="memory_action", required=True)
    mem_list = mem_sub.add_parser("list", help="List saved memories")
    mem_list.add_argument("--category", default=None, help="Filter by category")
    mem_add = mem_sub.add_parser("add", help="Add or update a personal memory")
    mem_add.add_argument("key", help="Unique memory key (e.g. home_city)")
    mem_add.add_argument("value", help="Memory value")
    mem_add.add_argument("--category", default="general", help="Category (default: general)")
    mem_del = mem_sub.add_parser("delete", help="Delete a memory by key")
    mem_del.add_argument("key", help="Memory key to delete")
    mem_sub.add_parser("clear", help="Delete all saved memories")

    chat_p = sub.add_parser("chat", help="Run a single interactive Gemini Live session now")
    chat_p.add_argument("--text", default=None, help="Optional initial text message to send")

    args = parser.parse_args(argv)
    settings = load_settings()
    command = args.command or "run"

    if command == "check":
        return _cmd_check(settings)
    if command == "setup-aec":
        return _cmd_setup_aec()
    if command == "setup-hotkey":
        return _cmd_setup_hotkey()
    if command == "auth-google":
        return _cmd_auth_google(settings)
    if command == "install-chrome-bridge":
        return _cmd_install_chrome_bridge(extension_id=getattr(args, "extension_id", None))
    if command == "chrome-bridge-host":
        from ubuntu_gemini_app.tools.chrome_native_host import main as host_main

        return host_main(["--socket", str(settings.chrome_bridge_socket_path)])
    if command == "browser-status":
        return _cmd_browser_status(settings, list_tabs=bool(getattr(args, "tabs", False)))
    if command == "memory":
        return _cmd_memory(settings, args)
    if command == "launch":
        try:
            resp = send_ipc_command(settings.ipc_socket_path, "trigger")
            print(json.dumps(resp, indent=2))
            return 0 if resp.get("ok") else 1
        except OSError:
            import subprocess

            res = subprocess.run(
                ["systemctl", "--user", "start", "ubuntu-gemini-app.service"],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                print("Started ubuntu-gemini-app.service")
                return 0
            # Fallback to running directly if no systemd unit is installed
            command = "run"
    if command in ("trigger", "interrupt", "stop", "mute", "unmute", "status"):
        try:
            resp = send_ipc_command(settings.ipc_socket_path, command)
            print(json.dumps(resp, indent=2))
            return 0 if resp.get("ok") else 1
        except OSError as exc:
            print(f"Daemon is not running at {settings.ipc_socket_path}: {exc}", file=sys.stderr)
            return 1

    if command == "chat":
        async def _run_chat() -> None:
            audio = AudioIOStream(
                backend=settings.audio_backend,
                input_sample_rate=settings.input_sample_rate,
                output_sample_rate=settings.output_sample_rate,
                frame_ms=settings.frame_ms,
            )
            await audio.start()
            bridge_proxy = IPCChromeBridgeProxy(settings.ipc_socket_path)
            mem_store = MemoryStore(settings.memory_db_path)
            audio_env = AudioEnvironmentController()
            effective_echo, _echo_reason = audio_env.resolve_echo_protection(
                settings.echo_protection,
                settings.auto_detect_headphones,
            )
            session_ref: list[GeminiLiveSession | None] = [None]

            async def _send_chat_frame(jpeg_bytes: bytes) -> bool:
                sess = session_ref[0]
                return await sess.send_image_frame(jpeg_bytes) if sess is not None else False

            reg = build_default_registry(
                settings,
                chrome_bridge=bridge_proxy,
                memory_store=mem_store,
                frame_sender=_send_chat_frame,
                screen_share_controller=_SessionScreenShareProxy(lambda: session_ref[0]),
            )
            session = GeminiLiveSession(
                settings,
                reg,
                audio,
                on_status=lambda ev: print(f"[{ev.state.value}] {ev.detail}"),
                memory_store=mem_store,
                echo_protection_override=effective_echo,
            )
            session_ref[0] = session
            try:
                audio_env.duck_other_streams(
                    settings.auto_duck_media,
                    settings.duck_volume_percent,
                )
                await session.run(initial_text=args.text)
            finally:
                audio_env.restore_other_streams()
                await audio.stop()

        asyncio.run(_run_chat())
        return 0

    if command == "run":
        if getattr(args, "no_ui", False):
            settings.enable_ui = False
        daemon = VoiceAgentDaemon(settings)

        async def _run_daemon() -> None:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, daemon.request_shutdown)
            await daemon.run(enable_wake_word=not getattr(args, "no_wake_word", False))

        asyncio.run(_run_daemon())
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
