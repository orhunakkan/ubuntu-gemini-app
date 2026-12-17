"""Offline unit tests for Push-to-Talk, Preferences Store, Runtime Switching, Tool Audit Log, and Usage Meter."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import stat
import time
from types import SimpleNamespace
from typing import Any

from google.genai import types
import numpy as np
import pytest

from ubuntu_gemini_app.config import Settings, load_settings
from ubuntu_gemini_app.config_store import (
    CURATED_VOICES,
    EDITABLE_PREF_KEYS,
    load_preferences,
    save_preferences,
)
from ubuntu_gemini_app.live.session import GeminiLiveSession
from ubuntu_gemini_app.main import VoiceAgentDaemon, build_default_registry, cli
from ubuntu_gemini_app.safety.audit import AuditLogger, redact_args
from ubuntu_gemini_app.safety.gate import RiskTier, SafetyGate
from ubuntu_gemini_app.state import AgentState, StatusEvent
from ubuntu_gemini_app.tools.preferences import PreferencesPlugin
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolRegistry
from ubuntu_gemini_app.ui.indicator import IPCServer, send_ipc_command
from ubuntu_gemini_app.usage import UsageTracker, format_usage_today_label


# ---------------------------------------------------------------------------
# 1. Push-to-Talk (manual_vad, activity_start / activity_end, IPC toggle)
# ---------------------------------------------------------------------------


def test_live_config_manual_vad_disables_automatic_activity_detection() -> None:
    settings = Settings(_env_file=None, GEMINI_API_KEY="test-key")
    reg = ToolRegistry()

    ptt_session = GeminiLiveSession(settings, reg, manual_vad=True)
    cfg = ptt_session.build_live_config()
    assert cfg.realtime_input_config is not None
    aad = cfg.realtime_input_config.automatic_activity_detection
    assert aad is not None
    assert aad.disabled is True

    normal_session = GeminiLiveSession(settings, reg, manual_vad=False)
    cfg_normal = normal_session.build_live_config()
    assert cfg_normal.realtime_input_config is not None
    assert cfg_normal.realtime_input_config.automatic_activity_detection is not None
    assert cfg_normal.realtime_input_config.automatic_activity_detection.disabled is not True


async def test_ptt_press_and_release_send_activity_markers_and_gate_mic_frames() -> None:
    frame_a = b"\x11\x00" * 1280
    frame_b = b"\x22\x00" * 1280
    frame_c = b"\x33\x00" * 1280

    class FakePTTWS:
        def __init__(self) -> None:
            self.realtime_inputs: list[dict[str, Any]] = []

        async def send_realtime_input(self, **kwargs: Any) -> None:
            self.realtime_inputs.append(kwargs)

    class ControllableAudio:
        muted = False

        def __init__(self) -> None:
            self.flushed = 0
            self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        async def read_frames(self):
            while True:
                item = await self.queue.get()
                if item is None:
                    break
                yield item

        async def write_audio(self, pcm_24khz: bytes) -> None:
            pass

        async def flush_playback(self) -> None:
            self.flushed += 1

    settings = Settings(_env_file=None, GEMINI_API_KEY="test-key", ECHO_PROTECTION="off")
    audio = ControllableAudio()
    ws = FakePTTWS()
    statuses: list[StatusEvent] = []
    session = GeminiLiveSession(
        settings,
        ToolRegistry(),
        audio,
        on_status=statuses.append,
        manual_vad=True,
    )
    session._active = True
    session._live_session = ws

    mic_task = asyncio.create_task(session._mic_send_loop(ws))

    # Before ptt_press: mic frames must be skipped (not streamed to Gemini)
    await audio.queue.put(frame_a)
    await asyncio.sleep(0.05)
    assert [inp for inp in ws.realtime_inputs if "audio" in inp] == []

    # ptt_press sends activity_start, flushes playback, and unlocks streaming
    assert await session.ptt_press() is True
    assert session.is_ptt_holding is True
    assert audio.flushed == 1
    assert any(isinstance(inp.get("activity_start"), types.ActivityStart) for inp in ws.realtime_inputs)
    assert statuses[-1].state == AgentState.LISTENING
    assert "Push-to-Talk" in statuses[-1].detail

    await audio.queue.put(frame_b)
    await asyncio.sleep(0.05)
    audio_sent = [inp["audio"].data for inp in ws.realtime_inputs if "audio" in inp]
    assert audio_sent == [frame_b]

    # ptt_release sends activity_end and pauses streaming again
    assert await session.ptt_release() is True
    assert session.is_ptt_holding is False
    assert any(isinstance(inp.get("activity_end"), types.ActivityEnd) for inp in ws.realtime_inputs)
    assert statuses[-1].state == AgentState.THINKING

    # Releasing again when already idle is a safe no-op returning False
    assert await session.ptt_release() is False

    await audio.queue.put(frame_c)
    await asyncio.sleep(0.05)
    audio_sent_after = [inp["audio"].data for inp in ws.realtime_inputs if "audio" in inp]
    assert audio_sent_after == [frame_b]

    await audio.queue.put(None)
    await mic_task


async def test_ipc_ptt_toggle_alternates_press_and_release_cleanly(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        ACTIVATION_MODE="push_to_talk",
        MEMORY_DB_PATH=tmp_path / "mem.db",
        HISTORY_DB_PATH=tmp_path / "hist.db",
        AUDIT_DB_PATH=tmp_path / "audit.db",
        USAGE_DB_PATH=tmp_path / "usage.db",
        PREFERENCES_PATH=tmp_path / "preferences.toml",
        IPC_SOCKET_PATH=tmp_path / "agent.sock",
        CHROME_BRIDGE_SOCKET_PATH=tmp_path / "chrome.sock",
        ENABLE_UI=False,
    )
    daemon = VoiceAgentDaemon(settings)

    # 1. From idle: first toggle wakes daemon in PTT mode with holding=True
    r1 = await daemon._handle_ipc_command("ptt_toggle", {})
    assert r1["ok"] is True
    assert r1["holding"] is True
    assert daemon._pending_ptt_mode is True
    assert daemon._pending_ptt_holding is True
    assert daemon._wake_event.is_set()

    # 2. Simulate daemon creating the active PTT session
    class FakeWS:
        def __init__(self) -> None:
            self.inputs: list[dict[str, Any]] = []

        async def send_realtime_input(self, **kwargs: Any) -> None:
            self.inputs.append(kwargs)

    ws = FakeWS()
    sess = GeminiLiveSession(settings, daemon._registry, manual_vad=True, ptt_holding=True)
    sess._live_session = ws
    daemon._active_session = sess
    daemon._pending_ptt_mode = False
    daemon._pending_ptt_holding = False

    # Second toggle while holding -> calls ptt_release (sends activity_end)
    r2 = await daemon._handle_ipc_command("ptt_toggle", {})
    assert r2["ok"] is True
    assert r2["holding"] is False
    assert sess.is_ptt_holding is False
    assert any(isinstance(i.get("activity_end"), types.ActivityEnd) for i in ws.inputs)

    # Third toggle while in PTT session (not holding) -> calls ptt_press (sends activity_start)
    r3 = await daemon._handle_ipc_command("ptt_toggle", {})
    assert r3["ok"] is True
    assert r3["holding"] is True
    assert sess.is_ptt_holding is True
    assert any(isinstance(i.get("activity_start"), types.ActivityStart) for i in ws.inputs)

    # Verify push_to_talk mode skips wake-word scanning in _wait_for_wake
    class NeverCalledDetector:
        def process_frame(self, _frame: bytes):
            raise AssertionError("Wake word detector must not scan in push_to_talk mode")

    daemon._wake_event.clear()

    async def _wake_soon() -> None:
        await asyncio.sleep(0.02)
        daemon._wake_event.set()

    waker = asyncio.create_task(_wake_soon())
    await asyncio.wait_for(daemon._wait_for_wake(NeverCalledDetector()), timeout=1.0)  # type: ignore[arg-type]
    await waker


def test_setup_hotkey_cli_includes_ptt_toggle(capsys) -> None:
    assert cli(["setup-hotkey"]) == 0
    out = capsys.readouterr().out
    assert "ubuntu-gemini-app ptt toggle" in out


# ---------------------------------------------------------------------------
# 2. Preferences Store, Precedence & Runtime Switching
# ---------------------------------------------------------------------------


def test_preferences_store_permissions_validation_and_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefs_dir = tmp_path / "cfg"
    prefs_path = prefs_dir / "preferences.toml"

    # Reject secret & unknown keys
    with pytest.raises(ValueError, match="gemini_api_key"):
        save_preferences(prefs_path, {"gemini_api_key": "should-never-be-saved"})
    assert not prefs_path.exists()

    with pytest.raises(ValueError, match="not_a_real_setting"):
        save_preferences(prefs_path, {"not_a_real_setting": 123})

    # Reject invalid values before writing
    with pytest.raises(ValueError):
        save_preferences(prefs_path, {"gemini_thinking_level": "extreme"})
    assert not prefs_path.exists()

    # Valid save writes atomic 0600 TOML in 0700 dir
    saved = save_preferences(
        prefs_path,
        {
            "gemini_live_voice": "Puck",
            "gemini_thinking_level": "medium",
            "echo_protection": "half_duplex",
            "inactivity_timeout_seconds": 40.0,
            "activation_mode": "push_to_talk",
        },
    )
    assert saved["gemini_live_voice"] == "Puck"
    assert stat.S_IMODE(os.stat(prefs_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(prefs_path).st_mode) == 0o600

    loaded = load_preferences(prefs_path)
    assert loaded["gemini_live_voice"] == "Puck"
    assert loaded["gemini_thinking_level"] == "medium"
    assert "gemini_api_key" not in loaded
    assert len(CURATED_VOICES) == 24
    assert "gemini_api_key" not in EDITABLE_PREF_KEYS

    # Test strict precedence: defaults < .env < preferences.toml < process env vars
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "GEMINI_API_KEY=dotenv-secret-key",
                "GEMINI_LIVE_VOICE=Charon",
                "GEMINI_THINKING_LEVEL=low",
                "ECHO_PROTECTION=auto",
                "BROWSER_BACKEND=cdp",
                f"PREFERENCES_PATH={prefs_path}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Ensure clean env for tested keys, then set one explicit process env override
    for var in (
        "GEMINI_API_KEY",
        "GEMINI_LIVE_VOICE",
        "GEMINI_THINKING_LEVEL",
        "ECHO_PROTECTION",
        "BROWSER_BACKEND",
        "ACTIVATION_MODE",
        "PREFERENCES_PATH",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ECHO_PROTECTION", "off")

    resolved = load_settings(env_file=env_file)
    assert resolved.gemini_api_key == "dotenv-secret-key"  # from .env (never in prefs)
    assert resolved.browser_backend == "cdp"  # from .env (not in prefs)
    assert resolved.gemini_live_voice == "Puck"  # preferences.toml overrides .env
    assert resolved.gemini_thinking_level == "medium"  # preferences.toml overrides .env
    assert resolved.echo_protection == "off"  # process env overrides preferences.toml
    assert resolved.activation_mode == "push_to_talk"  # from preferences.toml


async def test_runtime_echo_switch_immediate_and_voice_thinking_persist(tmp_path: Path) -> None:
    prefs_path = tmp_path / "preferences.toml"
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        ECHO_PROTECTION="half_duplex",
        GEMINI_LIVE_VOICE="Kore",
        GEMINI_THINKING_LEVEL="minimal",
        PREFERENCES_PATH=prefs_path,
        MEMORY_DB_PATH=tmp_path / "mem.db",
        HISTORY_DB_PATH=tmp_path / "hist.db",
        AUDIT_DB_PATH=tmp_path / "audit.db",
        USAGE_DB_PATH=tmp_path / "usage.db",
        IPC_SOCKET_PATH=tmp_path / "agent.sock",
        CHROME_BRIDGE_SOCKET_PATH=tmp_path / "chrome.sock",
        ENABLE_UI=False,
    )
    daemon = VoiceAgentDaemon(settings)

    # Verify PreferencesPlugin tools are registered in default registry
    for tool_name in (
        "get_agent_settings",
        "set_voice",
        "set_thinking_level",
        "set_echo_protection",
    ):
        assert daemon._registry.get(tool_name) is not None

    # Set up active session streaming frames during playback to prove dynamic echo_protection switch
    speech_frame = np.full(1280, 1200, dtype="<i2").tobytes()
    sent_frames: list[bytes] = []

    class FakeWS:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            if "audio" in kwargs:
                sent_frames.append(kwargs["audio"].data)

    class SteppedAudio:
        muted = False

        def __init__(self) -> None:
            self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        def is_playing_output(self, tail: float = 0.5) -> bool:
            return True

        async def read_frames(self):
            while True:
                item = await self.queue.get()
                if item is None:
                    break
                yield item

        async def write_audio(self, pcm: bytes) -> None:
            pass

        async def flush_playback(self) -> None:
            pass

    audio = SteppedAudio()
    session = GeminiLiveSession(settings, daemon._registry, audio)
    session._active = True
    daemon._active_session = session

    mic_task = asyncio.create_task(session._mic_send_loop(FakeWS()))

    # Frame 1 while half_duplex -> must be zeroed silence
    await audio.queue.put(speech_frame)
    await asyncio.sleep(0.04)
    assert len(sent_frames) == 1
    assert sent_frames[0] == b"\x00" * len(speech_frame)

    # Switch echo_protection to "off" via runtime tool -> next frame passes raw immediately!
    res_echo = await daemon._registry.dispatch("set_echo_protection", {"mode": "off"})
    assert res_echo["status"] == "ok"
    assert res_echo["applied_immediately"] is True
    assert settings.echo_protection == "off"

    await audio.queue.put(speech_frame)
    await asyncio.sleep(0.04)
    assert len(sent_frames) == 2
    assert sent_frames[1] == speech_frame

    await audio.queue.put(None)
    await mic_task

    # Switch voice (apply_now=True schedules clean reconnect) and thinking level
    session._model_speaking_turn = True
    res_voice = await daemon._registry.dispatch(
        "set_voice", {"voice_name": "puck", "apply_now": True}
    )
    assert res_voice["status"] == "ok"
    assert res_voice["voice"] == "Puck"
    assert res_voice["reconnecting_after_turn"] is True
    assert session._reconnect_after_turn is True

    res_think = await daemon._registry.dispatch("set_thinking_level", {"level": "high"})
    assert res_think["status"] == "ok"
    assert res_think["thinking_level"] == "high"

    # Confirm persisted in preferences.toml
    persisted = load_preferences(prefs_path)
    assert persisted["echo_protection"] == "off"
    assert persisted["gemini_live_voice"] == "Puck"
    assert persisted["gemini_thinking_level"] == "high"

    # Verify IPC get_settings & update_settings live reload + restart_required + secret rejection
    bad_ipc = await daemon._handle_ipc_command(
        "update_settings", {"updates": {"gemini_api_key": "evil"}}
    )
    assert bad_ipc["ok"] is False

    new_dir = tmp_path / "extra_allowed"
    new_dir.mkdir()
    ok_ipc = await daemon._handle_ipc_command(
        "update_settings",
        {
            "updates": {
                "confirmation_ttl_seconds": 120.0,
                "allowed_dirs": str(new_dir),
                "ui_mode": "pill",
            }
        },
    )
    assert ok_ipc["ok"] is True
    assert ok_ipc["restart_required"] == ["ui_mode"]
    assert daemon._registry.safety_gate.ttl_seconds == 120.0
    assert daemon._file_manager is not None
    assert daemon._file_manager.allowed_dirs == [new_dir.resolve()]

    got = await daemon._handle_ipc_command("get_settings", {})
    assert got["ok"] is True
    assert "gemini_api_key" not in got["settings"]
    assert got["settings"]["gemini_live_voice"] == "Puck"
    assert len(got["curated_voices"]) == 24


# ---------------------------------------------------------------------------
# 3. Audit Log & Secret Redaction
# ---------------------------------------------------------------------------


def test_redact_args_scrubs_nested_secrets_and_truncates_strings() -> None:
    long_body = "x" * 700
    payload = {
        "username": "alice",
        "password": "super-secret-password",
        "nested": {
            "api_key": "AIza-fake",
            "api-key": "another-key",
            "auth_token": "tok-123",
            "headers": {
                "Authorization": "Bearer abcdef",
                "Cookie": "sid=xyz",
                "X-Safe": "hello",
            },
            "credential_blob": "cred-val",
        },
        "items": [
            {"passwd": "p1", "client_secret": "s1", "note": long_body},
        ],
    }
    redacted = redact_args(payload)
    assert redacted["username"] == "alice"
    assert redacted["password"] == "[REDACTED]"
    assert redacted["nested"]["api_key"] == "[REDACTED]"
    assert redacted["nested"]["api-key"] == "[REDACTED]"
    assert redacted["nested"]["auth_token"] == "[REDACTED]"
    assert redacted["nested"]["headers"]["Authorization"] == "[REDACTED]"
    assert redacted["nested"]["headers"]["Cookie"] == "[REDACTED]"
    assert redacted["nested"]["headers"]["X-Safe"] == "hello"
    assert redacted["nested"]["credential_blob"] == "[REDACTED]"
    assert redacted["items"][0]["passwd"] == "[REDACTED]"
    assert redacted["items"][0]["client_secret"] == "[REDACTED]"
    assert redacted["items"][0]["note"].endswith("…[truncated]")
    assert len(redacted["items"][0]["note"]) == 500 + len("…[truncated]")


async def test_audit_logger_records_all_outcomes_permissions_and_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    db_path = tmp_path / "audit_dir" / "audit.db"
    audit = AuditLogger(db_path)

    assert stat.S_IMODE(os.stat(db_path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600

    gate = SafetyGate(ttl_seconds=60.0, audit_logger=audit)
    reg = ToolRegistry(safety_gate=gate, audit_logger=audit)

    reg.register(
        ToolDefinition(
            name="read_secret_test",
            description="Read test",
            parameters={"type": "object", "properties": {"api_key": {"type": "string"}}},
            handler=lambda api_key="": {"status": "ok", "summary": "read ok"},
            risk_tier=RiskTier.READ,
        )
    )
    reg.register(
        ToolDefinition(
            name="safe_mutate_test",
            description="Safe mutate test",
            parameters={"type": "object", "properties": {"val": {"type": "string"}}},
            handler=lambda val="": {"status": "ok", "summary": f"set {val}"},
            risk_tier=RiskTier.SAFE_MUTATE,
        )
    )
    reg.register(
        ToolDefinition(
            name="dangerous_delete_test",
            description="Confirm required test",
            parameters={"type": "object", "properties": {"target": {"type": "string"}, "password": {"type": "string"}}},
            handler=lambda target="", password="": {"status": "deleted", "target": target},
            risk_tier=RiskTier.CONFIRM_REQUIRED,
            summary_builder=lambda a: f"Delete {a.get('target')}",
        )
    )

    # 1. READ -> ok (with redacted secret)
    await reg.dispatch("read_secret_test", {"api_key": "leak-me-not"})
    # 2. SAFE_MUTATE -> ok
    await reg.dispatch("safe_mutate_test", {"val": "dark"})
    # 3. CONFIRM_REQUIRED staged -> confirmed
    staged_ok = await reg.dispatch(
        "dangerous_delete_test", {"target": "a.txt", "password": "pw1"}
    )
    await reg.dispatch("confirm_pending_action", {"token": staged_ok["token"]})
    # 4. CONFIRM_REQUIRED staged -> cancelled
    staged_cancel = await reg.dispatch(
        "dangerous_delete_test", {"target": "b.txt", "password": "pw2"}
    )
    await reg.dispatch("cancel_pending_action", {"token": staged_cancel["token"]})

    all_entries = audit.query(limit=50)
    assert len(all_entries) == 6
    outcomes = [e["outcome"] for e in all_entries]
    assert outcomes.count("ok") == 2
    assert outcomes.count("confirmation_required") == 2
    assert outcomes.count("confirmed") == 1
    assert outcomes.count("cancelled") == 1

    # Verify secret redaction in stored DB rows
    for entry in all_entries:
        assert "leak-me-not" not in entry["args_json"]
        assert "pw1" not in entry["args_json"]
        assert "pw2" not in entry["args_json"]

    # Verify filters
    only_read = audit.query(risk_tier="READ")
    assert len(only_read) == 1
    assert only_read[0]["tool_name"] == "read_secret_test"
    assert only_read[0]["args"]["api_key"] == "[REDACTED]"

    only_danger_confirmed = audit.query(
        tool_name="dangerous_delete_test", outcome="confirmed"
    )
    assert len(only_danger_confirmed) == 1
    assert only_danger_confirmed[0]["args"]["target"] == "a.txt"
    assert only_danger_confirmed[0]["args"]["password"] == "[REDACTED]"

    # Verify CLI `audit` subcommand
    monkeypatch.setenv("AUDIT_DB_PATH", str(db_path))
    assert cli(["audit", "--tier", "CONFIRM_REQUIRED", "--json"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["count"] == 4


# ---------------------------------------------------------------------------
# 4. Usage Meter (LiveSession usage_metadata, SQLite 0600, today vs 30d, IPC/CLI)
# ---------------------------------------------------------------------------


async def test_usage_tracker_records_live_session_metadata_and_aggregates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    db_path = tmp_path / "usage_dir" / "usage.db"
    tracker = UsageTracker(db_path)

    assert stat.S_IMODE(os.stat(db_path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600

    # Seed an older session from 5 days ago (in 30-day period, NOT today)
    now_ts = time.time()
    five_days_ago = now_ts - (5 * 86400.0)
    tracker.record_session(
        session_id="older-sess-1",
        model="gemini-4-live",
        started_at=five_days_ago,
        ended_at=five_days_ago + 120.0,
        duration_seconds=120.0,
        prompt_tokens=1000,
        cached_tokens=400,
        response_tokens=300,
        thought_tokens=50,
        total_tokens=1350,
    )

    # Fake Live session emitting usage_metadata across two messages
    messages = [
        SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=250,
                cached_content_token_count=100,
                response_token_count=80,
                thoughts_token_count=20,
                total_token_count=350,
            ),
            server_content=SimpleNamespace(
                model_turn=None,
                input_transcription=SimpleNamespace(text="Hello"),
                output_transcription=SimpleNamespace(text="Hi there!"),
                interrupted=False,
                turn_complete=True,
                interaction_status=None,
            ),
            tool_call=None,
            tool_call_cancellation=None,
            session_resumption_update=None,
            go_away=None,
        ),
        SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=300,
                cached_content_token_count=200,
                response_token_count=70,
                thoughts_token_count=30,
                total_token_count=400,
            ),
            server_content=SimpleNamespace(
                model_turn=None,
                input_transcription=SimpleNamespace(text="Thanks, goodbye"),
                output_transcription=SimpleNamespace(text="Bye!"),
                interrupted=False,
                turn_complete=True,
                interaction_status=None,
            ),
            tool_call=None,
            tool_call_cancellation=None,
            session_resumption_update=None,
            go_away=None,
        ),
    ]

    class FakeLiveWS:
        def __init__(self, msgs: list[Any]) -> None:
            self._msgs = list(msgs)

        async def send_realtime_input(self, **kwargs: Any) -> None:
            pass

        async def receive(self):
            while self._msgs:
                msg = self._msgs.pop(0)
                await asyncio.sleep(0.01)
                yield msg
            await asyncio.sleep(0.2)

    class FakeClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

        @asynccontextmanager
        async def _connect(self, *, model: str, config: Any):
            yield FakeLiveWS(messages)

    fake_clock_val = [1000.0]

    def fake_clock() -> float:
        fake_clock_val[0] += 5.0
        return fake_clock_val[0]

    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        INACTIVITY_TIMEOUT_SECONDS=60.0,
        USAGE_DB_PATH=db_path,
    )
    live = GeminiLiveSession(
        settings,
        ToolRegistry(),
        client_factory=lambda _k: FakeClient(),
        clock=fake_clock,
        usage_tracker=tracker,
    )
    await asyncio.wait_for(live.run(play_chimes=False), timeout=3.0)

    summary = tracker.get_summary(days=30)
    assert summary["days"] == 30
    today = summary["today"]
    period = summary["period"]

    assert today["sessions"] == 1
    assert today["prompt_tokens"] == 550
    assert today["cached_tokens"] == 300
    assert today["response_tokens"] == 150
    assert today["thought_tokens"] == 50
    assert today["total_tokens"] == 750
    assert today["duration_seconds"] > 0.0

    assert period["sessions"] == 2
    assert period["prompt_tokens"] == 1550
    assert period["cached_tokens"] == 700
    assert period["response_tokens"] == 450
    assert period["thought_tokens"] == 100
    assert period["total_tokens"] == 2100

    assert "Usage today:" in format_usage_today_label(today)
    assert "750 tok" in format_usage_today_label(today)

    # Verify IPC `status` includes `usage_today` without breaking StatusEvent fields
    sock_path = tmp_path / "status.sock"
    daemon = VoiceAgentDaemon(
        Settings(
            _env_file=None,
            GEMINI_API_KEY="test-key",
            MEMORY_DB_PATH=tmp_path / "mem.db",
            HISTORY_DB_PATH=tmp_path / "hist.db",
            AUDIT_DB_PATH=tmp_path / "audit.db",
            USAGE_DB_PATH=db_path,
            PREFERENCES_PATH=tmp_path / "prefs.toml",
            IPC_SOCKET_PATH=sock_path,
            CHROME_BRIDGE_SOCKET_PATH=tmp_path / "chrome.sock",
            ENABLE_UI=False,
        )
    )
    ipc_usage = await daemon._handle_ipc_command("get_usage", {"days": 30})
    assert ipc_usage["ok"] is True
    assert ipc_usage["today"]["total_tokens"] == 750

    await daemon._ipc.start()
    try:
        status_resp = await asyncio.to_thread(send_ipc_command, sock_path, "status")
        assert status_resp["ok"] is True
        assert status_resp["state"] == "Idle"
        assert "detail" in status_resp
        assert status_resp["usage_today"]["total_tokens"] == 750
    finally:
        await daemon._ipc.stop()

    # Verify CLI `usage --days 30 --json`
    monkeypatch.setenv("USAGE_DB_PATH", str(db_path))
    assert cli(["usage", "--days", "30", "--json"]) == 0
    cli_usage = json.loads(capsys.readouterr().out)
    assert cli_usage["today"]["total_tokens"] == 750
    assert cli_usage["period"]["total_tokens"] == 2100
