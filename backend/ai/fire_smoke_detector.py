from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any

import numpy as np

from backend.ai.contracts import BoundingBox
from backend.ai.threat_detector import ThreatEvent
from backend.app.config import (
    FIRE_SMOKE_CONFIDENCE,
    FIRE_SMOKE_MODEL_PATH,
    HAZARD_DEVICE,
)
from backend.app.models import ThreatType


_LABEL_ALIASES = {
    "fire": "fire",
    "flame": "fire",
    "flames": "fire",
    "smoke": "smoke",
}


def _threat_type(label: str) -> ThreatType:
    return ThreatType.FIRE if label == "fire" else ThreatType.SMOKE


class FireSmokeDetector:
    """Lazy, independent YOLO detector for fire/smoke only."""

    def __init__(
        self,
        *,
        model_path: str = FIRE_SMOKE_MODEL_PATH,
        confidence: float = FIRE_SMOKE_CONFIDENCE,
        device: str = HAZARD_DEVICE,
        model_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.model_path = str(model_path)
        self.confidence = float(confidence)
        self.device = device
        self.model_factory = model_factory
        self._model = None
        self._load_lock = Lock()

    @property
    def model_version(self) -> str:
        return Path(self.model_path).stem or "fire-smoke"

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
            if self.model_factory is not None:
                self._model = self.model_factory(self.model_path)
                return self._model
            path = Path(self.model_path)
            if not path.is_file():
                raise RuntimeError(
                    f"Fire/smoke model is missing: {path}. "
                    "Train/export a model and configure FIRE_SMOKE_MODEL_PATH."
                )
            try:
                from ultralytics import YOLO
            except ImportError as exc:
                raise RuntimeError(
                    "Ultralytics is required for fire/smoke detection."
                ) from exc
            self._model = YOLO(str(path))
            return self._model

    def predict(self, frame_bgr: np.ndarray) -> list[ThreatEvent]:
        if frame_bgr is None or frame_bgr.size == 0:
            return []
        result_list = self._get_model().predict(
            source=frame_bgr,
            conf=self.confidence,
            device=self._resolve_device(),
            verbose=False,
        )
        if not result_list:
            return []
        result = result_list[0]
        if result.boxes is None:
            return []

        events: list[ThreatEvent] = []
        for box in result.boxes:
            class_id = int(box.cls.item())
            raw_label = str(result.names.get(class_id, class_id)).strip().lower()
            label = _LABEL_ALIASES.get(raw_label)
            if label is None:
                continue
            confidence = float(box.conf.item())
            if confidence < self.confidence:
                continue
            coords = box.xyxy[0].detach().cpu().numpy().astype(int)
            bbox = BoundingBox(
                x1=int(coords[0]),
                y1=int(coords[1]),
                x2=int(coords[2]),
                y2=int(coords[3]),
            )
            events.append(
                ThreatEvent(
                    threat_type=_threat_type(label),
                    confidence=confidence,
                    description_en=(
                        "Fire detected by trained fire/smoke model"
                        if label == "fire"
                        else "Smoke detected by trained fire/smoke model"
                    ),
                    bounding_box=bbox,
                    detected_label=label,
                    model_name="ultralytics-yolo",
                    model_version=self.model_version,
                    metadata={"raw_label": raw_label},
                )
            )
        return events
