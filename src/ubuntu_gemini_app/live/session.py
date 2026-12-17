"""Gemini 4 Live WebSocket session with bidirectional audio, barge-in, and async tool calling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Any, Awaitable, Callable, Protocol
import uuid

from google import genai
from google.genai import types

from ubuntu_gemini_app.audio.chime import ChimeKind, synthesize_chime
from ubuntu_gemini_app.audio.io_stream import frame_rms
from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.live.prompt import build_system_prompt
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.state import AgentState, StatusEvent
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolRegistry

logger = logging.getLogger(__name__)

_GOODBYE_RE = re.compile(
    r"\b(goodbye|bye\s+gemini|that'?s\s+all|go\s+to\s+sleep|stop\s+listening|end\s+session)\b",
    re.IGNORECASE,
)


def _append_transcript(existing: str, chunk: str) -> str:
    """Append an incremental transcription chunk without mashing words together."""
    if not existing:
        return chunk.strip()
    if not chunk:
        return existing
    if chunk[0].isspace() or chunk[0] in ".,!?;:)'\"":
        return (existing + chunk).strip()
    return f"{existing} {chunk.strip()}"


class AudioStreamLike(Protocol):
    """Protocol implemented by AudioIOStream and test fakes."""

    @property
    def muted(self) -> bool: ...

    def read_frames(self): ...

    async def write_audio(self, pcm_24khz: bytes) -> None: ...

    async def flush_playback(self) -> None: ...


class GeminiLiveSession:
    """Manages one active voice conversation with `gemini-4-live` over `v1beta` WebSocket."""

    def __init__(
        self,
        settings: Settings,
        registry: ToolRegistry,
        audio: AudioStreamLike | None = None,
        *,
        on_status: Callable[[StatusEvent], None] | None = None,
        client_factory: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        memory_store: Any | None = None,
        transcript_store: Any | None = None,
        routine_manager: Any | None = None,
        location_provider: Any | None = None,
        prior_turns: list[dict[str, Any]] | None = None,
        echo_protection_override: str | None = None,
        manual_vad: bool = False,
        ptt_holding: bool = False,
        usage_tracker: Any | None = None,
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.audio = audio
        self._on_status = on_status
        self._client_factory = client_factory or self._default_client_factory
        self._clock = clock
        self._memory_store = memory_store
        self._transcript_store = transcript_store
        self._routine_manager = routine_manager
        self._location_provider = location_provider
        self._usage_tracker = usage_tracker
        self._prior_turns: list[dict[str, Any]] = list(prior_turns or [])
        self._prior_turns_injected = False
        self._history_session_id: str | None = None
        self._turn_user_recorded = False
        self._turn_model_recorded = False
        self._echo_protection_override = echo_protection_override
        self._initial_settings_echo = settings.echo_protection
        self.manual_vad = bool(manual_vad)
        self._ptt_holding: bool = bool(ptt_holding)

        self._active = False
        self._stop_event = asyncio.Event()
        self._interrupt_event = asyncio.Event()
        self._reconnect_event = asyncio.Event()
        self._reconnect_after_turn = False
        self._last_activity = self._clock()
        self._resumption_handle: str | None = None
        self._in_flight_tools: dict[str, asyncio.Task[None]] = {}
        self._last_user_transcript = ""
        self._last_model_transcript = ""
        self._model_speaking_turn = False
        self._current_state = AgentState.IDLE
        self._goodbye_requested = False
        self._live_session: Any | None = None
        self._screen_share_task: asyncio.Task[None] | None = None
        self._screen_sharing = False

        # Per-session usage counters populated from LiveServerMessage.usage_metadata
        self._usage_prompt_tokens = 0
        self._usage_cached_tokens = 0
        self._usage_response_tokens = 0
        self._usage_thought_tokens = 0
        self._usage_total_tokens = 0

        # Ensure end_voice_session tool is always registered
        if self.registry.get("end_voice_session") is None:
            self.registry.register(
                ToolDefinition(
                    name="end_voice_session",
                    description=(
                        "End the current voice conversation and return to wake-word standby "
                        "after the user says goodbye or asks to stop listening."
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "reason": {
                                "type": "string",
                                "description": "Brief reason for ending the session.",
                            }
                        },
                    },
                    handler=self._handle_end_session_tool,
                    risk_tier=RiskTier.SAFE_MUTATE,
                )
            )

    @staticmethod
    def _default_client_factory(api_key: str) -> genai.Client:
        # IMPORTANT: google-genai >= 3.0 defaults to v1; Live API requires v1beta.
        return genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

    def _handle_end_session_tool(self, reason: str = "user_requested") -> dict[str, Any]:
        self._goodbye_requested = True
        return {"status": "ending_session", "reason": reason}

    @property
    def is_screen_sharing(self) -> bool:
        return self._screen_sharing

    @property
    def is_ptt_holding(self) -> bool:
        return self._ptt_holding

    def _effective_echo_protection(self) -> str:
        if self.settings.echo_protection != self._initial_settings_echo:
            return self.settings.echo_protection
        if self._echo_protection_override is not None:
            return self._echo_protection_override
        return self.settings.echo_protection

    def set_echo_protection(self, mode: str) -> None:
        """Immediately apply a runtime echo protection mode change to this session."""
        self._echo_protection_override = mode
        self._initial_settings_echo = mode
        self.settings.echo_protection = mode  # type: ignore[assignment]

    def request_reconnect(self, *, after_turn: bool = True) -> None:
        """Request a clean WebSocket reconnect (e.g. after switching voice or thinking level)."""
        if after_turn and (self._model_speaking_turn or self._in_flight_tools):
            self._reconnect_after_turn = True
            return
        self._reconnect_after_turn = False
        self._reconnect_event.set()

    async def ptt_press(self) -> bool:
        """Begin Push-to-Talk manual speech activity window."""
        self._touch()
        if self.audio is not None:
            await self.audio.flush_playback()
        self._ptt_holding = True
        if self._live_session is not None:
            await self._live_session.send_realtime_input(
                activity_start=types.ActivityStart()
            )
        self._emit_status(AgentState.LISTENING, "Push-to-Talk: recording...")
        return True

    async def ptt_release(self) -> bool:
        """End Push-to-Talk manual speech activity window so Gemini responds."""
        if not self._ptt_holding:
            return False
        self._touch()
        self._ptt_holding = False
        if self._live_session is not None:
            await self._live_session.send_realtime_input(
                activity_end=types.ActivityEnd()
            )
        self._emit_status(AgentState.THINKING, "Processing...")
        return True

    def build_live_config(self) -> types.LiveConnectConfig:
        """Build a current google-genai >= 3.2.0 LiveConnectConfig for gemini-4-live."""
        memory_block = ""
        if self._memory_store is not None:
            try:
                memory_block = self._memory_store.format_for_prompt()
            except Exception as exc:
                logger.warning("Failed loading memories for system prompt: %s", exc)

        routines_block = ""
        if self._routine_manager is not None:
            try:
                routines_block = self._routine_manager.format_for_prompt()
            except Exception as exc:
                logger.warning("Failed loading routines for system prompt: %s", exc)
        elif self.registry.get("run_routine") is not None:
            try:
                from ubuntu_gemini_app.tools.routines import RoutineManager

                routines_block = RoutineManager(
                    self.settings.mcp_config_path, self.registry
                ).format_for_prompt()
            except Exception as exc:
                logger.warning("Failed loading default routines for system prompt: %s", exc)

        location_block = ""
        if self._location_provider is not None:
            try:
                location_block = self._location_provider.format_for_prompt()
            except Exception as exc:
                logger.warning("Failed loading location for system prompt: %s", exc)

        kwargs: dict[str, Any] = {
            "response_modalities": [types.Modality.AUDIO],
            "system_instruction": types.Content(
                parts=[
                    types.Part(
                        text=build_system_prompt(
                            memory_block=memory_block,
                            routines_block=routines_block,
                            location_block=location_block,
                        )
                    )
                ]
            ),
            "input_audio_transcription": types.AudioTranscriptionConfig(),
            "output_audio_transcription": types.AudioTranscriptionConfig(),
            "context_window_compression": types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            ),
            "session_resumption": types.SessionResumptionConfig(
                handle=self._resumption_handle
            ),
        }

        if self.settings.gemini_live_voice:
            kwargs["speech_config"] = types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.settings.gemini_live_voice
                    )
                )
            )

        thinking_level = self.settings.gemini_thinking_level
        if thinking_level and thinking_level != "minimal":
            kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=thinking_level
            )

        tools = list(self.registry.to_genai_tools())
        if self.settings.enable_google_search:
            tools.append(types.Tool(google_search=types.GoogleSearch()))
        if tools:
            kwargs["tools"] = tools

        if self.settings.enable_proactive_video:
            kwargs["proactivity"] = types.ProactivityConfig(proactive_video=True)

        if self.manual_vad:
            kwargs["realtime_input_config"] = types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    disabled=True
                )
            )
        elif self._effective_echo_protection() != "off":
            kwargs["realtime_input_config"] = types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
                    prefix_padding_ms=200,
                    silence_duration_ms=500,
                )
            )

        return types.LiveConnectConfig(**kwargs)

    def _emit_status(self, state: AgentState, detail: str = "") -> None:
        self._current_state = state
        if self._on_status is None:
            return
        pending = self.registry.safety_gate.list_pending()
        active_pending = pending[-1] if pending else None
        self._on_status(
            StatusEvent(
                state=state,
                detail=detail,
                transcript_user=self._last_user_transcript,
                transcript_model=self._last_model_transcript,
                pending_token=active_pending.token if active_pending else None,
                pending_summary=active_pending.summary if active_pending else None,
                muted=self.audio.muted if self.audio else False,
                screen_sharing=self._screen_sharing,
            )
        )

    def _touch(self) -> None:
        self._last_activity = self._clock()

    def _record_turn(
        self,
        role: str,
        text: str,
        *,
        tool_name: str | None = None,
        tool_summary: str | None = None,
    ) -> None:
        if self._transcript_store is None or self._history_session_id is None:
            return
        try:
            self._transcript_store.append_turn(
                self._history_session_id,
                role,
                text,
                tool_name=tool_name,
                tool_summary=tool_summary,
            )
        except Exception as exc:
            logger.warning("Failed recording %s turn to transcript store: %s", role, exc)

    def _flush_user_turn(self) -> None:
        if self._last_user_transcript and not self._turn_user_recorded:
            self._record_turn("user", self._last_user_transcript)
            self._turn_user_recorded = True

    def _flush_model_turn(self) -> None:
        if self._last_model_transcript and not self._turn_model_recorded:
            self._record_turn("model", self._last_model_transcript)
            self._turn_model_recorded = True

    async def notify_external_confirmation(
        self,
        action_status: str,
        summary: str,
        detail: str = "",
    ) -> None:
        """Inform the active Live session when the user approves/cancels via the desktop UI."""
        if self._live_session is None:
            return
        status_norm = action_status.strip().lower()
        extra = f" Result: {detail.strip()}" if detail and detail.strip() else ""
        if status_norm in ("approved", "executed", "confirmed"):
            notice = (
                f"[Desktop UI confirmation: User APPROVED '{summary}'. "
                f"The action has already been executed.{extra}] "
                "Acknowledge briefly and do not ask for confirmation again."
            )
        else:
            notice = (
                f"[Desktop UI confirmation: User CANCELLED '{summary}'. "
                f"The action was cancelled.{extra}] "
                "Acknowledge briefly and do not execute it."
            )
        await self._live_session.send_realtime_input(text=notice)
        self._touch()

    async def inject_system_alert(self, text: str) -> bool:
        """Inject a proactive alert into the active Live session if connected."""
        if self._live_session is None:
            return False
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        await self._live_session.send_realtime_input(text=f"[System Alert] {cleaned}")
        self._touch()
        return True

    def request_stop(self) -> None:
        """Signal the active Live session to close cleanly."""
        self._active = False
        self._stop_event.set()

    async def interrupt_speaking(self) -> None:
        """Immediately stop Gemini's current spoken output while staying in the conversation."""
        self._touch()
        self._interrupt_event.set()
        if self.audio is not None:
            await self.audio.flush_playback()
        self._emit_status(AgentState.LISTENING, "Interrupted — listening")

    async def send_image_frame(self, jpeg_bytes: bytes) -> bool:
        """Send a JPEG video frame into the active Gemini 4 Live session."""
        if self._live_session is None or not jpeg_bytes:
            return False
        await self._live_session.send_realtime_input(
            video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
        )
        self._touch()
        return True

    async def start_screen_share(
        self,
        capture_fn: Callable[[], Awaitable[bytes]],
        fps: float = 1.0,
    ) -> dict[str, Any]:
        """Start periodic visual frame streaming into the active Live session."""
        clamped_fps = max(0.2, min(2.0, float(fps)))
        if self._screen_share_task is not None and not self._screen_share_task.done():
            await self.stop_screen_share()

        self._screen_sharing = True
        self._emit_status(self._current_state, "Screen sharing active")
        self._screen_share_task = asyncio.create_task(
            self._screen_share_loop(capture_fn, clamped_fps)
        )
        return {"status": "ok", "screen_sharing": True, "fps": clamped_fps}

    async def stop_screen_share(self) -> dict[str, Any]:
        """Stop periodic visual frame streaming if active."""
        was_active = self._screen_sharing
        self._screen_sharing = False
        task = self._screen_share_task
        self._screen_share_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if was_active:
            self._emit_status(self._current_state, "Screen sharing stopped")
        return {"status": "ok", "screen_sharing": False, "was_active": was_active}

    async def _screen_share_loop(
        self,
        capture_fn: Callable[[], Awaitable[bytes]],
        fps: float,
    ) -> None:
        interval = 1.0 / max(0.2, fps)
        consecutive_errors = 0
        try:
            while self._screen_sharing and not self._stop_event.is_set():
                try:
                    jpeg_bytes = await capture_fn()
                    if jpeg_bytes:
                        await self.send_image_frame(jpeg_bytes)
                    consecutive_errors = 0
                    await asyncio.sleep(interval)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    consecutive_errors += 1
                    backoff = min(5.0, interval * (2 ** min(consecutive_errors, 4)))
                    logger.warning(
                        "Screen share capture error (attempt %d, backoff %.1fs): %s",
                        consecutive_errors,
                        backoff,
                        exc,
                    )
                    await asyncio.sleep(backoff)
        except asyncio.CancelledError:
            raise
        finally:
            self._screen_sharing = False

    async def run(
        self,
        *,
        initial_text: str | None = None,
        play_chimes: bool = True,
        on_connected: Callable[[GeminiLiveSession], Awaitable[None]] | None = None,
    ) -> None:
        """Connect to gemini-4-live and run until silence timeout, goodbye, or stop()."""
        api_key = self.settings.ensure_api_key()
        client = self._client_factory(api_key)

        self._active = True
        self._stop_event.clear()
        self._reconnect_event.clear()
        self._reconnect_after_turn = False
        self._goodbye_requested = False
        self._last_user_transcript = ""
        self._last_model_transcript = ""
        self._turn_user_recorded = False
        self._turn_model_recorded = False
        self._prior_turns_injected = False
        self._usage_prompt_tokens = 0
        self._usage_cached_tokens = 0
        self._usage_response_tokens = 0
        self._usage_thought_tokens = 0
        self._usage_total_tokens = 0
        started_mono = self._clock()
        started_wall = time.time()
        self._touch()

        if self._transcript_store is not None:
            try:
                self._history_session_id = self._transcript_store.start_session()
            except Exception as exc:
                logger.warning("Failed starting transcript history session: %s", exc)
                self._history_session_id = None
        usage_session_id = self._history_session_id or uuid.uuid4().hex[:16]

        if play_chimes and self.audio is not None:
            await self.audio.write_audio(
                synthesize_chime(ChimeKind.WAKE, self.settings.output_sample_rate)
            )

        initial_detail = (
            "Push-to-Talk: recording..."
            if (self.manual_vad and self._ptt_holding)
            else ("Push-to-Talk ready" if self.manual_vad else "Connected to Gemini Live")
        )
        self._emit_status(AgentState.LISTENING, initial_detail)

        try:
            while self._active and not self._stop_event.is_set():
                should_reconnect = await self._run_connection(
                    client,
                    initial_text=initial_text,
                    on_connected=on_connected,
                )
                initial_text = None  # Only send initial prompt once
                on_connected = None  # Only invoke startup hook once
                if not should_reconnect:
                    break
        except Exception as exc:
            logger.exception("Gemini Live session error")
            self._emit_status(AgentState.ERROR, str(exc))
            if play_chimes and self.audio is not None:
                await self.audio.write_audio(
                    synthesize_chime(ChimeKind.ERROR, self.settings.output_sample_rate)
                )
            raise
        finally:
            self._active = False
            self._flush_user_turn()
            self._flush_model_turn()
            if self._usage_tracker is not None:
                try:
                    ended_wall = time.time()
                    duration_seconds = max(0.0, float(self._clock() - started_mono))
                    self._usage_tracker.record_session(
                        session_id=usage_session_id,
                        model=self.settings.gemini_live_model,
                        started_at=started_wall,
                        ended_at=ended_wall,
                        duration_seconds=duration_seconds,
                        prompt_tokens=self._usage_prompt_tokens,
                        cached_tokens=self._usage_cached_tokens,
                        response_tokens=self._usage_response_tokens,
                        thought_tokens=self._usage_thought_tokens,
                        total_tokens=self._usage_total_tokens,
                    )
                except Exception as exc:
                    logger.warning("Failed recording Live session usage: %s", exc)
            if self._transcript_store is not None and self._history_session_id is not None:
                try:
                    self._transcript_store.end_session(self._history_session_id)
                except Exception as exc:
                    logger.warning("Failed finalizing transcript history session: %s", exc)
                finally:
                    self._history_session_id = None
            await self.stop_screen_share()
            await self._cancel_all_tools()
            if play_chimes and self.audio is not None:
                await self.audio.write_audio(
                    synthesize_chime(ChimeKind.SLEEP, self.settings.output_sample_rate)
                )
            self._emit_status(AgentState.IDLE, "Standing by")

    async def _run_connection(
        self,
        client: Any,
        *,
        initial_text: str | None,
        on_connected: Callable[[GeminiLiveSession], Awaitable[None]] | None = None,
    ) -> bool:
        """Run a single WebSocket lifecycle. Returns True if GoAway requested reconnect."""
        config = self.build_live_config()
        reconnect_requested = False

        async with client.aio.live.connect(
            model=self.settings.gemini_live_model,
            config=config,
        ) as session:
            self._live_session = session
            try:
                if self._prior_turns and not self._prior_turns_injected:
                    content_turns: list[types.Content] = []
                    for turn in self._prior_turns:
                        role = str(turn.get("role", "")).strip().lower()
                        text = str(turn.get("text", "")).strip()
                        if role not in ("user", "model") or not text:
                            continue
                        content_turns.append(
                            types.Content(role=role, parts=[types.Part(text=text)])
                        )
                    if content_turns:
                        await session.send_client_content(
                            turns=content_turns,
                            turn_complete=False,
                        )
                        self._touch()
                    self._prior_turns_injected = True
                if on_connected is not None:
                    await on_connected(self)
                if self.manual_vad and self._ptt_holding:
                    await session.send_realtime_input(
                        activity_start=types.ActivityStart()
                    )
                    self._touch()
                    self._emit_status(AgentState.LISTENING, "Push-to-Talk: recording...")
                if initial_text:
                    self._touch()
                    self._last_user_transcript = initial_text
                    self._record_turn("user", initial_text)
                    self._turn_user_recorded = True
                    self._emit_status(AgentState.THINKING, initial_text)
                    await session.send_realtime_input(text=initial_text)

                tasks: list[asyncio.Task[Any]] = []
                receiver_task = asyncio.create_task(self._receive_loop(session))
                watchdog_task = asyncio.create_task(self._inactivity_watchdog())
                tasks.extend([receiver_task, watchdog_task])

                if self.audio is not None:
                    mic_task = asyncio.create_task(self._mic_send_loop(session))
                    tasks.append(mic_task)

                stop_waiter = asyncio.create_task(self._stop_event.wait())
                reconnect_waiter = asyncio.create_task(self._reconnect_event.wait())
                tasks.extend([stop_waiter, reconnect_waiter])

                try:
                    done, pending = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_COMPLETED
                    )
                    if receiver_task in done and not receiver_task.cancelled():
                        exc = receiver_task.exception()
                        if exc is not None:
                            raise exc
                        reconnect_requested = bool(receiver_task.result())
                    elif reconnect_waiter in done and not reconnect_waiter.cancelled():
                        self._reconnect_event.clear()
                        reconnect_requested = True
                finally:
                    await self.stop_screen_share()
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    for task in tasks:
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task
                    with contextlib.suppress(Exception):
                        if self.manual_vad:
                            if self._ptt_holding:
                                self._ptt_holding = False
                                await session.send_realtime_input(
                                    activity_end=types.ActivityEnd()
                                )
                        else:
                            await session.send_realtime_input(audio_stream_end=True)
            finally:
                self._live_session = None

        return reconnect_requested and self._active and not self._stop_event.is_set()

    async def _mic_send_loop(self, session: Any) -> None:
        assert self.audio is not None
        mime = f"audio/pcm;rate={self.settings.input_sample_rate}"
        consecutive_loud = 0
        pending_loud_frame: bytes | None = None
        barge_in_open = False

        async for frame in self.audio.read_frames():
            if not self._active or self._stop_event.is_set():
                break
            if self.audio.muted:
                await asyncio.sleep(0.05)
                continue
            if self.manual_vad and not self._ptt_holding:
                await asyncio.sleep(0.02)
                continue

            mode = self._effective_echo_protection()
            rms_threshold = float(self.settings.barge_in_rms_threshold)
            tail = self.settings.playback_echo_tail_seconds

            if self._interrupt_event.is_set():
                self._interrupt_event.clear()
                barge_in_open = True
                consecutive_loud = 0
                pending_loud_frame = None

            is_playing_fn = getattr(self.audio, "is_playing_output", None)
            playing = bool(is_playing_fn(tail)) if callable(is_playing_fn) else False

            out_frame = frame
            if not playing:
                consecutive_loud = 0
                pending_loud_frame = None
                barge_in_open = False
            elif mode == "half_duplex":
                out_frame = b"\x00" * len(frame)
            elif mode == "auto":
                if not barge_in_open:
                    if rms_threshold > 0 and frame_rms(frame) >= rms_threshold:
                        consecutive_loud += 1
                        if consecutive_loud >= 2:
                            barge_in_open = True
                            # Immediately silence Gemini's speakers so user doesn't talk over it
                            await self.audio.flush_playback()
                            self._emit_status(AgentState.LISTENING, "Interrupted — listening")
                            if pending_loud_frame is not None:
                                await session.send_realtime_input(
                                    audio=types.Blob(data=pending_loud_frame, mime_type=mime)
                                )
                                pending_loud_frame = None
                        else:
                            pending_loud_frame = frame
                            out_frame = b"\x00" * len(frame)
                    else:
                        consecutive_loud = 0
                        pending_loud_frame = None
                        out_frame = b"\x00" * len(frame)

            await session.send_realtime_input(
                audio=types.Blob(data=out_frame, mime_type=mime)
            )

    def _accumulate_usage(self, usage: Any) -> None:
        prompt_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        cached_tok = int(getattr(usage, "cached_content_token_count", 0) or 0)
        response_tok = int(getattr(usage, "response_token_count", 0) or 0)
        thought_tok = int(getattr(usage, "thoughts_token_count", 0) or 0)
        total_tok = int(getattr(usage, "total_token_count", 0) or 0)
        self._usage_prompt_tokens += prompt_tok
        self._usage_cached_tokens += cached_tok
        self._usage_response_tokens += response_tok
        self._usage_thought_tokens += thought_tok
        self._usage_total_tokens += (
            total_tok if total_tok > 0 else (prompt_tok + response_tok + thought_tok)
        )

    async def _receive_loop(self, session: Any) -> bool:
        """Receive server messages across turns. Returns True if GoAway triggered."""
        while self._active and not self._stop_event.is_set():
            async for message in session.receive():
                if not self._active or self._stop_event.is_set():
                    return False

                usage = getattr(message, "usage_metadata", None)
                if usage is not None:
                    self._accumulate_usage(usage)

                if getattr(message, "go_away", None):
                    logger.info(
                        "Received GoAway from Gemini Live (time_left=%s); reconnecting.",
                        getattr(message.go_away, "time_left", None),
                    )
                    return True

                resumption = getattr(message, "session_resumption_update", None)
                if resumption and getattr(resumption, "resumable", False):
                    if getattr(resumption, "new_handle", None):
                        self._resumption_handle = resumption.new_handle

                cancellation = getattr(message, "tool_call_cancellation", None)
                if cancellation and getattr(cancellation, "ids", None):
                    await self._cancel_tools(list(cancellation.ids))

                tool_call = getattr(message, "tool_call", None)
                if tool_call and getattr(tool_call, "function_calls", None):
                    self._touch()
                    self._emit_status(AgentState.THINKING, "Running tool...")
                    for call in tool_call.function_calls:
                        task = asyncio.create_task(self._execute_tool_call(session, call))
                        self._in_flight_tools[call.id] = task

                content = getattr(message, "server_content", None)
                if content is not None:
                    await self._handle_server_content(content)

                if not self._active or self._stop_event.is_set():
                    return False

            # If receive() iterator finished naturally without stop, brief yield
            await asyncio.sleep(0)
        return False

    async def _handle_server_content(self, content: Any) -> None:
        # 1. Instant barge-in flush on interruption
        if getattr(content, "interrupted", None) is True:
            self._touch()
            if self.audio is not None:
                await self.audio.flush_playback()
            self._emit_status(AgentState.LISTENING, "Interrupted — listening")

        # 2. Input / Output transcriptions (streamed incrementally in chunks)
        in_tx = getattr(content, "input_transcription", None)
        if in_tx and getattr(in_tx, "text", None):
            self._touch()
            if self._model_speaking_turn:
                self._flush_model_turn()
                self._last_user_transcript = ""
                self._turn_user_recorded = False
                self._model_speaking_turn = False
            elif self._turn_user_recorded:
                self._last_user_transcript = ""
                self._turn_user_recorded = False
            self._last_user_transcript = _append_transcript(
                self._last_user_transcript, in_tx.text
            )
            self._turn_user_recorded = False
            if _GOODBYE_RE.search(self._last_user_transcript):
                self._goodbye_requested = True
            self._emit_status(self._current_state, self._last_user_transcript)

        out_tx = getattr(content, "output_transcription", None)
        if out_tx and getattr(out_tx, "text", None):
            self._touch()
            if not self._model_speaking_turn or self._turn_model_recorded:
                self._flush_user_turn()
                self._last_model_transcript = ""
                self._turn_model_recorded = False
                self._model_speaking_turn = True
            self._last_model_transcript = _append_transcript(
                self._last_model_transcript, out_tx.text
            )
            self._turn_model_recorded = False
            self._emit_status(AgentState.SPEAKING, self._last_model_transcript)

        # 3. Process ALL parts in model_turn (audio chunks may share turn with other parts)
        model_turn = getattr(content, "model_turn", None)
        if model_turn and getattr(model_turn, "parts", None):
            for part in model_turn.parts:
                inline = getattr(part, "inline_data", None)
                if inline and getattr(inline, "data", None):
                    self._touch()
                    if not self._model_speaking_turn:
                        self._flush_user_turn()
                    if self._current_state != AgentState.SPEAKING:
                        self._emit_status(AgentState.SPEAKING, self._last_model_transcript)
                    if self.audio is not None:
                        await self.audio.write_audio(inline.data)

        # 4. Turn / interaction lifecycle tracking
        interaction_status = getattr(content, "interaction_status", None)
        turn_complete = getattr(content, "turn_complete", None)

        is_idle = False
        if interaction_status is not None:
            status_str = (
                interaction_status.name
                if hasattr(interaction_status, "name")
                else str(interaction_status)
            )
            if status_str == "IN_PROGRESS":
                self._touch()
                if self._current_state == AgentState.LISTENING:
                    self._emit_status(AgentState.THINKING, "Thinking...")
            elif status_str == "IDLE":
                is_idle = True
        elif turn_complete is True:
            is_idle = True

        if is_idle:
            self._touch()
            self._flush_user_turn()
            self._flush_model_turn()
            self._model_speaking_turn = False
            if self._goodbye_requested:
                # Allow short drain for final goodbye audio
                await asyncio.sleep(0.35)
                self.request_stop()
                return
            if self._reconnect_after_turn and not self._in_flight_tools:
                self._reconnect_after_turn = False
                await asyncio.sleep(0.35)
                self._reconnect_event.set()
                return
            if self._in_flight_tools:
                self._emit_status(AgentState.THINKING, "Running tool...")
            elif self.registry.safety_gate.list_pending():
                pending = self.registry.safety_gate.list_pending()[-1]
                self._emit_status(AgentState.CONFIRMING, pending.summary)
            else:
                self._emit_status(AgentState.LISTENING, "Listening")

    async def _execute_tool_call(self, session: Any, call: Any) -> None:
        call_id = call.id
        call_name = call.name
        call_args = dict(call.args or {})
        try:
            result = await self.registry.dispatch(call_name, call_args)
            tool_summary = str(
                result.get("summary")
                or result.get("error")
                or result.get("message")
                or f"{call_name}: {result.get('status', 'ok')}"
            )[:240]
            self._record_turn(
                "tool",
                tool_summary,
                tool_name=call_name,
                tool_summary=tool_summary,
            )
            if result.get("status") == "confirmation_required":
                if self.audio is not None:
                    await self.audio.write_audio(
                        synthesize_chime(ChimeKind.CONFIRM, self.settings.output_sample_rate)
                    )
                self._emit_status(
                    AgentState.CONFIRMING,
                    str(result.get("summary", "Awaiting confirmation")),
                )
            response = types.FunctionResponse(
                id=call_id,
                name=call_name,
                response=result,
            )
            await session.send_tool_response(function_responses=[response])
            self._touch()
        except asyncio.CancelledError:
            logger.info("Tool call %s (%s) cancelled by server.", call_name, call_id)
            raise
        except Exception as exc:
            logger.exception("Failed sending tool response for %s", call_name)
            with contextlib.suppress(Exception):
                await session.send_tool_response(
                    function_responses=[
                        types.FunctionResponse(
                            id=call_id,
                            name=call_name,
                            response={"status": "error", "error": str(exc)},
                        )
                    ]
                )
        finally:
            self._in_flight_tools.pop(call_id, None)

    async def _cancel_tools(self, ids: list[str]) -> None:
        for call_id in ids:
            task = self._in_flight_tools.pop(call_id, None)
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _cancel_all_tools(self) -> None:
        await self._cancel_tools(list(self._in_flight_tools.keys()))

    async def _inactivity_watchdog(self) -> None:
        timeout = self.settings.inactivity_timeout_seconds
        while self._active and not self._stop_event.is_set():
            await asyncio.sleep(0.25)
            is_playing_fn = getattr(self.audio, "is_playing_output", None) if self.audio else None
            if (
                self._in_flight_tools
                or (self.manual_vad and self._ptt_holding)
                or (callable(is_playing_fn) and is_playing_fn(0.5))
            ):
                self._touch()
                continue
            elapsed = self._clock() - self._last_activity
            if elapsed >= timeout:
                logger.info("Session idle for %.1fs; returning to wake-word mode.", elapsed)
                self.request_stop()
                return
