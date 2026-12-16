"""Always-listening offline openWakeWord ONNX detector."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import time
from typing import Callable

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class WakeDetection:
    """Result emitted when wake word crosses threshold."""

    model_name: str
    score: float
    timestamp: float


class WakeWordDetector:
    """Streams 80 ms 16 kHz int16 mono PCM frames through openWakeWord (ONNX)."""

    def __init__(
        self,
        model_name_or_path: str = "hey_jarvis",
        *,
        threshold: float = 0.5,
        cooldown_seconds: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        auto_download: bool = True,
        _model_override: object | None = None,
    ) -> None:
        self.model_name_or_path = model_name_or_path
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._auto_download = auto_download
        self._last_trigger_at: float = -1e9
        self._model = _model_override
        self._active_model_label = Path(model_name_or_path).stem

    def load(self) -> None:
        """Load the openWakeWord ONNX model, downloading pre-trained weights if needed."""
        if self._model is not None:
            return

        import openwakeword
        from openwakeword.model import Model

        model_arg = self.model_name_or_path
        path_candidate = Path(model_arg).expanduser()

        if path_candidate.suffix == ".onnx":
            if not path_candidate.exists():
                raise FileNotFoundError(
                    f"Custom wake-word ONNX model not found at {path_candidate}"
                )
            self._ensure_preprocessor_models()
            self._model = Model(
                wakeword_models=[str(path_candidate)],
                inference_framework="onnx",
            )
            self._active_model_label = path_candidate.stem
            return

        if model_arg in openwakeword.MODELS:
            onnx_path = Path(openwakeword.MODELS[model_arg]["model_path"]).with_suffix(".onnx")
            if not onnx_path.exists() and self._auto_download:
                logger.info("Downloading openWakeWord ONNX model '%s'...", model_arg)
                openwakeword.utils.download_models(model_names=[model_arg])
            self._ensure_preprocessor_models()
            self._model = Model(
                wakeword_models=[str(onnx_path) if onnx_path.exists() else model_arg],
                inference_framework="onnx",
            )
            self._active_model_label = model_arg
            return

        raise ValueError(
            f"Unknown WAKE_WORD_MODEL '{model_arg}'. Choose one of "
            f"{sorted(openwakeword.MODELS.keys())} or provide a path to a .onnx file."
        )

    def _ensure_preprocessor_models(self) -> None:
        import openwakeword

        # Ensure melspectrogram & embedding ONNX feature extractors exist
        feature_models = getattr(openwakeword, "FEATURE_MODELS", {})
        missing = False
        for cfg in feature_models.values():
            p = Path(cfg["model_path"]).with_suffix(".onnx")
            if not p.exists():
                missing = True
                break
        if missing and self._auto_download:
            logger.info("Downloading openWakeWord ONNX audio preprocessor models...")
            openwakeword.utils.download_models(model_names=[])

    def reset(self) -> None:
        """Reset openWakeWord internal prediction buffers after a session ends."""
        if self._model is not None and hasattr(self._model, "reset"):
            self._model.reset()

    def process_frame(self, pcm_16khz_s16le: bytes) -> WakeDetection | None:
        """Feed one 16 kHz int16 mono PCM frame and return WakeDetection if triggered."""
        if self._model is None:
            self.load()

        audio = np.frombuffer(pcm_16khz_s16le, dtype="<i2")
        if audio.size == 0:
            return None

        scores: dict[str, float] = self._model.predict(audio)
        if not scores:
            return None

        best_name, best_score = max(scores.items(), key=lambda kv: float(kv[1]))
        score_val = float(best_score)
        now = self._clock()
        if score_val >= self.threshold and (now - self._last_trigger_at) >= self.cooldown_seconds:
            self._last_trigger_at = now
            self.reset()
            return WakeDetection(
                model_name=best_name,
                score=score_val,
                timestamp=now,
            )
        return None
