"""Pure-NumPy subtle audio chimes for wake, sleep, confirmation, and timer cues."""

from __future__ import annotations

from enum import Enum
import numpy as np


class ChimeKind(str, Enum):
    WAKE = "wake"
    SLEEP = "sleep"
    CONFIRM = "confirm"
    ERROR = "error"
    TIMER = "timer"
    REMINDER = "reminder"


_CHIME_PATTERNS: dict[ChimeKind, list[tuple[float, float]]] = {
    # (frequency_hz, duration_seconds)
    ChimeKind.WAKE: [(523.25, 0.075), (783.99, 0.11)],
    ChimeKind.SLEEP: [(659.25, 0.08), (440.0, 0.12)],
    ChimeKind.CONFIRM: [(587.33, 0.07), (587.33, 0.07), (880.0, 0.12)],
    ChimeKind.ERROR: [(330.0, 0.11), (261.63, 0.15)],
    ChimeKind.TIMER: [(783.99, 0.12), (987.77, 0.12), (1174.66, 0.22)],
    ChimeKind.REMINDER: [(659.25, 0.11), (880.0, 0.18)],
}


def synthesize_chime(
    kind: ChimeKind,
    sample_rate: int = 24000,
    volume: float = 0.22,
) -> bytes:
    """Synthesize a soft, envelope-shaped 16-bit LE mono PCM chime."""
    notes = _CHIME_PATTERNS[kind]
    gap = np.zeros(int(sample_rate * 0.025), dtype=np.float32)
    segments: list[np.ndarray] = []

    for idx, (freq, duration) in enumerate(notes):
        n_samples = max(1, int(sample_rate * duration))
        t = np.linspace(0.0, duration, n_samples, endpoint=False, dtype=np.float32)
        wave = np.sin(2.0 * np.pi * freq * t, dtype=np.float32)

        # Smooth fade-in/fade-out envelope to prevent clicks
        fade = max(1, min(n_samples // 4, int(sample_rate * 0.015)))
        env = np.ones(n_samples, dtype=np.float32)
        env[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        env[-fade:] = np.linspace(1.0, 0.0, fade, dtype=np.float32)
        segments.append(wave * env * float(volume))
        if idx < len(notes) - 1:
            segments.append(gap)

    combined = np.concatenate(segments) if segments else np.zeros(1, dtype=np.float32)
    pcm = np.clip(combined * 32767.0, -32768.0, 32767.0).astype("<i2")
    return pcm.tobytes()
