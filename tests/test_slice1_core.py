"""Automated unit tests for Slice 1: config, safety gate, registry, audio, wake word, Live session, IPC."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from google.genai import types
import pytest

from ubuntu_gemini_app.audio.chime import ChimeKind, synthesize_chime
from ubuntu_gemini_app.audio.io_stream import configure_pipewire_aec, frame_rms
from ubuntu_gemini_app.audio.wake_word import WakeWordDetector
from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.live.session import GeminiLiveSession, _append_transcript
from ubuntu_gemini_app.safety.gate import RiskTier, SafetyGate
from ubuntu_gemini_app.state import AgentState, StatusEvent
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolRegistry
from ubuntu_gemini_app.ui.indicator import IPCServer, send_ipc_command


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


def test_settings_ensure_api_key_rejects_missing_or_placeholder() -> None:
    s1 = Settings(_env_file=None, GEMINI_API_KEY="")
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        s1.ensure_api_key()

    s2 = Settings(_env_file=None, GEMINI_API_KEY="your_gemini_api_key_here")
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        s2.ensure_api_key()

    s3 = Settings(_env_file=None, GEMINI_API_KEY="test-key-123")
    assert s3.ensure_api_key() == "test-key-123"


def test_settings_allowed_dirs_and_frame_sizing() -> None:
    s = Settings(_env_file=None, ALLOWED_DIRS="/tmp/a:/tmp/b")
    assert s.allowed_dir_paths == [Path("/tmp/a").resolve(), Path("/tmp/b").resolve()]
    assert s.frame_samples == 1280  # 16000 Hz * 80 ms
    assert s.frame_bytes == 2560


# ---------------------------------------------------------------------------
# SafetyGate & ToolRegistry tests
# ---------------------------------------------------------------------------


async def test_safety_gate_stages_confirms_and_prevents_replay() -> None:
    now = [100.0]
    gate = SafetyGate(ttl_seconds=60.0, clock=lambda: now[0])
    executed: list[str] = []

    def dangerous(target: str) -> dict[str, Any]:
        executed.append(target)
        return {"deleted": target}

    pending = gate.stage(
        tool_name="delete_file",
        args={"target": "report.pdf"},
        summary="Delete report.pdf",
        execute_fn=dangerous,
    )
    assert executed == []
    assert len(gate.list_pending()) == 1

    res = await gate.confirm(pending.token)
    assert res["status"] == "executed"
    assert res["result"] == {"deleted": "report.pdf"}
    assert executed == ["report.pdf"]

    # Second confirmation with same token must fail
    replay = await gate.confirm(pending.token)
    assert replay["status"] == "error"
    assert executed == ["report.pdf"]


async def test_safety_gate_expires_after_ttl() -> None:
    now = [10.0]
    gate = SafetyGate(ttl_seconds=30.0, clock=lambda: now[0])
    executed = []

    pending = gate.stage(
        tool_name="gmail_send",
        args={"to": "alex@example.com"},
        summary="Send email to alex@example.com",
        execute_fn=lambda to: executed.append(to),
    )

    now[0] = 41.0  # Past 30s TTL
    res = await gate.confirm(pending.token)
    assert res["status"] == "error"
    assert "expired" in res["error"].lower()
    assert executed == []


async def test_tool_registry_generates_valid_genai_declarations_and_gates_confirm() -> None:
    reg = ToolRegistry()
    called = []

    reg.register(
        ToolDefinition(
            name="read_status",
            description="Read status.",
            parameters={"type": "object", "properties": {}},
            handler=lambda: {"ok": True},
            risk_tier=RiskTier.READ,
        )
    )
    reg.register(
        ToolDefinition(
            name="send_email",
            description="Send an email.",
            parameters={
                "type": "object",
                "properties": {"to": {"type": "string"}},
                "required": ["to"],
            },
            handler=lambda to: (called.append(to) or {"sent_to": to}),
            risk_tier=RiskTier.CONFIRM_REQUIRED,
            summary_builder=lambda a: f"Send email to {a['to']}",
        )
    )

    genai_tools = reg.to_genai_tools()
    assert len(genai_tools) == 1
    decls = genai_tools[0].function_declarations
    assert decls is not None
    names = {d.name for d in decls}
    assert {"confirm_pending_action", "cancel_pending_action", "read_status", "send_email"} <= names
    for decl in decls:
        assert decl.behavior == types.Behavior.NON_BLOCKING

    # READ executes immediately
    read_res = await reg.dispatch("read_status", {})
    assert read_res == {"ok": True}

    # CONFIRM_REQUIRED blocks and stages
    staged = await reg.dispatch("send_email", {"to": "alex@example.com"})
    assert staged["status"] == "confirmation_required"
    assert called == []

    # Cancel prevents execution
    cancelled = await reg.dispatch("cancel_pending_action", {"token": staged["token"]})
    assert cancelled["status"] == "cancelled"
    assert called == []

    # Stage again and explicitly confirm
    staged2 = await reg.dispatch("send_email", {"to": "alex@example.com"})
    confirmed = await reg.dispatch("confirm_pending_action", {"token": staged2["token"]})
    assert confirmed["status"] == "executed"
    assert called == ["alex@example.com"]


# ---------------------------------------------------------------------------
# Audio Chimes, AEC config, and Wake Word tests
# ---------------------------------------------------------------------------


def test_synthesize_chime_all_kinds() -> None:
    for kind in ChimeKind:
        pcm = synthesize_chime(kind, sample_rate=24000)
        assert isinstance(pcm, bytes)
        assert len(pcm) > 1000
        assert len(pcm) % 2 == 0  # 16-bit PCM


def test_configure_pipewire_aec_writes_config(tmp_path: Path) -> None:
    target = tmp_path / "99-test-aec.conf"
    out = configure_pipewire_aec(target)
    assert out == target
    text = target.read_text(encoding="utf-8")
    assert "libpipewire-module-echo-cancel" in text


def test_wake_word_detector_threshold_and_cooldown() -> None:
    class FakeOWW:
        def __init__(self, seq: list[float]) -> None:
            self.seq = list(seq)
            self.reset_count = 0

        def predict(self, audio) -> dict[str, float]:
            val = self.seq.pop(0) if self.seq else 0.0
            return {"hey_jarvis": val}

        def reset(self) -> None:
            self.reset_count += 1

    now = [10.0]
    fake = FakeOWW([0.1, 0.72, 0.85, 0.91])
    detector = WakeWordDetector(
        "hey_jarvis",
        threshold=0.5,
        cooldown_seconds=2.0,
        clock=lambda: now[0],
        _model_override=fake,
    )
    frame = b"\x00\x00" * 1280

    assert detector.process_frame(frame) is None  # 0.1 < 0.5
    det1 = detector.process_frame(frame)  # 0.72 >= 0.5 -> triggers
    assert det1 is not None
    assert det1.model_name == "hey_jarvis"
    assert det1.score == pytest.approx(0.72)
    assert fake.reset_count == 1

    now[0] = 10.5  # Within 2.0s cooldown -> suppressed
    assert detector.process_frame(frame) is None

    now[0] = 12.5  # Past cooldown -> triggers again
    det2 = detector.process_frame(frame)
    assert det2 is not None
    assert fake.reset_count == 2


# ---------------------------------------------------------------------------
# GeminiLiveSession tests (mocked SDK WebSocket)
# ---------------------------------------------------------------------------


class FakeAudioStream:
    def __init__(self) -> None:
        self.muted = False
        self.written: list[bytes] = []
        self.flushed_count = 0

    async def read_frames(self):
        for _ in range(3):
            yield b"\x01\x00" * 1280
            await asyncio.sleep(0.01)
        await asyncio.sleep(10)

    async def write_audio(self, pcm_24khz: bytes) -> None:
        self.written.append(pcm_24khz)

    async def flush_playback(self) -> None:
        self.flushed_count += 1


class FakeLiveWebSocket:
    def __init__(self, messages: list[Any]) -> None:
        self._messages = list(messages)
        self.realtime_inputs: list[dict[str, Any]] = []
        self.tool_responses: list[Any] = []

    async def send_realtime_input(self, **kwargs: Any) -> None:
        self.realtime_inputs.append(kwargs)

    async def send_tool_response(self, *, function_responses: list[Any]) -> None:
        self.tool_responses.extend(function_responses)

    async def receive(self):
        while self._messages:
            msg = self._messages.pop(0)
            await asyncio.sleep(0.01)
            yield msg
        await asyncio.sleep(0.2)


def test_live_config_matches_gemini_4_live_sdk_requirements() -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="key",
        GEMINI_LIVE_MODEL="gemini-4-live",
        GEMINI_LIVE_VOICE="Kore",
        GEMINI_THINKING_LEVEL="minimal",
    )
    reg = ToolRegistry()
    live = GeminiLiveSession(settings, reg)
    cfg = live.build_live_config()

    assert cfg.response_modalities == [types.Modality.AUDIO]
    assert cfg.input_audio_transcription is not None
    assert cfg.output_audio_transcription is not None
    assert cfg.session_resumption is not None
    assert cfg.context_window_compression is not None
    assert cfg.enable_affective_dialog is None
    assert cfg.thinking_config is None  # minimal omits thinking_config for fast default mode
    assert cfg.tools is not None and len(cfg.tools) == 2
    assert any(t.function_declarations for t in cfg.tools)
    assert any(t.google_search is not None for t in cfg.tools)


async def test_live_session_audio_barge_in_and_tool_calling() -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        INACTIVITY_TIMEOUT_SECONDS=5.0,
    )
    reg = ToolRegistry()
    reg.register(
        ToolDefinition(
            name="get_time_test",
            description="Return test time",
            parameters={"type": "object", "properties": {}},
            handler=lambda: {"time": "14:00"},
            risk_tier=RiskTier.READ,
        )
    )
    audio = FakeAudioStream()
    statuses: list[AgentState] = []

    fake_ws = FakeLiveWebSocket(
        [
            # Model outputs audio chunk (multi-part)
            SimpleNamespace(
                server_content=SimpleNamespace(
                    model_turn=SimpleNamespace(
                        parts=[
                            SimpleNamespace(inline_data=SimpleNamespace(data=b"AUDIO1")),
                            SimpleNamespace(inline_data=SimpleNamespace(data=b"AUDIO2")),
                        ]
                    ),
                    output_transcription=SimpleNamespace(text="Checking now"),
                    input_transcription=None,
                    interrupted=False,
                    turn_complete=False,
                    interaction_status=None,
                ),
                tool_call=None,
                tool_call_cancellation=None,
                session_resumption_update=SimpleNamespace(
                    resumable=True, new_handle="handle-xyz"
                ),
                go_away=None,
            ),
            # User interrupts mid-sentence -> must flush playback immediately
            SimpleNamespace(
                server_content=SimpleNamespace(
                    model_turn=None,
                    output_transcription=None,
                    input_transcription=SimpleNamespace(text="Wait, what time is it?"),
                    interrupted=True,
                    turn_complete=False,
                    interaction_status=None,
                ),
                tool_call=None,
                tool_call_cancellation=None,
                session_resumption_update=None,
                go_away=None,
            ),
            # Server invokes tool
            SimpleNamespace(
                server_content=None,
                tool_call=SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(id="call-1", name="get_time_test", args={})
                    ]
                ),
                tool_call_cancellation=None,
                session_resumption_update=None,
                go_away=None,
            ),
            # User says goodbye + turn completes -> session exits cleanly
            SimpleNamespace(
                server_content=SimpleNamespace(
                    model_turn=None,
                    output_transcription=None,
                    input_transcription=SimpleNamespace(text="Thanks, goodbye"),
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
    )

    class FakeClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

        @asynccontextmanager
        async def _connect(self, *, model: str, config: Any):
            assert model == "gemini-4-live"
            yield fake_ws

    session = GeminiLiveSession(
        settings,
        reg,
        audio,
        on_status=lambda ev: statuses.append(ev.state),
        client_factory=lambda _key: FakeClient(),
    )

    await asyncio.wait_for(session.run(play_chimes=False), timeout=3.0)

    assert b"AUDIO1" in audio.written
    assert b"AUDIO2" in audio.written
    assert audio.flushed_count == 1
    assert session._resumption_handle == "handle-xyz"
    assert len(fake_ws.tool_responses) == 1
    assert fake_ws.tool_responses[0].id == "call-1"
    assert fake_ws.tool_responses[0].response == {"time": "14:00"}
    assert any(inp.get("audio_stream_end") is True for inp in fake_ws.realtime_inputs)
    assert statuses[-1] == AgentState.IDLE


def test_append_transcript_handles_chunk_spacing() -> None:
    text = ""
    text = _append_transcript(text, "The exact volume")
    text = _append_transcript(text, "percentage is")
    text = _append_transcript(text, " 58 percent")
    text = _append_transcript(text, ".")
    assert text == "The exact volume percentage is 58 percent."


async def test_echo_protection_suppresses_echo_during_playback_and_allows_loud_barge_in() -> None:
    import numpy as np

    echo_frame = (np.full(1280, 500, dtype="<i2")).tobytes()  # ~500 RMS speaker bleed
    loud_frame = (np.full(1280, 3000, dtype="<i2")).tobytes()  # ~3000 RMS direct speech
    assert frame_rms(echo_frame) == pytest.approx(500.0)
    assert frame_rms(loud_frame) == pytest.approx(3000.0)

    class EchoTestAudio:
        muted = False
        def __init__(self, frames: list[bytes]) -> None:
            self._frames = frames
            self.flushed = 0
        def is_playing_output(self, tail: float = 0.5) -> bool:
            return True
        async def read_frames(self):
            for f in self._frames:
                yield f
        async def write_audio(self, pcm: bytes) -> None:
            pass
        async def flush_playback(self) -> None:
            self.flushed += 1

    # In auto mode: echo frames become silence, 2 consecutive loud frames open barge-in
    # AND immediately flush local speaker playback + forward the buffered 1st loud frame!
    sent_blobs: list[bytes] = []
    class FakeWS:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            if "audio" in kwargs:
                sent_blobs.append(kwargs["audio"].data)

    audio = EchoTestAudio([echo_frame, loud_frame, loud_frame, echo_frame])
    settings = Settings(_env_file=None, GEMINI_API_KEY="k", ECHO_PROTECTION="auto", BARGE_IN_RMS_THRESHOLD=950)
    live = GeminiLiveSession(settings, ToolRegistry(), audio)
    live._active = True
    await live._mic_send_loop(FakeWS())

    assert audio.flushed == 1
    assert len(sent_blobs) == 5  # silence, silence(1st loud), flushed 1st loud, 2nd loud, trailing frame
    assert sent_blobs[0] == b"\x00" * len(echo_frame)  # echo gated
    assert sent_blobs[1] == b"\x00" * len(loud_frame)  # 1st loud frame buffered
    assert sent_blobs[2] == loud_frame  # buffered 1st loud frame sent on trigger
    assert sent_blobs[3] == loud_frame  # 2nd loud frame opens barge-in
    assert sent_blobs[4] == echo_frame  # open while user speaks

    # In half_duplex mode: ALL frames during playback are silenced
    sent_hd: list[bytes] = []
    class FakeWSHD:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            if "audio" in kwargs:
                sent_hd.append(kwargs["audio"].data)

    settings_hd = Settings(_env_file=None, GEMINI_API_KEY="k", ECHO_PROTECTION="half_duplex")
    live_hd = GeminiLiveSession(settings_hd, ToolRegistry(), EchoTestAudio([loud_frame, loud_frame]))
    live_hd._active = True
    await live_hd._mic_send_loop(FakeWSHD())
    assert all(b == b"\x00" * len(loud_frame) for b in sent_hd)


# ---------------------------------------------------------------------------
# IPC Server tests
# ---------------------------------------------------------------------------


async def test_ipc_server_commands_and_status_broadcast(tmp_path: Path) -> None:
    sock_path = tmp_path / "agent.sock"
    received: list[str] = []

    async def handle(cmd: str, payload: dict[str, Any]) -> dict[str, Any]:
        received.append(cmd)
        return {"ok": True, "echo": cmd}

    server = IPCServer(sock_path, handle)
    await server.start()
    try:
        # Test synchronous trigger command (in thread so event loop stays free)
        resp = await asyncio.to_thread(send_ipc_command, sock_path, "trigger")
        assert resp == {"ok": True, "echo": "trigger"}
        assert received == ["trigger"]

        # Test subscribe stream receives published status events
        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        writer.write(b'{"cmd": "subscribe"}\n')
        await writer.drain()

        initial = json.loads((await asyncio.wait_for(reader.readline(), timeout=2.0)).decode())
        assert initial["state"] == "Idle"

        server.publish_status(StatusEvent(state=AgentState.LISTENING, detail="Wake heard"))
        updated = json.loads((await asyncio.wait_for(reader.readline(), timeout=2.0)).decode())
        assert updated["state"] == "Listening"
        assert updated["detail"] == "Wake heard"

        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()
