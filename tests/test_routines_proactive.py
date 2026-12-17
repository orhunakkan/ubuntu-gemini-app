"""Offline unit tests for Issue #4: Voice Routines, Persistent Reminders, and Proactive Alerts."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from typing import Any

from google.genai import types
import pytest

from ubuntu_gemini_app.audio.chime import ChimeKind, synthesize_chime
from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.live.session import GeminiLiveSession
from ubuntu_gemini_app.main import build_default_registry, cli
from ubuntu_gemini_app.proactive import (
    ProactiveAnnouncementManager,
    RemindersPlugin,
    ReminderStore,
)
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.native.mcp_bridge import load_mcp_server_configs
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolRegistry
from ubuntu_gemini_app.tools.routines import RoutineManager, RoutinesPlugin
from ubuntu_gemini_app.tools.system import CommandResult, UbuntuSystemController
from ubuntu_gemini_app.tools.workspace.auth import WorkspaceAuthError


# ---------------------------------------------------------------------------
# Helpers / Fakes
# ---------------------------------------------------------------------------


class FakeAudioStream:
    """Minimal AudioStreamLike fake recording written PCM buffers."""

    def __init__(self, *, muted: bool = False) -> None:
        self._muted = muted
        self.written: list[bytes] = []

    @property
    def muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    async def read_frames(self):
        if False:
            yield b""

    async def write_audio(self, pcm_24khz: bytes) -> None:
        self.written.append(pcm_24khz)

    async def flush_playback(self) -> None:
        pass


class FakeLiveConnection:
    """Minimal fake gemini-4-live WebSocket connection for offline tests."""

    def __init__(self, messages: list[Any], *, fail_on_connect: Exception | None = None) -> None:
        self._messages = list(messages)
        self._fail_on_connect = fail_on_connect
        self.sent_texts: list[str] = []
        self.closed = False

    async def send_realtime_input(self, **kwargs: Any) -> None:
        if "text" in kwargs and kwargs["text"] is not None:
            self.sent_texts.append(str(kwargs["text"]))

    async def receive(self):
        for msg in self._messages:
            yield msg


def _make_fake_client_factory(
    messages: list[Any],
    *,
    fail_on_connect: Exception | None = None,
    recorded: list[dict[str, Any]] | None = None,
):
    def _factory(api_key: str) -> Any:
        @asynccontextmanager
        async def _connect(*, model: str, config: Any):
            if fail_on_connect is not None:
                raise fail_on_connect
            conn = FakeLiveConnection(messages)
            entry = {"api_key": api_key, "model": model, "config": config, "conn": conn}
            if recorded is not None:
                recorded.append(entry)
            try:
                yield conn
            finally:
                conn.closed = True

        return SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)))

    return _factory


# ---------------------------------------------------------------------------
# 1. Routines Loading, Matching & TOML Persistence
# ---------------------------------------------------------------------------


def test_routines_builtins_override_and_toml_preserves_mcp_servers(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    reg = ToolRegistry()
    mgr = RoutineManager(cfg, reg)

    # Built-in defaults load cleanly even without config.toml
    defaults = mgr.load_routines()
    assert {"focus_mode", "morning_briefing", "end_of_day"} <= set(defaults.keys())
    assert defaults["focus_mode"].builtin is True

    # Matching works for exact slug, trigger substring, and fuzzy phrase
    assert mgr.find_routine("focus_mode").slug == "focus_mode"  # type: ignore[union-attr]
    assert mgr.find_routine("time for deep work now").slug == "focus_mode"  # type: ignore[union-attr]
    assert mgr.find_routine("mornin breifing").slug == "morning_briefing"  # type: ignore[union-attr]
    assert mgr.find_routine("zzzzz unrelated") is None

    # Pre-populate config.toml with [mcp_servers.notes] and a user override of focus_mode
    cfg.write_text(
        """
[mcp_servers.notes]
command = "npx"
args = ["-y", "@example/notes-mcp"]
risk_tier = "SAFE_MUTATE"

[mcp_servers.notes.env]
NOTES_DIR = "/home/user/notes"

[routines.focus_mode]
name = "Custom Focus"
description = "User override of focus_mode"
triggers = ["laser focus"]
speak_summary = "Custom focus active."

[[routines.focus_mode.steps]]
tool = "set_volume"
args = { percent = 15 }
""".strip()
        + "\n",
        encoding="utf-8",
    )

    loaded = mgr.load_routines()
    assert loaded["focus_mode"].name == "Custom Focus"
    assert loaded["focus_mode"].builtin is False
    assert loaded["focus_mode"].steps[0].tool == "set_volume"
    assert loaded["focus_mode"].steps[0].args == {"percent": 15}
    # Other built-ins remain intact
    assert loaded["morning_briefing"].builtin is True

    # create_routine persists new routine while preserving [mcp_servers.notes]
    created = mgr.create_routine(
        slug="coding_setup",
        name="Coding Setup",
        description="Dark mode and open VS Code",
        steps=[
            {"tool": "set_dark_mode", "args": {"enabled": True}},
            {"tool": "open_app", "args": {"name": "Visual Studio Code"}},
        ],
        triggers=["coding setup", "time to code"],
        speak_summary="Coding setup ready.",
    )
    assert created["status"] == "ok"
    assert created["slug"] == "coding_setup"

    # Verify MCP server config was NOT clobbered
    mcp_cfgs = load_mcp_server_configs(cfg)
    assert len(mcp_cfgs) == 1
    assert mcp_cfgs[0].name == "notes"
    assert mcp_cfgs[0].command == "npx"
    assert mcp_cfgs[0].args == ["-y", "@example/notes-mcp"]
    assert mcp_cfgs[0].env == {"NOTES_DIR": "/home/user/notes"}
    assert mcp_cfgs[0].default_risk_tier == RiskTier.SAFE_MUTATE

    # New routine reloads cleanly
    reloaded = mgr.load_routines()
    assert "coding_setup" in reloaded
    assert len(reloaded["coding_setup"].steps) == 2

    # delete_routine removes user routine without touching MCP servers or built-ins
    deleted = mgr.delete_routine("coding_setup")
    assert deleted["status"] == "deleted"
    assert deleted["restored_builtin"] is False
    assert "coding_setup" not in mgr.load_routines()
    assert len(load_mcp_server_configs(cfg)) == 1

    # Deleting an un-overridden built-in reports cleanly
    err_builtin = mgr.delete_routine("end_of_day")
    assert err_builtin["status"] == "error"
    assert "built-in" in err_builtin["error"].lower()

    # Deleting a user override restores the built-in default
    del_override = mgr.delete_routine("focus_mode")
    assert del_override["status"] == "deleted"
    assert del_override["restored_builtin"] is True
    assert mgr.load_routines()["focus_mode"].builtin is True


# ---------------------------------------------------------------------------
# 2. Routines Execution & SafetyGate Aggregation
# ---------------------------------------------------------------------------


async def test_routine_safe_execution_and_graceful_skip_unregistered_and_unauth(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "config.toml"
    reg = ToolRegistry()
    executed: list[tuple[str, dict[str, Any]]] = []

    reg.register(
        ToolDefinition(
            name="media_control",
            description="Control media",
            parameters={"type": "object", "properties": {"action": {"type": "string"}}},
            handler=lambda action: (executed.append(("media_control", {"action": action})) or {"status": "ok"}),
            risk_tier=RiskTier.SAFE_MUTATE,
        )
    )
    reg.register(
        ToolDefinition(
            name="calendar_list_events",
            description="List calendar events",
            parameters={"type": "object", "properties": {}},
            handler=lambda **kwargs: (_ for _ in ()).throw(
                WorkspaceAuthError("Google Workspace is not signed in yet.")
            ),
            risk_tier=RiskTier.READ,
        )
    )

    mgr = RoutineManager(cfg, reg)
    reg.register_plugin(RoutinesPlugin(mgr))

    # Create a mixed safe routine referencing an unregistered tool and unauthenticated Workspace tool
    mgr.create_routine(
        slug="safe_mix",
        name="Safe Mix",
        description="Test safe steps and skips",
        steps=[
            {"tool": "media_control", "args": {"action": "pause"}},
            {"tool": "nonexistent_tool", "args": {"x": 1}},
            {"tool": "calendar_list_events", "args": {}},
        ],
        speak_summary="Safe mix done.",
    )

    # Risk resolves to SAFE_MUTATE (not CONFIRM_REQUIRED) -> runs immediately via dispatch
    assert mgr.resolve_routine_risk({"routine": "safe_mix"}) == RiskTier.SAFE_MUTATE
    res = await reg.dispatch("run_routine", {"routine": "safe_mix"})
    assert res["status"] == "ok"
    assert res["routine"] == "safe_mix"
    assert res["speak_summary"] == "Safe mix done."
    assert len(res["steps"]) == 3
    assert res["steps"][0]["status"] == "ok"
    assert res["steps"][1]["status"] == "skipped"
    assert "not registered" in res["steps"][1]["skipped_reason"]
    assert res["steps"][2]["status"] == "skipped"
    assert "not signed in" in res["steps"][2]["skipped_reason"]
    assert executed == [("media_control", {"action": "pause"})]


async def test_routine_confirm_required_aggregation_single_token_no_double_prompt(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "config.toml"
    reg = ToolRegistry()
    executed: list[str] = []

    reg.register(
        ToolDefinition(
            name="read_notes",
            description="Read notes",
            parameters={"type": "object", "properties": {}},
            handler=lambda: (executed.append("read_notes") or {"status": "ok", "notes": "hi"}),
            risk_tier=RiskTier.READ,
        )
    )
    reg.register(
        ToolDefinition(
            name="delete_file",
            description="Delete a file",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
            handler=lambda path: (executed.append(f"delete:{path}") or {"status": "trashed", "path": path}),
            risk_tier=RiskTier.CONFIRM_REQUIRED,
            summary_builder=lambda a: f"Move file '{a['path']}' to Trash",
        )
    )
    reg.register(
        ToolDefinition(
            name="gmail_send",
            description="Send email",
            parameters={
                "type": "object",
                "properties": {"to": {"type": "string"}, "subject": {"type": "string"}},
            },
            handler=lambda to, subject: (
                executed.append(f"gmail:{to}") or {"status": "sent", "to": to}
            ),
            risk_tier=RiskTier.CONFIRM_REQUIRED,
            summary_builder=lambda a: f"Send email to {a['to']} ({a['subject']})",
        )
    )

    mgr = RoutineManager(cfg, reg)
    reg.register_plugin(RoutinesPlugin(mgr))

    # Pure READ routine resolves to READ
    mgr.create_routine(
        slug="read_only_routine",
        name="Read Only",
        description="Just read",
        steps=[{"tool": "read_notes", "args": {}}],
    )
    assert mgr.resolve_routine_risk({"routine": "read_only_routine"}) == RiskTier.READ

    # High-impact routine with two CONFIRM_REQUIRED steps
    mgr.create_routine(
        slug="cleanup_and_notify",
        name="Cleanup And Notify",
        description="Read notes, delete temp file, and send summary email",
        steps=[
            {"tool": "read_notes", "args": {}},
            {"tool": "delete_file", "args": {"path": "draft.txt"}},
            {"tool": "gmail_send", "args": {"to": "alex@example.com", "subject": "Done"}},
        ],
    )

    assert mgr.resolve_routine_risk({"routine": "cleanup_and_notify"}) == RiskTier.CONFIRM_REQUIRED

    # Dispatching stages ONE combined confirmation token and executes NOTHING yet
    staged = await reg.dispatch("run_routine", {"routine": "cleanup_and_notify"})
    assert staged["status"] == "confirmation_required"
    assert "Cleanup And Notify" in staged["summary"]
    assert "draft.txt" in staged["summary"]
    assert "alex@example.com" in staged["summary"]
    assert executed == []
    assert len(reg.safety_gate.list_pending()) == 1

    # Confirming that single token executes ALL steps sequentially with NO nested prompts
    confirmed = await reg.dispatch("confirm_pending_action", {"token": staged["token"]})
    assert confirmed["status"] == "executed"
    inner = confirmed["result"]
    assert inner["status"] == "ok"
    assert len(inner["steps"]) == 3
    assert all(step["status"] in ("ok", "trashed", "sent") for step in inner["steps"])
    assert executed == ["read_notes", "delete:draft.txt", "gmail:alex@example.com"]
    assert reg.safety_gate.list_pending() == []


async def test_routine_rejects_self_referential_run_routine_step(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    reg = ToolRegistry()
    mgr = RoutineManager(cfg, reg)
    reg.register_plugin(RoutinesPlugin(mgr))

    # create_routine rejects recursive step
    bad = mgr.create_routine(
        slug="loop",
        name="Loop",
        description="Recursive routine",
        steps=[{"tool": "run_routine", "args": {"routine": "loop"}}],
    )
    assert bad["status"] == "error"
    assert "run_routine" in bad["error"]

    # Even if hand-edited into config.toml, run_routine rejects it cleanly without prompting
    cfg.write_text(
        """
[routines.manual_loop]
name = "Manual Loop"
description = "Hand edited recursion"
triggers = ["manual loop"]

[[routines.manual_loop.steps]]
tool = "run_routine"
args = { routine = "manual_loop" }
""".strip()
        + "\n",
        encoding="utf-8",
    )
    res = await reg.dispatch("run_routine", {"routine": "manual_loop"})
    assert res["status"] == "error"
    assert "run_routine" in res["error"]


# ---------------------------------------------------------------------------
# 3. Persistent Reminders
# ---------------------------------------------------------------------------


def test_reminder_store_persistence_permissions_parsing_cancel_and_pop_due(
    tmp_path: Path,
) -> None:
    rem_file = tmp_path / "state" / "reminders.json"
    now_ref = [1_700_000_000.0]

    store = ReminderStore(rem_file)
    plugin = RemindersPlugin(store, clock=lambda: now_ref[0])

    # Schedule via in_minutes
    r1 = plugin.set_reminder("Stretch break", in_minutes=10)
    assert r1["status"] == "ok"
    assert rem_file.is_file()
    mode = stat.S_IMODE(os.stat(rem_file).st_mode)
    assert mode == 0o600

    # Schedule via ISO-8601 at_iso (UTC)
    future_iso = (
        datetime.fromtimestamp(now_ref[0], tz=timezone.utc) + timedelta(minutes=25)
    ).isoformat()
    r2 = plugin.set_reminder("Call Alex", at_iso=future_iso)
    assert r2["status"] == "ok"

    # Schedule a third one to test cancel
    r3 = plugin.set_reminder("Temporary note", in_minutes=30)
    assert r3["status"] == "ok"

    # Reject past timestamp and missing time arguments
    past_iso = (
        datetime.fromtimestamp(now_ref[0], tz=timezone.utc) - timedelta(minutes=5)
    ).isoformat()
    assert plugin.set_reminder("Past", at_iso=past_iso)["status"] == "error"
    assert plugin.set_reminder("No time")["status"] == "error"

    # Reload into a brand new ReminderStore instance (simulates daemon restart)
    reloaded = ReminderStore(rem_file)
    pending = reloaded.list_pending()
    assert len(pending) == 3
    assert [p["message"] for p in pending] == ["Stretch break", "Call Alex", "Temporary note"]

    # Cancel specific reminder by ID
    cancelled = reloaded.cancel(r3["reminder_id"])
    assert cancelled["status"] == "cancelled"
    assert cancelled["reminder_id"] == r3["reminder_id"]
    assert len(reloaded.list_pending()) == 2

    # Advance clock past first reminder (10m) -> pop_due fires it exactly once
    due1 = reloaded.pop_due(now_ref[0] + 601.0)
    assert len(due1) == 1
    assert due1[0]["message"] == "Stretch break"

    # Subsequent pop_due at same timestamp returns empty (never double-fires)
    assert reloaded.pop_due(now_ref[0] + 601.0) == []

    # Even after another reload, fired reminder stays fired and remaining reminder is pending
    reloaded2 = ReminderStore(rem_file)
    assert [p["message"] for p in reloaded2.list_pending()] == ["Call Alex"]
    due2 = reloaded2.pop_due(now_ref[0] + 2000.0)
    assert len(due2) == 1
    assert due2[0]["message"] == "Call Alex"
    assert reloaded2.list_pending() == []


# ---------------------------------------------------------------------------
# 4. Proactive Announcements, DND, Mute, Active Session, Calendar & Timers
# ---------------------------------------------------------------------------


async def test_proactive_respects_dnd_and_mute_skips_spoken_audio(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        REMINDERS_PATH=tmp_path / "reminders.json",
        PROACTIVE_SPOKEN_ALERTS=True,
        PROACTIVE_RESPECT_DND=True,
    )
    notify_calls: list[list[str]] = []
    dnd_state = ["false"]  # show-banners == 'false' -> DND ON

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv[:2] == ["gsettings", "get"]:
            return CommandResult(0, dnd_state[0], "")
        if argv[0] == "notify-send":
            notify_calls.append(argv)
            return CommandResult(0, "", "")
        return CommandResult(0, "", "")

    live_calls: list[dict[str, Any]] = []
    audio = FakeAudioStream(muted=False)
    mgr = ProactiveAnnouncementManager(
        settings,
        audio=audio,
        runner=fake_runner,
        client_factory=_make_fake_client_factory([], recorded=live_calls),
    )

    # 1. GNOME DND active -> notify-send only, NO chime, NO WebSocket
    assert mgr.is_dnd_enabled() is True
    res_dnd = await mgr.announce("Reminder", "Take medication")
    assert res_dnd["delivered"] == "notification_only"
    assert len(notify_calls) == 1
    assert audio.written == []
    assert live_calls == []

    # 2. DND off, but audio.muted == True -> notify-send only, NO chime, NO WebSocket
    dnd_state[0] = "true"
    assert mgr.is_dnd_enabled() is False
    audio.set_muted(True)
    res_muted = await mgr.announce("Reminder", "Stand up")
    assert res_muted["delivered"] == "notification_only"
    assert len(notify_calls) == 2
    assert audio.written == []
    assert live_calls == []


async def test_proactive_routes_into_active_session_without_second_websocket(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        REMINDERS_PATH=tmp_path / "reminders.json",
    )
    notify_calls: list[list[str]] = []
    live_calls: list[dict[str, Any]] = []
    audio = FakeAudioStream(muted=False)

    # Real GeminiLiveSession wired to a fake underlying WebSocket connection
    reg = ToolRegistry()
    active_sess = GeminiLiveSession(settings, reg, audio)
    fake_ws = FakeLiveConnection([])
    active_sess._live_session = fake_ws

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv[0] == "notify-send":
            notify_calls.append(argv)
        return CommandResult(0, "true", "")

    mgr = ProactiveAnnouncementManager(
        settings,
        audio=audio,
        get_active_session=lambda: active_sess,
        runner=fake_runner,
        client_factory=_make_fake_client_factory([], recorded=live_calls),
    )

    res = await mgr.announce("Timer Complete", "Your timer Pasta is done.")
    assert res["delivered"] == "active_session"
    assert len(notify_calls) == 1
    assert live_calls == []  # Never opened a second WebSocket!
    assert fake_ws.sent_texts == ["[System Alert] Timer Complete: Your timer Pasta is done."]


async def test_proactive_idle_plays_reminder_chime_streams_pcm_and_handles_api_error(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        REMINDERS_PATH=tmp_path / "reminders.json",
        GEMINI_LIVE_VOICE="Kore",
    )
    audio = FakeAudioStream(muted=False)
    live_calls: list[dict[str, Any]] = []
    pcm_chunk_1 = b"\x01\x02" * 400
    pcm_chunk_2 = b"\x03\x04" * 400

    fake_messages = [
        SimpleNamespace(
            server_content=SimpleNamespace(
                model_turn=SimpleNamespace(
                    parts=[SimpleNamespace(inline_data=SimpleNamespace(data=pcm_chunk_1))]
                ),
                turn_complete=False,
                interaction_status=None,
            )
        ),
        SimpleNamespace(
            server_content=SimpleNamespace(
                model_turn=SimpleNamespace(
                    parts=[SimpleNamespace(inline_data=SimpleNamespace(data=pcm_chunk_2))]
                ),
                turn_complete=True,
                interaction_status=None,
            )
        ),
    ]

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv[:2] == ["gsettings", "get"]:
            return CommandResult(0, "true", "")
        return CommandResult(0, "", "")

    mgr = ProactiveAnnouncementManager(
        settings,
        audio=audio,
        runner=fake_runner,
        client_factory=_make_fake_client_factory(fake_messages, recorded=live_calls),
    )

    res = await mgr.announce("Reminder", "Check the oven.")
    assert res["delivered"] == "spoken"
    assert res["bytes"] == len(pcm_chunk_1) + len(pcm_chunk_2)

    # First buffer written must be ChimeKind.REMINDER, followed by streamed PCM chunks
    expected_chime = synthesize_chime(ChimeKind.REMINDER, settings.output_sample_rate)
    assert audio.written[0] == expected_chime
    assert audio.written[1] == pcm_chunk_1
    assert audio.written[2] == pcm_chunk_2

    # Verify short-lived WebSocket closed cleanly with AUDIO modality
    assert len(live_calls) == 1
    assert live_calls[0]["model"] == "gemini-4-live"
    assert live_calls[0]["config"].response_modalities == [types.Modality.AUDIO]
    assert live_calls[0]["conn"].closed is True
    assert "Check the oven." in live_calls[0]["conn"].sent_texts[0]

    # API exception must fail gracefully without raising
    audio_err = FakeAudioStream(muted=False)
    mgr_err = ProactiveAnnouncementManager(
        settings,
        audio=audio_err,
        runner=fake_runner,
        client_factory=_make_fake_client_factory([], fail_on_connect=RuntimeError("API down")),
    )
    res_err = await mgr_err.announce("Reminder", "Network test")
    assert res_err["delivered"] == "chime_and_notification"
    assert audio_err.written[0] == expected_chime


async def test_calendar_watcher_announces_4min_meeting_once_and_ignores_allday_and_far(
    tmp_path: Path,
) -> None:
    now_dt = datetime(2026, 12, 17, 14, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()

    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        REMINDERS_PATH=tmp_path / "reminders.json",
        PROACTIVE_SPOKEN_ALERTS=False,  # Notification-only for fast offline verification
        PROACTIVE_CALENDAR_ALERTS=True,
        CALENDAR_ALERT_LEAD_MINUTES=5,
    )

    events = [
        {
            "id": "ev_soon",
            "summary": "Design Review",
            "start": (now_dt + timedelta(minutes=4)).isoformat(),
        },
        {
            "id": "ev_allday",
            "summary": "Company Holiday",
            "start": "2026-12-17",  # All-day event (no 'T')
        },
        {
            "id": "ev_far",
            "summary": "Evening Sync",
            "start": (now_dt + timedelta(minutes=45)).isoformat(),
        },
    ]

    announced: list[tuple[str, str]] = []

    async def fake_fetcher() -> list[dict[str, Any]]:
        return list(events)

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv[0] == "notify-send":
            announced.append((argv[-2], argv[-1]))
        return CommandResult(0, "true", "")

    mgr = ProactiveAnnouncementManager(
        settings,
        runner=fake_runner,
        calendar_fetcher=fake_fetcher,
        clock=lambda: now_ts,
    )

    # First poll announces only the 4-minute meeting
    first = await mgr.check_upcoming_calendar_events()
    assert len(first) == 1
    assert announced == [("Upcoming Meeting", "Upcoming meeting in 4 minutes: Design Review")]

    # Second poll deduplicates (id, start) and announces nothing
    second = await mgr.check_upcoming_calendar_events()
    assert second == []
    assert len(announced) == 1


async def test_timer_completion_callback_triggers_proactive_announce(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        REMINDERS_PATH=tmp_path / "reminders.json",
        PROACTIVE_SPOKEN_ALERTS=False,
    )
    notifies: list[list[str]] = []

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv[0] == "notify-send":
            notifies.append(argv)
        return CommandResult(0, "true", "")

    proactive = ProactiveAnnouncementManager(settings, runner=fake_runner)
    announced_calls: list[tuple[str, str]] = []
    orig_announce = proactive.announce

    async def spy_announce(title: str, message: str, *, urgency: str = "normal") -> dict[str, Any]:
        announced_calls.append((title, message))
        return await orig_announce(title, message, urgency=urgency)

    proactive.announce = spy_announce  # type: ignore[method-assign]

    ctrl = UbuntuSystemController(
        runner=fake_runner,
        on_timer_done=lambda label: proactive.announce(
            "Timer Complete", f"Your timer {label} is done."
        ),
    )

    res = await ctrl.set_timer(seconds=1, label="Tea")
    assert res["status"] == "ok"
    # Wait slightly over 1s for the countdown task to complete
    await asyncio.sleep(1.15)
    assert announced_calls == [("Timer Complete", "Your timer Tea is done.")]
    assert any("Your timer Tea is done." in " ".join(cmd) for cmd in notifies)


# ---------------------------------------------------------------------------
# 5. Registry, Prompt Injection & CLI Integration
# ---------------------------------------------------------------------------


def test_default_registry_prompt_injection_and_cli_subcommands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "config.toml"
    rem_path = tmp_path / "reminders.json"
    monkeypatch.setenv("MCP_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("REMINDERS_PATH", str(rem_path))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    settings = Settings(
        _env_file=None,
        GEMINI_API_KEY="test-key",
        MCP_CONFIG_PATH=cfg_path,
        REMINDERS_PATH=rem_path,
    )
    reg = build_default_registry(settings)
    names = set(reg.list_names())
    assert {
        "list_routines",
        "run_routine",
        "create_routine",
        "delete_routine",
        "set_reminder",
        "list_reminders",
        "cancel_reminder",
    } <= names

    # GeminiLiveSession.build_live_config() includes routine triggers in system prompt
    sess = GeminiLiveSession(settings, reg)
    live_cfg = sess.build_live_config()
    prompt_text = live_cfg.system_instruction.parts[0].text
    assert "focus_mode" in prompt_text
    assert "morning_briefing" in prompt_text
    assert "end_of_day" in prompt_text
    assert "run_routine" in prompt_text
    assert "set_reminder" in prompt_text

    # CLI: routines list
    assert cli(["routines", "list"]) == 0
    out_routines = capsys.readouterr().out
    assert "focus_mode" in out_routines
    assert "morning_briefing" in out_routines
    assert "end_of_day" in out_routines

    # CLI: routines run on a custom routine with an unregistered tool (gracefully skipped)
    cfg_path.write_text(
        """
[routines.quick_check]
name = "Quick Check"
description = "Run a skipped tool safely"
triggers = ["quick check"]

[[routines.quick_check.steps]]
tool = "nonexistent_cli_tool"
args = {}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    assert cli(["routines", "run", "quick_check"]) == 0
    out_run = capsys.readouterr().out
    assert '"status": "ok"' in out_run
    assert '"skipped_reason"' in out_run

    # CLI: reminders add, list, cancel
    assert cli(["reminders", "add", "Submit report", "--in-minutes", "15"]) == 0
    out_add = capsys.readouterr().out
    assert "Submit report" in out_add

    assert cli(["reminders", "list"]) == 0
    out_list = capsys.readouterr().out
    assert "Submit report" in out_list

    assert cli(["reminders", "cancel"]) == 0
    out_cancel = capsys.readouterr().out
    assert "Cancelled" in out_cancel

    assert cli(["reminders", "list"]) == 0
    assert "No pending reminders." in capsys.readouterr().out
