"""Bidirectional PipeWire / sounddevice PCM audio stream with instant barge-in flush."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import logging
from pathlib import Path
import shutil
import subprocess
import time
from typing import AsyncIterator, Literal

import numpy as np

logger = logging.getLogger(__name__)

PIPEWIRE_AEC_CONF_PATH = (
    Path.home() / ".config" / "pipewire" / "pipewire.conf.d" / "99-ubuntu-gemini-aec.conf"
)

PIPEWIRE_AEC_CONF_CONTENT = """# Acoustic Echo Cancellation for ubuntu-gemini-app
# Enables a virtual Echo-Cancel Source and Sink so laptop speakers do not
# self-trigger barge-in during Gemini Live voice conversations.
context.modules = [
  { name = libpipewire-module-echo-cancel
    args = {
      library.name = aec/libspa-aec-webrtc
      node.description = "Ubuntu Gemini Echo Cancellation"
      capture.props = {
        node.name = "ubuntu_gemini_aec_capture"
      }
      source.props = {
        node.name = "ubuntu_gemini_aec_source"
        node.description = "Echo-Cancelled Microphone (Gemini Agent)"
      }
      sink.props = {
        node.name = "ubuntu_gemini_aec_sink"
        node.description = "Echo-Cancelled Speakers (Gemini Agent)"
      }
      playback.props = {
        node.name = "ubuntu_gemini_aec_playback"
      }
    }
  }
]
"""


@dataclass(slots=True)
class PipeWireAECStatus:
    """Status of PipeWire acoustic echo cancellation on this machine."""

    installed_pipewire: bool
    aec_active: bool
    config_file_exists: bool
    source_name: str | None = None
    sink_name: str | None = None
    recommendation: str = ""


def check_pipewire_aec() -> PipeWireAECStatus:
    """Inspect PipeWire/PulseAudio nodes to see if echo-cancellation is active."""
    pactl = shutil.which("pactl")
    if not pactl:
        return PipeWireAECStatus(
            installed_pipewire=False,
            aec_active=False,
            config_file_exists=PIPEWIRE_AEC_CONF_PATH.exists(),
            recommendation="pactl not found; headphones are recommended to avoid echo.",
        )

    source_name = None
    sink_name = None
    try:
        sources = subprocess.run(
            [pactl, "list", "short", "sources"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout
        sinks = subprocess.run(
            [pactl, "list", "short", "sinks"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout
        for line in sources.splitlines():
            cols = line.split("\t")
            if len(cols) >= 2 and ("echo-cancel" in cols[1].lower() or "aec" in cols[1].lower()):
                source_name = cols[1]
                break
        for line in sinks.splitlines():
            cols = line.split("\t")
            if len(cols) >= 2 and ("echo-cancel" in cols[1].lower() or "aec" in cols[1].lower()):
                sink_name = cols[1]
                break
    except Exception as exc:
        logger.debug("Failed to inspect PipeWire AEC: %s", exc)

    aec_active = bool(source_name)
    config_exists = PIPEWIRE_AEC_CONF_PATH.exists()
    if aec_active:
        recommendation = f"PipeWire echo cancellation is active ({source_name})."
    elif config_exists:
        recommendation = (
            f"AEC config exists at {PIPEWIRE_AEC_CONF_PATH}. Restart PipeWire with: "
            "systemctl --user restart pipewire pipewire-pulse"
        )
    else:
        recommendation = (
            "PipeWire echo cancellation is not enabled. Use headphones, or run "
            "'ubuntu-gemini-app setup-aec' to enable software AEC for speakers."
        )

    return PipeWireAECStatus(
        installed_pipewire=True,
        aec_active=aec_active,
        config_file_exists=config_exists,
        source_name=source_name,
        sink_name=sink_name,
        recommendation=recommendation,
    )


def configure_pipewire_aec(config_path: Path | None = None) -> Path:
    """Write PipeWire user echo-cancellation config file (non-destructive)."""
    target = config_path or PIPEWIRE_AEC_CONF_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(PIPEWIRE_AEC_CONF_CONTENT, encoding="utf-8")
    return target


def _sounddevice_available() -> bool:
    try:
        import sounddevice  # noqa: F401

        return True
    except (ImportError, OSError):
        return False


def _pipewire_cli_available() -> bool:
    return bool(shutil.which("parec") and shutil.which("pacat"))


def frame_rms(pcm_s16le: bytes) -> float:
    """Compute RMS amplitude (0..32768) of a 16-bit signed LE PCM frame."""
    if not pcm_s16le:
        return 0.0
    samples = np.frombuffer(pcm_s16le, dtype="<i2").astype(np.float64)
    if samples.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples * samples)))


class AudioIOStream:
    """Async 16 kHz PCM microphone capture and 24 kHz PCM speaker playback.

    Supports both PipeWire/PulseAudio CLI streaming (`parec`/`pacat`) and
    `sounddevice` (PortAudio), with immediate playback queue flushing for
    clean Gemini Live API barge-in.
    """

    def __init__(
        self,
        *,
        backend: Literal["auto", "pipewire", "sounddevice"] = "auto",
        input_sample_rate: int = 16000,
        output_sample_rate: int = 24000,
        frame_ms: int = 80,
    ) -> None:
        self.input_sample_rate = input_sample_rate
        self.output_sample_rate = output_sample_rate
        self.frame_ms = frame_ms
        self.frame_samples = int(input_sample_rate * frame_ms / 1000)
        self.frame_bytes = self.frame_samples * 2
        self.backend = self._resolve_backend(backend)

        self._running = False
        self._muted = False
        self._aec_active = False
        self._playback_end_at: float = 0.0
        self._capture_proc: asyncio.subprocess.Process | None = None
        self._playback_proc: asyncio.subprocess.Process | None = None
        self._playback_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=256)
        self._playback_task: asyncio.Task[None] | None = None
        self._playback_lock = asyncio.Lock()
        self._sd_in_stream = None
        self._sd_out_stream = None
        self._sd_in_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=128)
        self._sd_out_buffer: deque[bytes] = deque()

    @staticmethod
    def _resolve_backend(requested: Literal["auto", "pipewire", "sounddevice"]) -> str:
        if requested == "pipewire":
            if not _pipewire_cli_available():
                raise RuntimeError("PipeWire/Pulse CLI tools ('parec' and 'pacat') not found.")
            return "pipewire"
        if requested == "sounddevice":
            if not _sounddevice_available():
                raise RuntimeError(
                    "sounddevice backend requested but PortAudio ('libportaudio2') is not available."
                )
            return "sounddevice"
        # Auto: prefer PipeWire native CLI on Ubuntu (no libportaudio2 needed), fallback to sounddevice
        if _pipewire_cli_available():
            return "pipewire"
        if _sounddevice_available():
            return "sounddevice"
        raise RuntimeError(
            "No usable audio backend found. Install pulseaudio-utils (parec/pacat) or libportaudio2."
        )

    @property
    def muted(self) -> bool:
        return self._muted

    @property
    def aec_active(self) -> bool:
        return self._aec_active

    def is_playing_output(self, tail_seconds: float = 0.5) -> bool:
        """Return True while written 24 kHz PCM is still draining through speakers + room tail."""
        return time.monotonic() < (self._playback_end_at + tail_seconds)

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self.backend == "pipewire":
            await self._start_pipewire_capture()
            await self._start_pipewire_playback()
            self._playback_task = asyncio.create_task(self._pipewire_playback_loop())
        else:
            await self._start_sounddevice()

    async def stop(self) -> None:
        self._running = False
        if self._playback_task is not None:
            self._playback_task.cancel()
            try:
                await self._playback_task
            except asyncio.CancelledError:
                pass
            self._playback_task = None

        await self._stop_proc(self._capture_proc)
        self._capture_proc = None
        await self._stop_proc(self._playback_proc)
        self._playback_proc = None

        if self._sd_in_stream is not None:
            self._sd_in_stream.stop()
            self._sd_in_stream.close()
            self._sd_in_stream = None
        if self._sd_out_stream is not None:
            self._sd_out_stream.stop()
            self._sd_out_stream.close()
            self._sd_out_stream = None

    async def _start_pipewire_capture(self) -> None:
        aec = check_pipewire_aec()
        self._aec_active = aec.aec_active
        cmd = [
            "parec",
            "--raw",
            "--format=s16le",
            f"--rate={self.input_sample_rate}",
            "--channels=1",
            "--latency-msec=40",
        ]
        if aec.aec_active and aec.source_name:
            cmd.append(f"--device={aec.source_name}")
        self._capture_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def _start_pipewire_playback(self) -> None:
        aec = check_pipewire_aec()
        cmd = [
            "pacat",
            "--playback",
            "--raw",
            "--format=s16le",
            f"--rate={self.output_sample_rate}",
            "--channels=1",
            "--latency-msec=40",
        ]
        if aec.aec_active and aec.sink_name:
            cmd.append(f"--device={aec.sink_name}")
        self._playback_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def _start_sounddevice(self) -> None:
        import numpy as np
        import sounddevice as sd

        loop = asyncio.get_running_loop()

        def in_callback(indata, frames, time_info, status):
            data = indata.tobytes()
            loop.call_soon_threadsafe(self._enqueue_sd_input, data)

        def out_callback(outdata, frames, time_info, status):
            needed_bytes = frames * 2
            chunks: list[bytes] = []
            collected = 0
            while collected < needed_bytes and self._sd_out_buffer:
                head = self._sd_out_buffer[0]
                take = min(len(head), needed_bytes - collected)
                chunks.append(head[:take])
                if take == len(head):
                    self._sd_out_buffer.popleft()
                else:
                    self._sd_out_buffer[0] = head[take:]
                collected += take
            if collected < needed_bytes:
                chunks.append(b"\x00" * (needed_bytes - collected))
            buf = b"".join(chunks)
            outdata[:] = np.frombuffer(buf, dtype="<i2").reshape(-1, 1)

        self._sd_in_stream = sd.InputStream(
            samplerate=self.input_sample_rate,
            channels=1,
            dtype="int16",
            blocksize=self.frame_samples,
            callback=in_callback,
        )
        self._sd_out_stream = sd.OutputStream(
            samplerate=self.output_sample_rate,
            channels=1,
            dtype="int16",
            blocksize=int(self.output_sample_rate * 0.04),
            callback=out_callback,
        )
        self._sd_in_stream.start()
        self._sd_out_stream.start()

    def _enqueue_sd_input(self, data: bytes) -> None:
        if self._sd_in_queue.full():
            try:
                self._sd_in_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._sd_in_queue.put_nowait(data)
        except asyncio.QueueFull:
            pass

    async def _pipewire_playback_loop(self) -> None:
        while self._running:
            chunk = await self._playback_queue.get()
            if chunk is None:
                continue
            async with self._playback_lock:
                proc = self._playback_proc
                if proc is None or proc.returncode is not None or proc.stdin is None:
                    await self._start_pipewire_playback()
                    proc = self._playback_proc
                if proc and proc.stdin and not proc.stdin.is_closing():
                    try:
                        proc.stdin.write(chunk)
                        await proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        await self._stop_proc(self._playback_proc)
                        self._playback_proc = None

    async def read_frames(self) -> AsyncIterator[bytes]:
        """Yield fixed-size 16 kHz mono 16-bit LE PCM frames (default 80 ms / 2560 bytes)."""
        if not self._running:
            await self.start()

        if self.backend == "pipewire":
            while self._running:
                proc = self._capture_proc
                if proc is None or proc.stdout is None:
                    break
                try:
                    chunk = await proc.stdout.readexactly(self.frame_bytes)
                except asyncio.IncompleteReadError:
                    break
                yield (b"\x00" * self.frame_bytes) if self._muted else chunk
        else:
            while self._running:
                chunk = await self._sd_in_queue.get()
                yield (b"\x00" * len(chunk)) if self._muted else chunk

    async def write_audio(self, pcm_24khz: bytes) -> None:
        """Enqueue 24 kHz mono 16-bit LE PCM audio for playback."""
        if not pcm_24khz:
            return
        duration_s = len(pcm_24khz) / (self.output_sample_rate * 2.0)
        now = time.monotonic()
        self._playback_end_at = max(now, self._playback_end_at) + duration_s
        if self.backend == "pipewire":
            if self._playback_queue.full():
                try:
                    self._playback_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            await self._playback_queue.put(pcm_24khz)
        else:
            self._sd_out_buffer.append(pcm_24khz)

    async def flush_playback(self) -> None:
        """Immediately stop and discard any queued/buffered playback audio (barge-in)."""
        self._playback_end_at = 0.0
        while not self._playback_queue.empty():
            try:
                self._playback_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

        if self.backend == "pipewire":
            async with self._playback_lock:
                if self._playback_proc is not None:
                    await self._stop_proc(self._playback_proc)
                    self._playback_proc = None
                if self._running:
                    await self._start_pipewire_playback()
        else:
            self._sd_out_buffer.clear()

    @staticmethod
    async def _stop_proc(proc: asyncio.subprocess.Process | None) -> None:
        if proc is None:
            return
        if proc.stdin and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except Exception:
                pass
        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
