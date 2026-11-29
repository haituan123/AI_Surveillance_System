from collections import deque
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any

import cv2
import numpy as np

from backend.ai.threat_detector import ThreatEvent
from backend.app.config import (
    EXPLOSION_ANALYSIS_FPS,
    EXPLOSION_CLIP_FRAMES,
    EXPLOSION_CONFIDENCE,
    EXPLOSION_MODEL_PATH,
    EXPLOSION_STRIDE_SECONDS,
    EXPLOSION_WINDOW_SECONDS,
    HAZARD_DEVICE,
)
from backend.app.models import ThreatType


class ExplosionVerifier:
    """Sliding-window temporal explosion classifier using exported TorchScript."""

    def __init__(
        self,
        *,
        model_path: str = EXPLOSION_MODEL_PATH,
        confidence: float = EXPLOSION_CONFIDENCE,
        analysis_fps: float = EXPLOSION_ANALYSIS_FPS,
        clip_frames: int = EXPLOSION_CLIP_FRAMES,
        window_seconds: float = EXPLOSION_WINDOW_SECONDS,
        stride_seconds: float = EXPLOSION_STRIDE_SECONDS,
        device: str = HAZARD_DEVICE,
        model_factory: Callable[[str, str], Any] | None = None,
    ) -> None:
        self.model_path = str(model_path)
        self.confidence = float(confidence)
        self.analysis_fps = max(float(analysis_fps), 0.1)
        self.clip_frames = max(2, int(clip_frames))
        self.window_seconds = max(float(window_seconds), 0.25)
        self.stride_seconds = max(float(stride_seconds), 0.05)
        self.device = device
        self.model_factory = model_factory
        self._model = None
        self._load_lock = Lock()
        self._frames: deque[tuple[float, np.ndarray]] = deque()
        self._last_sample_at: float | None = None
        self._last_inference_at: float | None = None

    @property
    def model_version(self) -> str:
        return Path(self.model_path).stem or "explosion"

    @property
    def required_frames(self) -> int:
        return self.clip_frames

    def _resolve_device(self) -> str:
        if self.device != "auto":
            return self.device
        try:
            import torch

            return "cuda:0" if torch.cuda.is_available() else "cpu"
        except ImportError:
            return "cpu"

    def _get_model(self):
        with self._load_lock:
            if self._model is not None:
                return self._model
            device = self._resolve_device()
            if self.model_factory is not None:
                self._model = self.model_factory(self.model_path, device)
                return self._model
            path = Path(self.model_path)
            if not path.is_file():
                raise RuntimeError(
                    f"Explosion model is missing: {path}. "
                    "Train/export a TorchScript model and configure EXPLOSION_MODEL_PATH."
                )
            try:
                import torch
            except ImportError as exc:
                raise RuntimeError(
                    "PyTorch is required for explosion verification."
                ) from exc
            self._model = torch.jit.load(str(path), map_location=device)
            self._model.eval()
            return self._model

    def push_frame(
        self,
        frame_bgr: np.ndarray,
        timestamp_seconds: float,
    ) -> ThreatEvent | None:
        if frame_bgr is None or frame_bgr.size == 0:
            return None
        sample_period = 1.0 / self.analysis_fps
        # Real video cadence rarely lands exactly on the requested sampling
        # period (25 FPS / 3 ~= 8.33 FPS). Allow small timing drift instead of
        # accidentally discarding every other already-sampled frame.
        minimum_sample_gap = sample_period * 0.90
        if (
            self._last_sample_at is not None
            and timestamp_seconds - self._last_sample_at < minimum_sample_gap
        ):
            return None
        self._last_sample_at = float(timestamp_seconds)
        self._frames.append((float(timestamp_seconds), frame_bgr.copy()))
        while len(self._frames) > self.required_frames:
            self._frames.popleft()
        if len(self._frames) < self.required_frames:
            return None
        target_span = min(
            self.window_seconds,
            (self.required_frames - 1) / self.analysis_fps,
        )
        actual_span = self._frames[-1][0] - self._frames[0][0]
        if actual_span < target_span * 0.90:
            return None
        if (
            self._last_inference_at is not None
            and timestamp_seconds - self._last_inference_at < self.stride_seconds
        ):
            return None
        self._last_inference_at = float(timestamp_seconds)
        score = self._predict_probability([frame for _, frame in self._frames])
        if score < self.confidence:
            return None
        return ThreatEvent(
            threat_type=ThreatType.EXPLOSION,
            confidence=score,
            description_en="Explosion verified by temporal video model",
            bounding_box=None,
            detected_label="explosion",
            model_name="temporal-video-classifier",
            model_version=self.model_version,
            metadata={
                "window_start": self._frames[0][0],
                "window_end": self._frames[-1][0],
                "window_frames": len(self._frames),
            },
        )

    def _predict_probability(self, frames: list[np.ndarray]) -> float:
        import torch

        prepared = []
        for frame in frames:
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            resized = cv2.resize(rgb, (224, 224), interpolation=cv2.INTER_LINEAR)
            tensor = torch.from_numpy(resized).float().div_(255.0)
            prepared.append(tensor)
        clip = torch.stack(prepared, dim=0)
        mean = torch.tensor([0.45, 0.45, 0.45])
        std = torch.tensor([0.225, 0.225, 0.225])
        clip = (clip - mean) / std
        clip = clip.permute(3, 0, 1, 2).unsqueeze(0)
        device = self._resolve_device()
        clip = clip.to(device)
        model = self._get_model()
        with torch.no_grad():
            output = model(clip)
        if isinstance(output, (tuple, list)):
            output = output[0]
        if getattr(output, "ndim", 0) == 0 or output.numel() == 1:
            return float(torch.sigmoid(output.reshape(-1)[0]).item())
        probabilities = torch.softmax(output, dim=-1)
        return float(probabilities.reshape(-1, probabilities.shape[-1])[0, 1].item())

    def reset(self) -> None:
        self._frames.clear()
        self._last_sample_at = None
        self._last_inference_at = None
