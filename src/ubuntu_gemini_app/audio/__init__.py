"""Audio I/O, wake-word detection, and feedback chimes."""

from ubuntu_gemini_app.audio.chime import ChimeKind, synthesize_chime
from ubuntu_gemini_app.audio.io_stream import (
    AudioIOStream,
    PipeWireAECStatus,
    check_pipewire_aec,
    configure_pipewire_aec,
)
from ubuntu_gemini_app.audio.wake_word import WakeWordDetector

__all__ = [
    "AudioIOStream",
    "ChimeKind",
    "PipeWireAECStatus",
    "WakeWordDetector",
    "check_pipewire_aec",
    "configure_pipewire_aec",
    "synthesize_chime",
]
