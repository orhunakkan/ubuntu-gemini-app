"""Offline unit tests for Transcript History, Continue Last Chat, Visual SafetyGate IPC, and Voice Dictation."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from typing import Any

from google.genai import types
import pytest

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.history import HistoryPlugin, TranscriptStore, extract_copyables
from ubuntu_gemini_app.live.dictation import DictationSession, deliver_dictated_text
from ubuntu_gemini_app.live.session import GeminiLiveSession
from ubuntu_gemini_app.main import VoiceAgentDaemon, build_default_registry, cli
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.state import AgentState, StatusEvent
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolRegistry
from ubuntu_gemini_app.tools.system import CommandResult


# ---------------------------------------------------------------------------
# 1. TranscriptStore & HistoryPlugin tests
# ---------------------------------------------------------------------------


def test_transcript_store_lifecycle_permissions_pruning_and_truncation(tmp_path: Path) -> None:
    db_path = tmp_path / "private_history" / "history.db"
    store = TranscriptStore(db_path, max_sessions=3)

    # Check strict 0700 parent dir and 0600 file permissions
    assert stat.S_IMODE(os.stat(db_path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600

    # Session 1: verify turn ordering and auto-summary generation
    s1 = store.start_session()
    store.append_turn(s1, "user", "How do I check disk usage on Ubuntu?")
    store.append_turn(s1, "tool", "df -h: ok", tool_name="run_shell_command", tool_summary="df -h")
    store.append_turn(s1, "model", "You have 42 GB free on your root partition.")
    store.end_session(s1)

    sessions = store.list_sessions()
    assert len(sessions) == 1
    assert sessions[0]["id"] == s1
    assert sessions[0]["turn_count"] == 3
    assert sessions[0]["ended_at"] is not None
    assert sessions[0]["summary"] == "How do I check disk usage on Ubuntu?"

    turns = store.get_session_turns(s1)
    assert [t["role"] for t in turns] == ["user", "tool", "model"]
    assert turns[1]["tool_name"] == "run_shell_command"
    assert turns[2]["text"].startswith("You have 42 GB")

    # Create 3 more sessions to trigger max_sessions=3 pruning (s1 should be evicted)
    s2 = store.start_session()
    store.append_turn(s2, "user", "Second session")
    store.end_session(s2, summary="Custom summary 2")

    s3 = store.start_session()
    store.append_turn(s3, "user", "Third session")
    store.end_session(s3)

    s4 = store.start_session()
    for i in range(15):
        role = "user" if i % 2 == 0 else "model"
        store.append_turn(s4, role, f"Turn {i}: " + ("x" * 40))
    store.end_session(s4)

    remaining = store.list_sessions(limit=10)
    remaining_ids = [s["id"] for s in remaining]
    assert len(remaining_ids) == 3
    assert s1 not in remaining_ids
    assert set(remaining_ids) == {s2, s3, s4}
    # Cascaded deletion should have removed s1's turns
    assert store.get_session_turns(s1) == []

    # Verify get_latest_session_turns respects max_turns and chronological ordering
    latest_id, latest_turns = store.get_latest_session_turns(max_turns=6, max_chars=4000)
    assert latest_id == s4
    assert len(latest_turns) == 6
    assert latest_turns[0]["text"].startswith("Turn 9:")
    assert latest_turns[-1]["text"].startswith("Turn 14:")

    # Verify max_chars truncation cap
    _sid, capped_turns = store.get_latest_session_turns(max_turns=12, max_chars=120)
    assert len(capped_turns) >= 1
    assert sum(len(t["text"]) for t in capped_turns) <= 120

    # Verify HistoryPlugin READ tool
    reg = ToolRegistry()
    reg.register_plugin(HistoryPlugin(store))
    assert "get_recent_transcript" in reg.list_names()
    assert reg.get("get_recent_transcript").risk_tier == RiskTier.READ  # type: ignore[union-attr]

    # Verify clear()
    removed = store.clear()
    assert removed == 3
    assert store.list_sessions() == []


async def test_history_plugin_dispatch_returns_recent_sessions(tmp_path: Path) -> None:
    store = TranscriptStore(tmp_path / "hist.db")
    sid = store.start_session()
    store.append_turn(sid, "user", "Give me the docs link")
    store.append_turn(sid, "model", "Here it is: https://ai.google.dev/gemini-api/docs")
    store.end_session(sid)

    reg = ToolRegistry()
    reg.register_plugin(HistoryPlugin(store))
    res = await reg.dispatch("get_recent_transcript", {"sessions": 1, "max_turns": 10})
    assert res["status"] == "ok"
    assert res["count"] == 1
    assert res["sessions"][0]["id"] == sid
    assert len(res["sessions"][0]["turns"]) == 2


# ---------------------------------------------------------------------------
# 2. Continue Last Chat (send_client_content) & transcript recording
# ---------------------------------------------------------------------------


class FakeLiveWS:
    """Fake Gemini 4 Live WebSocket recording send_client_content & send_realtime_input."""

    def __init__(self, messages: list[Any] | None = None) -> None:
        self._messages = list(messages or [])
        self.client_contents: list[dict[str, Any]] = []
        self.realtime_inputs: list[dict[str, Any]] = []
        self.tool_responses: list[Any] = []

    async def send_client_content(
        self, *, turns: Any = None, turn_complete: bool = True
    ) -> None:
        self.client_contents.append({"turns": turns, "turn_complete": turn_complete})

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


async def test_continue_last_chat_injects_prior_turns_and_records_new_turns(tmp_path: Path) -> None:
    store = TranscriptStore(tmp_path / "history.db")
    prior_turns = [
        {"role": "user", "text": "Let's plan a trip to Kyoto."},
        {"role": "tool", "text": "ignored tool turn"},
        {"role": "model", "text": "Sure! Spring and autumn are great times to visit Kyoto."},
    ]

    fake_ws = FakeLiveWS(
        messages=[
            SimpleNamespace(
                server_content=SimpleNamespace(
                    model_turn=None,
                    input_transcription=SimpleNamespace(text="What about hotels near Gion?"),
                    output_transcription=None,
                    interrupted=False,
                    turn_complete=False,
                    interaction_status=None,
                ),
                tool_call=None,
                tool_call_cancellation=None,
                session_resumption_update=None,
                go_away=None,
            ),
            SimpleNamespace(
                server_content=SimpleNamespace(
                    model_turn=None,
                    input_transcription=None,
                    output_transcription=SimpleNamespace(text="I recommend staying near Shirakawa."),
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
            yield fake_ws

    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        INACTIVITY_TIMEOUT_SECONDS=5.0,
    )
    reg = ToolRegistry()
    live = GeminiLiveSession(
        settings,
        reg,
        client_factory=lambda _k: FakeClient(),
        transcript_store=store,
        prior_turns=prior_turns,
    )

    async def _stop_soon() -> None:
        await asyncio.sleep(0.08)
        live.request_stop()

    stopper = asyncio.create_task(_stop_soon())
    await live.run(play_chimes=False)
    await stopper

    # Verify prior_turns injected via send_client_content(turns=[...], turn_complete=False)
    assert len(fake_ws.client_contents) == 1
    sent = fake_ws.client_contents[0]
    assert sent["turn_complete"] is False
    turns_arg = sent["turns"]
    assert len(turns_arg) == 2
    assert isinstance(turns_arg[0], types.Content)
    assert turns_arg[0].role == "user"
    assert turns_arg[0].parts[0].text == "Let's plan a trip to Kyoto."
    assert isinstance(turns_arg[1], types.Content)
    assert turns_arg[1].role == "model"
    assert turns_arg[1].parts[0].text == "Sure! Spring and autumn are great times to visit Kyoto."

    # Verify new session turns were persisted to TranscriptStore
    sessions = store.list_sessions()
    assert len(sessions) == 1
    assert sessions[0]["ended_at"] is not None
    assert sessions[0]["summary"] == "What about hotels near Gion?"
    saved_turns = store.get_session_turns(sessions[0]["id"])
    assert [(t["role"], t["text"]) for t in saved_turns] == [
        ("user", "What about hotels near Gion?"),
        ("model", "I recommend staying near Shirakawa."),
    ]


# ---------------------------------------------------------------------------
# 3. Visual SafetyGate IPC round-trip
# ---------------------------------------------------------------------------


async def test_visual_safety_gate_ipc_confirm_and_cancel_notifies_active_session(
    tmp_path: Path,
) -> None:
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

    executed_calls: list[dict[str, Any]] = []

    def dangerous_action(target: str) -> dict[str, Any]:
        executed_calls.append({"target": target})
        return {"deleted": target}

    daemon._registry.register(
        ToolDefinition(
            name="delete_important_thing",
            description="Delete something important",
            parameters={
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
            },
            handler=dangerous_action,
            risk_tier=RiskTier.CONFIRM_REQUIRED,
            summary_builder=lambda a: f"Delete {a['target']}",
        )
    )

    # Attach an active GeminiLiveSession backed by a FakeLiveWS
    fake_ws = FakeLiveWS()
    live = GeminiLiveSession(settings, daemon._registry)
    live._live_session = fake_ws
    daemon._active_session = live

    # 1. Stage and approve via IPC confirm_pending
    staged = await daemon._registry.dispatch("delete_important_thing", {"target": "report.pdf"})
    assert staged["status"] == "confirmation_required"
    token = staged["token"]

    resp_approve = await daemon._handle_ipc_command("confirm_pending", {"token": token})
    assert resp_approve["ok"] is True
    assert resp_approve["status"] == "executed"
    assert executed_calls == [{"target": "report.pdf"}]
    assert daemon._registry.safety_gate.list_pending() == []

    # Active Live session must have received notify_external_confirmation via send_realtime_input(text=...)
    assert len(fake_ws.realtime_inputs) == 1
    assert "APPROVED" in fake_ws.realtime_inputs[0]["text"]
    assert "Delete report.pdf" in fake_ws.realtime_inputs[0]["text"]

    # 2. Stage another action and cancel via IPC cancel_pending
    staged2 = await daemon._registry.dispatch("delete_important_thing", {"target": "notes.txt"})
    token2 = staged2["token"]

    resp_cancel = await daemon._handle_ipc_command("cancel_pending", {"token": token2})
    assert resp_cancel["ok"] is True
    assert resp_cancel["status"] == "cancelled"
    assert len(executed_calls) == 1  # NOT executed!
    assert daemon._registry.safety_gate.list_pending() == []

    assert len(fake_ws.realtime_inputs) == 2
    assert "CANCELLED" in fake_ws.realtime_inputs[1]["text"]
    assert "Delete notes.txt" in fake_ws.realtime_inputs[1]["text"]


async def test_daemon_ipc_history_continue_and_dictation_commands(tmp_path: Path) -> None:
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
    sid = daemon._transcript_store.start_session()
    daemon._transcript_store.append_turn(sid, "user", "Hello history")
    daemon._transcript_store.end_session(sid)

    hist_list = await daemon._handle_ipc_command("get_history", {"limit": 5})
    assert hist_list["ok"] is True
    assert len(hist_list["sessions"]) == 1
    assert hist_list["sessions"][0]["id"] == sid

    hist_turns = await daemon._handle_ipc_command("get_history", {"session_id": sid, "limit": 10})
    assert hist_turns["ok"] is True
    assert len(hist_turns["turns"]) == 1
    assert hist_turns["turns"][0]["text"] == "Hello history"

    cont = await daemon._handle_ipc_command("trigger_continue", {"session_id": sid})
    assert cont["ok"] is True
    assert cont["action"] == "continuing"
    assert daemon._pending_continue_mode is True
    assert daemon._pending_continue_session_id == sid
    assert daemon._wake_event.is_set()

    daemon._wake_event.clear()
    d_start = await daemon._handle_ipc_command("toggle_dictation", {})
    assert d_start["ok"] is True
    assert d_start["dictating"] is True
    assert daemon._pending_dictation is True
    assert daemon._wake_event.is_set()

    d_stop = await daemon._handle_ipc_command("stop_dictation", {})
    assert d_stop["ok"] is True
    assert d_stop["dictating"] is False
    assert daemon._pending_dictation is False


def test_history_cli_subcommand(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    hist_db = tmp_path / "cli_hist.db"
    monkeypatch.setenv("HISTORY_DB_PATH", str(hist_db))
    store = TranscriptStore(hist_db)
    sid = store.start_session()
    store.append_turn(sid, "user", "Summarize README")
    store.append_turn(sid, "model", "It describes the Ubuntu voice agent.")
    store.end_session(sid)

    assert cli(["history", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert sid in out
    assert "Summarize README" in out

    assert cli(["history", "--session", sid]) == 0
    out_turns = capsys.readouterr().out
    assert "USER: Summarize README" in out_turns
    assert "MODEL: It describes the Ubuntu voice agent." in out_turns

    assert cli(["history", "--clear"]) == 0
    assert "Cleared 1 transcript session(s)." in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 4. Copyable extraction tests
# ---------------------------------------------------------------------------


def test_extract_copyables_urls_code_and_paths_without_false_positives() -> None:
    sample = (
        "Check https://ai.google.dev/gemini-api/docs, and also see "
        "(https://github.com/orhunakkan/ubuntu-gemini-app).\n"
        "Run `uv run pytest -v` or:\n"
        "```bash\nsystemctl --user restart pipewire\n```\n"
        "Your config is at ~/.config/ubuntu-gemini-app/config.toml and logs in "
        "/home/orhunakkan/Documents/notes.md.\n"
        "Ignore URL path segments like https://example.com/home/fakeuser/page."
    )
    res = extract_copyables(sample)
    assert res["urls"] == [
        "https://ai.google.dev/gemini-api/docs",
        "https://github.com/orhunakkan/ubuntu-gemini-app",
        "https://example.com/home/fakeuser/page",
    ]
    assert res["code"] == [
        "systemctl --user restart pipewire",
        "uv run pytest -v",
    ]
    assert res["paths"] == [
        "~/.config/ubuntu-gemini-app/config.toml",
        "/home/orhunakkan/Documents/notes.md",
    ]

    # Plain prose with no links, code, or paths -> empty lists
    plain = extract_copyables("Today is sunny and 72 degrees in Austin. No links or commands here.")
    assert plain == {"urls": [], "code": [], "paths": []}


# ---------------------------------------------------------------------------
# 5. Voice Dictation (DictationSession & deliver_dictated_text) tests
# ---------------------------------------------------------------------------


class FakeDictationAudio:
    def __init__(self) -> None:
        self.muted = False
        self.written: list[bytes] = []

    async def read_frames(self):
        # 2 short 16kHz PCM frames
        yield b"\x10\x05" * 1280
        await asyncio.sleep(0.01)
        yield b"\x10\x05" * 1280
        await asyncio.sleep(0.01)

    async def write_audio(self, pcm_24khz: bytes) -> None:
        self.written.append(pcm_24khz)

    async def flush_playback(self) -> None:
        pass


class FakeTranscribeWS:
    """Simulates gemini-transcribe-live-1 cumulative input_transcription + interim updates."""

    def __init__(self, messages: list[Any]) -> None:
        self._messages = list(messages)
        self.realtime_inputs: list[dict[str, Any]] = []

    async def send_realtime_input(self, **kwargs: Any) -> None:
        self.realtime_inputs.append(kwargs)

    async def receive(self):
        while self._messages:
            msg = self._messages.pop(0)
            await asyncio.sleep(0.01)
            yield msg


async def test_dictation_session_replaces_cumulative_buffer_handles_none_and_delivers() -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        DICTATION_MODEL="gemini-transcribe-live-1",
        DICTATION_MODE="SMART",
        DICTATION_DELIVERY="clipboard",
        DICTATION_CUSTOM_VOCABULARY="PipeWire, Libadwaita, Wayland",
    )

    fake_ws = FakeTranscribeWS(
        messages=[
            # Interim hypothesis with filler
            SimpleNamespace(
                server_content=SimpleNamespace(
                    interim_input_transcription=SimpleNamespace(text="um send the report"),
                    input_transcription=None,
                    generation_complete=False,
                    turn_complete=False,
                )
            ),
            # None text update must be handled safely without crashing
            SimpleNamespace(
                server_content=SimpleNamespace(
                    interim_input_transcription=SimpleNamespace(text=None),
                    input_transcription=SimpleNamespace(text=None),
                    generation_complete=False,
                    turn_complete=False,
                )
            ),
            # Cumulative finalized update #1
            SimpleNamespace(
                server_content=SimpleNamespace(
                    interim_input_transcription=None,
                    input_transcription=SimpleNamespace(text="Send the report."),
                    generation_complete=False,
                    turn_complete=False,
                )
            ),
            # Cumulative finalized update #2 (MUST REPLACE, NOT APPEND!)
            SimpleNamespace(
                server_content=SimpleNamespace(
                    interim_input_transcription=None,
                    input_transcription=SimpleNamespace(
                        text="Send the report to Alex on Wayland."
                    ),
                    generation_complete=True,
                    turn_complete=True,
                )
            ),
        ]
    )

    captured_connect: dict[str, Any] = {}

    class FakeClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

        @asynccontextmanager
        async def _connect(self, *, model: str, config: Any):
            captured_connect["model"] = model
            captured_connect["config"] = config
            yield fake_ws

    runner_calls: list[tuple[list[str], str | None]] = []

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        runner_calls.append((argv, stdin_text))
        return CommandResult(0, "", "")

    statuses: list[StatusEvent] = []
    audio = FakeDictationAudio()
    session = DictationSession(
        settings,
        audio,
        on_status=statuses.append,
        client_factory=lambda _k: FakeClient(),
        runner=fake_runner,
    )

    result = await session.run(play_chimes=True, deliver=True)

    # Verify LiveConnectConfig matches gemini-transcribe-live-1 SMART spec
    assert captured_connect["model"] == "gemini-transcribe-live-1"
    cfg: types.LiveConnectConfig = captured_connect["config"]
    assert cfg.response_modalities == ["TEXT"] or cfg.response_modalities == [types.Modality.TEXT]
    assert cfg.input_audio_transcription is not None
    assert str(cfg.input_audio_transcription.mode).endswith("SMART")
    assert cfg.input_audio_transcription.custom_vocabulary == [
        "PipeWire",
        "Libadwaita",
        "Wayland",
    ]

    # Verify cumulative replacement (no duplicated "Send the report. Send the report...")
    assert session.final_buffer == "Send the report to Alex on Wayland."
    assert result["status"] == "ok"
    assert result["text"] == "Send the report to Alex on Wayland."
    assert result["copied"] is True
    assert result["delivery"] == "clipboard"

    # Verify audio_stream_end=True was sent
    assert any(call.get("audio_stream_end") is True for call in fake_ws.realtime_inputs)

    # Verify wl-copy and notify-send were invoked
    assert runner_calls[0] == (["wl-copy"], "Send the report to Alex on Wayland.")
    assert runner_calls[1][0][0] == "notify-send"
    assert any("Dictating:" in ev.detail for ev in statuses)
    assert statuses[-1].state == AgentState.IDLE


def test_deliver_dictated_text_type_mode_fallback_to_clipboard() -> None:
    calls: list[tuple[list[str], str | None]] = []

    def failing_typers_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        calls.append((argv, stdin_text))
        if argv[0] in ("ydotool", "wtype"):
            return CommandResult(127, "", f"{argv[0]} unavailable")
        return CommandResult(0, "", "")

    res = deliver_dictated_text("Hello Ubuntu!", delivery_mode="type", runner=failing_typers_runner)
    assert res["status"] == "ok"
    assert res["copied"] is True
    assert res["typed"] is False
    assert res["delivery"] == "clipboard"
    assert [c[0][0] for c in calls] == ["wl-copy", "ydotool", "wtype", "notify-send"]
    assert "Ctrl+V" in calls[3][0][2]

    # When ydotool succeeds, wtype is not needed
    calls.clear()

    def ydotool_ok_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        calls.append((argv, stdin_text))
        return CommandResult(0, "", "")

    res2 = deliver_dictated_text("Typed directly.", delivery_mode="type", runner=ydotool_ok_runner)
    assert res2["typed"] is True
    assert res2["typed_backend"] == "ydotool"
    assert res2["copied"] is True
    assert [c[0][0] for c in calls] == ["wl-copy", "ydotool", "notify-send"]


def test_build_default_registry_includes_history_tool(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        MEMORY_DB_PATH=tmp_path / "mem.db",
        HISTORY_DB_PATH=tmp_path / "hist.db",
    )
    reg = build_default_registry(settings)
    assert "get_recent_transcript" in reg.list_names()
