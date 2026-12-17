"""Voice dictation ("Polish & Paste") powered by gemini-transcribe-live-1 in SMART mode."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Callable

from google import genai
from google.genai import types

from ubuntu_gemini_app.audio.chime import ChimeKind, synthesize_chime
from ubuntu_gemini_app.audio.io_stream import frame_rms
from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.live.session import AudioStreamLike
from ubuntu_gemini_app.state import AgentState, StatusEvent
from ubuntu_gemini_app.tools.system import CommandRunner, default_command_runner

logger = logging.getLogger(__name__)


def deliver_dictated_text(
    text: str,
    delivery_mode: str = "clipboard",
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Copy polished dictation to Wayland clipboard, optionally type it, and notify the user."""
    run = runner or default_command_runner
    cleaned = (text or "").strip()
    if not cleaned:
        return {
            "status": "empty",
            "text": "",
            "copied": False,
            "typed": False,
            "typed_backend": None,
            "delivery": "none",
        }

    # Always copy to clipboard via wl-copy so the user never loses dictated text
    copy_res = run(["wl-copy"], cleaned)
    copied = copy_res.returncode == 0
    if not copied:
        logger.warning("wl-copy failed (rc=%s): %s", copy_res.returncode, copy_res.stderr)

    typed = False
    typed_backend: str | None = None
    mode = (delivery_mode or "clipboard").strip().lower()
    if mode == "type":
        ydo_res = run(["ydotool", "type", "--file", "-"], cleaned)
        if ydo_res.returncode == 0:
            typed = True
            typed_backend = "ydotool"
        else:
            logger.info(
                "ydotool typing unavailable (rc=%s: %s); trying wtype fallback",
                ydo_res.returncode,
                ydo_res.stderr,
            )
            wtype_res = run(["wtype", "-"], cleaned)
            if wtype_res.returncode == 0:
                typed = True
                typed_backend = "wtype"
            else:
                logger.info(
                    "wtype typing unavailable (rc=%s: %s); falling back to clipboard-only",
                    wtype_res.returncode,
                    wtype_res.stderr,
                )

    preview = cleaned if len(cleaned) <= 100 else cleaned[:97].rstrip() + "..."
    if typed:
        title = "Dictation typed & copied"
    elif copied:
        title = "Dictation copied — press Ctrl+V"
    else:
        title = "Dictation complete"

    run(
        [
            "notify-send",
            "--app-name=Gemini Voice Agent",
            title,
            preview,
        ],
        None,
    )

    return {
        "status": "ok",
        "text": cleaned,
        "copied": copied,
        "typed": typed,
        "typed_backend": typed_backend,
        "delivery": typed_backend or ("clipboard" if copied else "none"),
    }


class DictationSession:
    """Streams mic audio to `gemini-transcribe-live-1` (v1beta) and delivers polished text."""

    _SPEECH_RMS_THRESHOLD = 300.0

    def __init__(
        self,
        settings: Settings,
        audio: AudioStreamLike | None = None,
        *,
        on_status: Callable[[StatusEvent], None] | None = None,
        client_factory: Callable[[str], Any] | None = None,
        runner: CommandRunner | None = None,
        clock: Callable[[], float] = time.monotonic,
        drain_timeout_seconds: float = 4.0,
    ) -> None:
        self.settings = settings
        self.audio = audio
        self._on_status = on_status
        self._client_factory = client_factory or self._default_client_factory
        self._runner = runner or default_command_runner
        self._clock = clock
        self._drain_timeout = max(0.2, float(drain_timeout_seconds))

        self.final_buffer: str = ""
        self.interim_buffer: str = ""
        self._stop_event = asyncio.Event()
        self._turn_done = asyncio.Event()
        self._stream_ended = False
        self._stop_receiving = False
        self._speech_started = False
        self._started_at = self._clock()
        self._last_speech_at = self._started_at

    @staticmethod
    def _default_client_factory(api_key: str) -> genai.Client:
        # IMPORTANT: google-genai >= 3.0 defaults to v1; Live API requires v1beta.
        return genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

    def build_live_config(self) -> types.LiveConnectConfig:
        """Build LiveConnectConfig for gemini-transcribe-live-1 (SMART or VERBATIM mode)."""
        vocab = [
            w.strip()
            for w in self.settings.dictation_custom_vocabulary.split(",")
            if w.strip()
        ][:1000]
        tx_cfg_kwargs: dict[str, Any] = {"mode": self.settings.dictation_mode}
        if vocab:
            tx_cfg_kwargs["custom_vocabulary"] = vocab
        return types.LiveConnectConfig(
            response_modalities=["TEXT"],
            input_audio_transcription=types.AudioTranscriptionConfig(**tx_cfg_kwargs),
        )

    def _emit_status(self, state: AgentState, detail: str, transcript: str = "") -> None:
        if self._on_status is None:
            return
        self._on_status(
            StatusEvent(
                state=state,
                detail=detail,
                transcript_user=transcript,
                muted=self.audio.muted if self.audio else False,
            )
        )

    def stop(self) -> None:
        """Stop capturing microphone audio and finalize the transcription."""
        self._stop_event.set()

    def request_stop(self) -> None:
        """Alias for stop() matching GeminiLiveSession lifecycle interface."""
        self.stop()

    async def run(
        self,
        *,
        play_chimes: bool = True,
        deliver: bool = True,
    ) -> dict[str, Any]:
        """Connect to gemini-transcribe-live-1, stream until stopped or silence timeout, and deliver."""
        api_key = self.settings.ensure_api_key()
        client = self._client_factory(api_key)
        config = self.build_live_config()

        self.final_buffer = ""
        self.interim_buffer = ""
        self._stop_event.clear()
        self._turn_done.clear()
        self._stream_ended = False
        self._stop_receiving = False
        self._speech_started = False
        self._started_at = self._clock()
        self._last_speech_at = self._started_at

        if play_chimes and self.audio is not None:
            await self.audio.write_audio(
                synthesize_chime(ChimeKind.WAKE, self.settings.output_sample_rate)
            )

        self._emit_status(AgentState.LISTENING, "Dictating...")

        try:
            async with client.aio.live.connect(
                model=self.settings.dictation_model,
                config=config,
            ) as session:
                receiver_task = asyncio.create_task(self._receive_loop(session))
                capture_tasks: list[asyncio.Task[Any]] = [
                    asyncio.create_task(self._stop_event.wait()),
                    asyncio.create_task(self._silence_watchdog()),
                ]
                if self.audio is not None:
                    capture_tasks.append(asyncio.create_task(self._mic_send_loop(session)))

                try:
                    await asyncio.wait(
                        [*capture_tasks, receiver_task],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in capture_tasks:
                        if not task.done():
                            task.cancel()
                    for task in capture_tasks:
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task

                # Flush buffered audio so Hybrid VAD finalizes SMART formatting
                self._stream_ended = True
                with contextlib.suppress(Exception):
                    await session.send_realtime_input(audio_stream_end=True)

                # Wait briefly (up to 4s) for generation_complete / turn_complete
                if not receiver_task.done() and not self._turn_done.is_set():
                    wait_turn = asyncio.create_task(self._turn_done.wait())
                    try:
                        await asyncio.wait(
                            [receiver_task, wait_turn],
                            timeout=self._drain_timeout,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if not wait_turn.done():
                            wait_turn.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await wait_turn

                self._stop_receiving = True
                if not receiver_task.done():
                    receiver_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await receiver_task

            final_text = self.final_buffer.strip()
            if not final_text and self.interim_buffer.strip():
                final_text = self.interim_buffer.strip()

            if deliver:
                result = await asyncio.to_thread(
                    deliver_dictated_text,
                    final_text,
                    self.settings.dictation_delivery,
                    self._runner,
                )
            else:
                result = {
                    "status": "ok" if final_text else "empty",
                    "text": final_text,
                    "copied": False,
                    "typed": False,
                    "typed_backend": None,
                    "delivery": "none",
                }
            return result
        except Exception as exc:
            logger.exception("Dictation session error")
            self._emit_status(AgentState.ERROR, f"Dictation error: {exc}")
            if play_chimes and self.audio is not None:
                await self.audio.write_audio(
                    synthesize_chime(ChimeKind.ERROR, self.settings.output_sample_rate)
                )
            raise
        finally:
            if play_chimes and self.audio is not None:
                with contextlib.suppress(Exception):
                    await self.audio.write_audio(
                        synthesize_chime(ChimeKind.SLEEP, self.settings.output_sample_rate)
                    )
            self._emit_status(AgentState.IDLE, "Standing by")

    async def _mic_send_loop(self, session: Any) -> None:
        assert self.audio is not None
        mime = f"audio/pcm;rate={self.settings.input_sample_rate}"
        async for frame in self.audio.read_frames():
            if self._stop_event.is_set():
                break
            if self.audio.muted:
                await asyncio.sleep(0.05)
                continue
            if frame_rms(frame) >= self._SPEECH_RMS_THRESHOLD:
                self._speech_started = True
                self._last_speech_at = self._clock()
            await session.send_realtime_input(
                audio=types.Blob(data=frame, mime_type=mime)
            )

    async def _silence_watchdog(self) -> None:
        timeout = self.settings.dictation_silence_timeout_seconds
        max_no_speech = max(20.0, timeout * 3.0)
        while not self._stop_event.is_set():
            await asyncio.sleep(0.15)
            now = self._clock()
            if self._speech_started:
                if now - self._last_speech_at >= timeout:
                    logger.info("Dictation silence timeout (%.1fs); finalizing.", timeout)
                    self.stop()
                    return
            elif now - self._started_at >= max_no_speech:
                logger.info("No dictation speech detected for %.1fs; stopping.", max_no_speech)
                self.stop()
                return

    async def _receive_loop(self, session: Any) -> None:
        while not self._stop_receiving:
            yielded_any = False
            async for msg in session.receive():
                yielded_any = True
                if self._stop_receiving:
                    return
                sc = getattr(msg, "server_content", None)
                if sc is None:
                    continue

                interim = getattr(sc, "interim_input_transcription", None)
                if interim is not None:
                    self.interim_buffer = getattr(interim, "text", None) or ""
                    if self.interim_buffer:
                        self._speech_started = True
                        self._last_speech_at = self._clock()
                    display = self.interim_buffer or self.final_buffer
                    self._emit_status(
                        AgentState.LISTENING,
                        f"Dictating: {display}" if display else "Dictating...",
                        transcript=display,
                    )

                final_tx = getattr(sc, "input_transcription", None)
                if final_tx is not None:
                    # CRITICAL SDK RULE for gemini-transcribe-live-1:
                    # input_transcription.text returns the full cumulative transcript — ALWAYS replace!
                    self.final_buffer = getattr(final_tx, "text", None) or ""
                    self.interim_buffer = ""
                    if self.final_buffer:
                        self._speech_started = True
                        self._last_speech_at = self._clock()
                    self._emit_status(
                        AgentState.LISTENING,
                        f"Dictating: {self.final_buffer}" if self.final_buffer else "Dictating...",
                        transcript=self.final_buffer,
                    )

                if getattr(sc, "generation_complete", False) or getattr(sc, "turn_complete", False):
                    if self._stream_ended or self._stop_event.is_set():
                        self._turn_done.set()
                        return

            if not yielded_any or self._stream_ended:
                self._turn_done.set()
                return
            await asyncio.sleep(0)
