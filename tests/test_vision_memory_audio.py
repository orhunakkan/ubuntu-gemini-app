"""Offline unit tests for Vision, Google Search grounding, Persistent Memory, and Smart Audio Routing."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import io
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from typing import Any

from google.genai import types
from PIL import Image
import pytest

from ubuntu_gemini_app.audio.routing import AudioEnvironmentController
from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.live.prompt import build_system_prompt
from ubuntu_gemini_app.live.session import GeminiLiveSession
from ubuntu_gemini_app.main import VoiceAgentDaemon, build_default_registry, cli
from ubuntu_gemini_app.memory import MemoryPlugin, MemoryStore
from ubuntu_gemini_app.tools.registry import ToolRegistry
from ubuntu_gemini_app.tools.system import CommandResult
from ubuntu_gemini_app.tools.vision import (
    ScreenCaptureBackend,
    ScreenCaptureError,
    VisionPlugin,
    downscale_to_jpeg,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_png_bytes(width: int, height: int, color: tuple[int, int, int] = (40, 120, 220)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(width: int, height: int, color: tuple[int, int, int] = (20, 180, 90)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=color)
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class FakeLiveWS:
    """Minimal fake Gemini Live WebSocket session capturing send_realtime_input calls."""

    def __init__(self) -> None:
        self.realtime_inputs: list[dict[str, Any]] = []
        self.tool_responses: list[Any] = []

    async def send_realtime_input(self, **kwargs: Any) -> None:
        self.realtime_inputs.append(kwargs)

    async def send_tool_response(self, *, function_responses: list[Any]) -> None:
        self.tool_responses.extend(function_responses)

    async def receive(self):
        await asyncio.sleep(5)
        if False:
            yield None


# ---------------------------------------------------------------------------
# 1. Vision tests (resizing, desktop/tab capture, video= frame injection, screen share)
# ---------------------------------------------------------------------------


def test_downscale_to_jpeg_resizes_2560x1440_png_to_1280_jpeg() -> None:
    png_bytes = _make_png_bytes(2560, 1440)
    jpeg_bytes = downscale_to_jpeg(png_bytes, max_width=1280, quality=75)

    assert len(jpeg_bytes) > 0
    with Image.open(io.BytesIO(jpeg_bytes)) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        assert out.width == 1280
        assert out.height == 720


def test_chrome_extension_background_declares_capture_tab_capability() -> None:
    bg_js = (REPO_ROOT / "chrome-extension" / "background.js").read_text(encoding="utf-8")
    assert '"capture_tab"' in bg_js
    assert 'case "capture_tab":' in bg_js
    assert "captureVisibleTab" in bg_js


async def test_capture_screen_and_browser_tab_send_video_blob_not_media(tmp_path: Path) -> None:
    # Prepare a synthetic PNG written by mocked XDG Desktop Portal
    portal_file = tmp_path / "portal-shot.png"
    portal_file.write_bytes(_make_png_bytes(2560, 1440))

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        if "python" in argv[0] and "-c" in argv:
            return CommandResult(0, json.dumps({"uri": portal_file.as_uri()}), "")
        return CommandResult(1, "", "unexpected command")

    # Prepare a fake Chrome extension bridge returning base64 JPEG
    tab_jpeg = _make_jpeg_bytes(1920, 1080)

    class FakeChromeBridge:
        is_connected = True

        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0):
            self.calls.append((method, dict(params or {})))
            assert method == "capture_tab"
            return {
                "status": "ok",
                "mime_type": "image/jpeg",
                "image_base64": base64.b64encode(tab_jpeg).decode("ascii"),
                "tab_id": 77,
                "title": "Dashboard",
                "url": "https://example.com/dashboard",
            }

    bridge = FakeChromeBridge()
    backend = ScreenCaptureBackend(
        runner=fake_runner,
        chrome_bridge=bridge,
        max_width=1280,
        quality=75,
        which_fn=lambda name: "/usr/bin/python3" if name == "python3" else None,
    )

    fake_ws = FakeLiveWS()
    settings = Settings(_env_file=None, GEMINI_API_KEY="test-key")
    reg = ToolRegistry()
    live_session = GeminiLiveSession(settings, reg)
    live_session._live_session = fake_ws

    reg.register_plugin(
        VisionPlugin(
            backend=backend,
            frame_sender=live_session.send_image_frame,
            screen_share_controller=live_session,
        )
    )

    # 1. capture_screen
    res_desktop = await reg.dispatch("capture_screen", {})
    assert res_desktop["status"] == "ok"
    assert res_desktop["source"] == "xdg-desktop-portal"
    assert res_desktop["bytes"] > 0
    assert not portal_file.exists()  # temporary portal screenshot unlinked

    # 2. capture_browser_tab
    res_tab = await reg.dispatch("capture_browser_tab", {"tab_id": 77})
    assert res_tab["status"] == "ok"
    assert res_tab["source"] == "chrome_extension"
    assert res_tab["tab_id"] == 77
    assert res_tab["title"] == "Dashboard"
    assert bridge.calls == [("capture_tab", {"tab_id": 77, "quality": 75})]

    # Assert EVERY frame used `video=types.Blob(..., mime_type="image/jpeg")` and NEVER `media=`
    assert len(fake_ws.realtime_inputs) == 2
    for call in fake_ws.realtime_inputs:
        assert "video" in call
        assert "media" not in call
        blob = call["video"]
        assert isinstance(blob, types.Blob)
        assert blob.mime_type == "image/jpeg"
        assert blob.data is not None
        with Image.open(io.BytesIO(blob.data)) as sent_img:
            assert sent_img.format == "JPEG"
            assert sent_img.width == 1280


async def test_toggle_screen_share_sends_periodic_frames_and_stops_cleanly() -> None:
    small_jpeg = _make_jpeg_bytes(640, 360)

    class FakeBridge:
        is_connected = True

        async def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0):
            return {
                "status": "ok",
                "mime_type": "image/jpeg",
                "image_base64": base64.b64encode(small_jpeg).decode("ascii"),
                "tab_id": 5,
                "title": "Live Chart",
                "url": "https://example.com/chart",
            }

    fake_ws = FakeLiveWS()
    statuses: list[tuple[str, bool]] = []
    settings = Settings(_env_file=None, GEMINI_API_KEY="test-key")
    reg = ToolRegistry()
    live_session = GeminiLiveSession(
        settings,
        reg,
        on_status=lambda ev: statuses.append((ev.detail, ev.screen_sharing)),
    )
    live_session._active = True
    live_session._live_session = fake_ws

    backend = ScreenCaptureBackend(chrome_bridge=FakeBridge(), max_width=1280)
    reg.register_plugin(
        VisionPlugin(
            backend=backend,
            frame_sender=live_session.send_image_frame,
            screen_share_controller=live_session,
        )
    )

    started = await reg.dispatch(
        "toggle_screen_share",
        {"enabled": True, "source": "browser_tab", "fps": 2.0},
    )
    assert started["status"] == "ok"
    assert started["screen_sharing"] is True
    assert live_session.is_screen_sharing is True
    assert any(detail == "Screen sharing active" and sharing for detail, sharing in statuses)

    # Wait briefly for >= 2 frames at 2.0 FPS (0.5s interval -> immediate 1st frame + 2nd frame)
    await asyncio.sleep(0.65)
    assert len(fake_ws.realtime_inputs) >= 2
    assert all("video" in call and "media" not in call for call in fake_ws.realtime_inputs)

    # Stop explicitly via toggle_screen_share(False)
    stopped = await reg.dispatch("toggle_screen_share", {"enabled": False})
    assert stopped["status"] == "ok"
    assert stopped["screen_sharing"] is False
    assert live_session.is_screen_sharing is False
    count_after_stop = len(fake_ws.realtime_inputs)

    await asyncio.sleep(0.6)
    assert len(fake_ws.realtime_inputs) == count_after_stop

    # Also verify screen sharing stops automatically when session exits (_run_connection finally)
    fake_ws2 = FakeLiveWS()

    class FakeClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

        @asynccontextmanager
        async def _connect(self, *, model: str, config: Any):
            yield fake_ws2

    live2 = GeminiLiveSession(
        settings,
        ToolRegistry(),
        client_factory=lambda _key: FakeClient(),
    )

    async def _start_on_connect(sess: GeminiLiveSession) -> None:
        await sess.start_screen_share(lambda: asyncio.sleep(0, result=small_jpeg), fps=2.0)

        async def _stop_soon() -> None:
            await asyncio.sleep(0.15)
            sess.request_stop()

        asyncio.create_task(_stop_soon())

    await asyncio.wait_for(
        live2.run(play_chimes=False, on_connected=_start_on_connect),
        timeout=3.0,
    )
    assert live2.is_screen_sharing is False
    assert live2._screen_share_task is None
    assert any("video" in call for call in fake_ws2.realtime_inputs)


async def test_vision_graceful_errors_when_backends_unavailable() -> None:
    def failing_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        return CommandResult(1, "", "portal denied")

    backend = ScreenCaptureBackend(
        runner=failing_runner,
        chrome_bridge=None,
        which_fn=lambda _name: None,
    )
    with pytest.raises(ScreenCaptureError, match="Unable to capture desktop screen"):
        backend.capture_desktop_screen()

    reg = ToolRegistry()
    reg.register_plugin(VisionPlugin(backend=backend, frame_sender=None, screen_share_controller=None))

    desktop_err = await reg.dispatch("capture_screen", {})
    assert desktop_err["status"] == "error"
    assert "unable to capture desktop screen" in desktop_err["error"].lower()

    tab_err = await reg.dispatch("capture_browser_tab", {})
    assert tab_err["status"] == "error"
    assert "chrome extension bridge" in tab_err["error"].lower()


# ---------------------------------------------------------------------------
# 2. Google Search Grounding & Proactive Video tests
# ---------------------------------------------------------------------------


def test_build_live_config_google_search_toggle_and_proactive_video() -> None:
    reg = ToolRegistry()

    # Enabled by default
    s_on = Settings(
        _env_file=None,
        GEMINI_API_KEY="key",
        ENABLE_GOOGLE_SEARCH=True,
        ENABLE_PROACTIVE_VIDEO=True,
    )
    cfg_on = GeminiLiveSession(s_on, reg).build_live_config()
    assert cfg_on.tools is not None
    assert len(cfg_on.tools) == 2
    assert any(t.function_declarations for t in cfg_on.tools)
    assert any(t.google_search is not None for t in cfg_on.tools)
    assert cfg_on.proactivity is not None
    assert cfg_on.proactivity.proactive_video is True
    # Ensure turn_coverage is NOT set to TURN_INCLUDES_ONLY_ACTIVITY
    if cfg_on.realtime_input_config is not None:
        assert cfg_on.realtime_input_config.turn_coverage is None

    # Disabled
    s_off = Settings(
        _env_file=None,
        GEMINI_API_KEY="key",
        ENABLE_GOOGLE_SEARCH=False,
        ENABLE_PROACTIVE_VIDEO=False,
    )
    cfg_off = GeminiLiveSession(s_off, reg).build_live_config()
    assert cfg_off.tools is not None
    assert len(cfg_off.tools) == 1
    assert cfg_off.tools[0].function_declarations is not None
    assert all(t.google_search is None for t in cfg_off.tools)
    assert cfg_off.proactivity is None


# ---------------------------------------------------------------------------
# 3. Persistent MemoryStore, MemoryPlugin, Prompt Injection & CLI tests
# ---------------------------------------------------------------------------


async def test_memory_store_crud_permissions_prompt_cap_and_injection(tmp_path: Path) -> None:
    db_dir = tmp_path / "secure-mem"
    db_path = db_dir / "memory.db"
    store = MemoryStore(db_path)

    # Verify strict 0700 parent dir and 0600 DB permissions
    assert stat.S_IMODE(os.stat(db_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600

    # Register MemoryPlugin and exercise CRUD via ToolRegistry
    reg = ToolRegistry()
    reg.register_plugin(MemoryPlugin(store))

    r1 = await reg.dispatch(
        "remember_fact",
        {"key": "  Favorite_Coffee ", "value": "Oat latte", "category": "preference"},
    )
    assert r1["status"] == "ok"
    assert r1["memory"]["key"] == "favorite_coffee"
    assert r1["memory"]["value"] == "Oat latte"

    # Upsert same key updates value rather than creating duplicates
    r2 = await reg.dispatch(
        "remember_fact",
        {"key": "FAVORITE_COFFEE", "value": "Flat white", "category": "preference"},
    )
    assert r2["status"] == "ok"
    assert store.count() == 1
    assert store.recall()[0]["value"] == "Flat white"

    await reg.dispatch(
        "remember_fact",
        {"key": "work_editor", "value": "Neovim", "category": "work"},
    )

    # Recall with query & category filtering
    work_only = await reg.dispatch("recall_memories", {"category": "work"})
    assert work_only["status"] == "ok"
    assert work_only["count"] == 1
    assert work_only["memories"][0]["key"] == "work_editor"

    query_match = await reg.dispatch("recall_memories", {"query": "flat"})
    assert query_match["count"] == 1
    assert query_match["memories"][0]["key"] == "favorite_coffee"

    # System prompt injection via GeminiLiveSession(memory_store=store)
    settings = Settings(_env_file=None, GEMINI_API_KEY="key")
    live = GeminiLiveSession(settings, reg, memory_store=store)
    cfg = live.build_live_config()
    sys_text = cfg.system_instruction.parts[0].text
    assert "User Memory & Preferences:" in sys_text
    assert "- [preference] favorite_coffee: Flat white" in sys_text
    assert "- [work] work_editor: Neovim" in sys_text
    assert "Google Search grounding" in sys_text
    assert "capture_browser_tab" in sys_text
    assert "capture_screen" in sys_text
    assert "remember_fact" in sys_text

    # Forget single memory
    forgot = await reg.dispatch("forget_memory", {"key": "FAVORITE_COFFEE"})
    assert forgot["status"] == "ok"
    assert forgot["deleted"] is True
    assert store.count() == 1
    assert store.forget("nonexistent_key") is False

    # Format length capping
    for i in range(30):
        store.remember(f"note_{i}", "x" * 120, category="notes")
    formatted = store.format_for_prompt(max_items=25, max_chars=400)
    assert len(formatted) <= 400
    assert formatted.startswith("- [notes]")

    # Clear removes all items
    removed = store.clear()
    assert removed == 31
    assert store.count() == 0
    assert store.format_for_prompt() == ""
    assert "User Memory & Preferences:" not in build_system_prompt(memory_block="")


def test_memory_cli_subcommands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "cli-memory.db"
    monkeypatch.setenv("MEMORY_DB_PATH", str(db_path))

    assert cli(["memory", "add", "city", "Austin", "--category", "personal"]) == 0
    assert "Saved [personal] city: Austin" in capsys.readouterr().out

    assert cli(["memory", "list", "--category", "personal"]) == 0
    assert "[personal] city: Austin" in capsys.readouterr().out

    assert cli(["memory", "delete", "city"]) == 0
    assert "Deleted memory 'city'" in capsys.readouterr().out

    assert cli(["memory", "add", "a", "1"]) == 0
    assert cli(["memory", "add", "b", "2"]) == 0
    capsys.readouterr()
    assert cli(["memory", "clear"]) == 0
    assert "Cleared 2 memory item(s)." in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 4. Audio Routing (Headphone Detection & PipeWire/MPRIS Ducking) tests
# ---------------------------------------------------------------------------


def test_audio_routing_headphone_detection_and_echo_protection_resolution() -> None:
    def _make_controller(default_sink: str, sinks_json: list[dict[str, Any]]) -> AudioEnvironmentController:
        def runner(argv: list[str], stdin_text: str | None) -> CommandResult:
            if argv == ["pactl", "get-default-sink"]:
                return CommandResult(0, default_sink, "")
            if argv == ["pactl", "--format=json", "list", "sinks"]:
                return CommandResult(0, json.dumps(sinks_json), "")
            return CommandResult(1, "", "unsupported")

        return AudioEnvironmentController(runner=runner)

    # Case 1: Bluetooth A2DP headset -> auto switches to "off"
    bt_ctrl = _make_controller(
        "bluez_output.AA_BB_CC.a2dp-sink",
        [
            {
                "name": "bluez_output.AA_BB_CC.a2dp-sink",
                "description": "WH-1000XM5",
                "active_port": "headset-output",
                "ports": [{"name": "headset-output", "description": "Headset", "type": "Headset"}],
                "properties": {"device.form_factor": "headset"},
            }
        ],
    )
    assert bt_ctrl.detect_headphones()[0] is True
    eff_bt, reason_bt = bt_ctrl.resolve_echo_protection("auto", True)
    assert eff_bt == "off"
    assert "full-duplex" in reason_bt

    # Case 2: Wired headphones -> auto switches to "off"
    wired_ctrl = _make_controller(
        "alsa_output.pci-0000_00_1f.3.analog-stereo",
        [
            {
                "name": "alsa_output.pci-0000_00_1f.3.analog-stereo",
                "description": "Built-in Audio Analog Stereo",
                "active_port": "analog-output-headphones",
                "ports": [{"name": "analog-output-headphones", "description": "Headphones", "type": "Headphones"}],
                "properties": {"device.form_factor": "internal"},
            }
        ],
    )
    assert wired_ctrl.detect_headphones()[0] is True
    assert wired_ctrl.resolve_echo_protection("auto", True)[0] == "off"

    # Case 3: Laptop speakers -> stays "auto"
    spk_ctrl = _make_controller(
        "alsa_output.pci-0000_00_1f.3.analog-stereo",
        [
            {
                "name": "alsa_output.pci-0000_00_1f.3.analog-stereo",
                "description": "Built-in Audio Analog Stereo",
                "active_port": "analog-output-speaker",
                "ports": [{"name": "analog-output-speaker", "description": "Speakers", "type": "Speaker"}],
                "properties": {"device.form_factor": "internal"},
            }
        ],
    )
    assert spk_ctrl.detect_headphones()[0] is False
    eff_spk, reason_spk = spk_ctrl.resolve_echo_protection("auto", True)
    assert eff_spk == "auto"
    assert "speakers active" in reason_spk

    # Case 4: Explicit "half_duplex" or "off" is NEVER overridden even with headphones/speakers
    assert bt_ctrl.resolve_echo_protection("half_duplex", True) == ("half_duplex", "explicit config")
    assert spk_ctrl.resolve_echo_protection("off", True) == ("off", "explicit config")
    assert bt_ctrl.resolve_echo_protection("auto", False) == ("auto", "explicit config")

    # Case 5: pactl unavailable fails gracefully
    err_ctrl = AudioEnvironmentController(runner=lambda _argv, _in: CommandResult(127, "", "not found"))
    assert err_ctrl.detect_headphones() == (False, "pactl unavailable")


def test_audio_routing_ducks_non_agent_streams_and_restores_exact_volumes() -> None:
    volume_commands: list[tuple[str, str]] = []
    sink_inputs_json = [
        {
            "index": 10,
            "volume": {"front-left": {"value_percent": "100%"}},
            "properties": {
                "application.name": "pacat",
                "application.process.binary": "pacat",
            },
        },
        {
            "index": 11,
            "volume": {"front-left": {"value_percent": "100%"}},
            "properties": {
                "node.name": "ubuntu_gemini_aec_playback",
                "device.description": "Echo-Cancel Playback",
            },
        },
        {
            "index": 21,
            "volume": {
                "front-left": {"value_percent": "85%"},
                "front-right": {"value_percent": "85%"},
            },
            "properties": {
                "application.name": "Spotify",
                "application.process.binary": "spotify",
            },
        },
        {
            "index": 22,
            "volume": {
                "front-left": {"value_percent": "60%"},
                "front-right": {"value_percent": "60%"},
            },
            "properties": {
                "application.name": "Google Chrome",
                "application.process.binary": "chrome",
            },
        },
        {
            "index": 23,
            "volume": {"front-left": {"value_percent": "15%"}},
            "properties": {
                "application.name": "Quiet App",
                "application.process.binary": "quiet",
            },
        },
    ]

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv == ["pactl", "--format=json", "list", "sink-inputs"]:
            return CommandResult(0, json.dumps(sink_inputs_json), "")
        if argv[:2] == ["pactl", "set-sink-input-volume"]:
            volume_commands.append((argv[2], argv[3]))
            return CommandResult(0, "", "")
        return CommandResult(1, "", "unexpected")

    ctrl = AudioEnvironmentController(runner=fake_runner)

    # Simulate session failure inside try/finally guaranteeing restore_other_streams
    with pytest.raises(RuntimeError, match="boom"):
        try:
            res = ctrl.duck_other_streams("duck", 20)
            assert res["status"] == "ok"
            assert res["ducked_count"] == 2
            assert res["ducked_streams"] == {21: 85, 22: 60}
            # pacat (#10), AEC playback (#11), and already-quiet (#23) must NOT be touched
            assert volume_commands == [("21", "20%"), ("22", "20%")]
            raise RuntimeError("boom")
        finally:
            ctrl.restore_other_streams()

    # Exact prior volumes restored and state cleared
    assert volume_commands == [("21", "20%"), ("22", "20%"), ("21", "85%"), ("22", "60%")]
    assert ctrl._ducked_streams == {}


def test_audio_routing_pause_mode_pauses_playing_mpris_and_resumes_on_restore() -> None:
    calls: list[tuple[str, str]] = []

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        if "org.freedesktop.DBus.ListNames" in argv:
            return CommandResult(
                0,
                "(['org.mpris.MediaPlayer2.spotify', 'org.mpris.MediaPlayer2.vlc'],)",
                "",
            )
        dest = argv[argv.index("--dest") + 1]
        method = argv[argv.index("--method") + 1]
        if method == "org.freedesktop.DBus.Properties.Get":
            if dest.endswith("spotify"):
                return CommandResult(0, "(<'Playing'>,)", "")
            return CommandResult(0, "(<'Paused'>,)", "")
        calls.append((dest, method))
        return CommandResult(0, "()", "")

    ctrl = AudioEnvironmentController(runner=fake_runner)
    res = ctrl.duck_other_streams("pause", 20)
    assert res["status"] == "ok"
    assert res["paused_players"] == ["org.mpris.MediaPlayer2.spotify"]
    assert calls == [("org.mpris.MediaPlayer2.spotify", "org.mpris.MediaPlayer2.Player.Pause")]

    ctrl.restore_other_streams()
    assert calls == [
        ("org.mpris.MediaPlayer2.spotify", "org.mpris.MediaPlayer2.Player.Pause"),
        ("org.mpris.MediaPlayer2.spotify", "org.mpris.MediaPlayer2.Player.Play"),
    ]
    assert ctrl._paused_players == []


def test_build_default_registry_registers_vision_and_memory_tools(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        MEMORY_DB_PATH=tmp_path / "mem.db",
        ENABLE_VISION=True,
    )
    reg = build_default_registry(settings)
    names = set(reg.list_names())
    assert {
        "capture_screen",
        "capture_browser_tab",
        "toggle_screen_share",
        "remember_fact",
        "recall_memories",
        "forget_memory",
    } <= names


async def test_daemon_ipc_capture_screen_and_toggle_screen_share(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        MEMORY_DB_PATH=tmp_path / "mem.db",
        HISTORY_DB_PATH=tmp_path / "hist.db",
        AUDIT_DB_PATH=tmp_path / "audit.db",
        USAGE_DB_PATH=tmp_path / "usage.db",
        PREFERENCES_PATH=tmp_path / "prefs.toml",
        IPC_SOCKET_PATH=tmp_path / "agent.sock",
        CHROME_BRIDGE_SOCKET_PATH=tmp_path / "chrome.sock",
        ENABLE_UI=False,
    )
    daemon = VoiceAgentDaemon(settings)

    # When idle, capture_screen wakes the daemon and marks pending capture
    r_wake = await daemon._handle_ipc_command("capture_screen", {})
    assert r_wake["ok"] is True
    assert r_wake["action"] == "waking_to_capture"
    assert daemon._pending_initial_capture is True
    assert daemon._wake_event.is_set()

    # When idle, toggle_screen_share wakes the daemon and schedules screen sharing
    daemon._wake_event.clear()
    r_share = await daemon._handle_ipc_command("toggle_screen_share", {"source": "desktop"})
    assert r_share["ok"] is True
    assert r_share["screen_sharing"] is True
    assert daemon._pending_screen_share is not None
    assert daemon._wake_event.is_set()
