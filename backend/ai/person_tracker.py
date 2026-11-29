from math import isfinite
from threading import Lock

import numpy as np

from backend.ai.contracts import BoundingBox, TrackedPerson
from backend.app.config import (
    PERSON_DETECTION_THRESHOLD,
    WEAPON_DETECTION_THRESHOLD,
    YOLO_MODEL_PATH,
)

WEAPON_LABELS = frozenset(
    {
        "knife",
        "scissors",
        "dagger",
        "machete",
        "sword",
        "gun",
        "pistol",
        "rifle",
        "firearm",
        "handgun",
    }
)


class YoloByteTracker:
    """Lazy YOLO person detector with per-instance ByteTrack state."""

    def __init__(
        self,
        *,
        model_path: str = YOLO_MODEL_PATH,
        confidence: float = PERSON_DETECTION_THRESHOLD,
        device: str | None = None,
    ) -> None:
        self.model_path = model_path
        self.confidence = confidence
        self.device = str(device).strip() if device is not None else None
        if self.device == "":
            raise ValueError("YOLO device cannot be empty")
        self._model = None
        self._object_model = None
        self._load_lock = Lock()
        self._object_inference_lock = Lock()
        self._live_image_size: int | None = None
        self._live_half: bool | None = None
        self._live_precision_kwargs: dict[str, int | bool] = {}

    def configure_live_inference(
        self,
        *,
        image_size: int,
        half: bool = True,
    ) -> None:
        """Apply a smaller, CUDA-aware inference profile to live webcam tracking."""
        if image_size <= 0:
            raise ValueError("YOLO live image size must be positive")
        self._live_image_size = int(image_size)
        use_half = bool(half)
        if self.device is not None:
            requested_device = self.device.lower()
            is_cuda_device = (
                requested_device == "auto"
                or requested_device.startswith("cuda")
                or all(part.strip().isdigit() for part in requested_device.split(","))
            )
            use_half = use_half and is_cuda_device
        if use_half:
            try:
                import torch
            except ImportError:
                use_half = False
            else:
                use_half = bool(torch.cuda.is_available())
        self._live_half = use_half
        self._live_precision_kwargs = self._resolve_live_precision_options(use_half)

    @staticmethod
    def _resolve_live_precision_options(use_half: bool) -> dict[str, int | bool]:
        try:
            from ultralytics.cfg import DEFAULT_CFG_DICT
        except ImportError:
            return {"half": use_half}
        if "quantize" in DEFAULT_CFG_DICT:
            return {"quantize": 16 if use_half else 32}
        return {"half": use_half}

    def _get_model(self):
        with self._load_lock:
            if self._model is None:
                try:
                    from ultralytics import YOLO
                except ImportError as exc:
                    raise RuntimeError(
                        "Ultralytics is required for YOLOv8 + ByteTrack analysis. "
                        "Install backend/requirements.txt before running real analysis."
                    ) from exc
                self._model = YOLO(self.model_path)
            return self._model

    def _get_object_model(self):
        with self._load_lock:
            if self._object_model is None:
                try:
                    from ultralytics import YOLO
                except ImportError as exc:
                    raise RuntimeError(
                        "Ultralytics is required for security-object analysis."
                    ) from exc
                self._object_model = YOLO(self.model_path)
            return self._object_model

    def get_object_class_names(self) -> list[str]:
        """Return the actual label vocabulary of the configured YOLO weights."""
        names = self._get_object_model().names
        if isinstance(names, dict):
            return [str(names[key]) for key in sorted(names)]
        if isinstance(names, (list, tuple)):
            return [str(name) for name in names]
        raise RuntimeError("YOLO object model did not expose a class-name mapping")

    @staticmethod
    def _person_class_ids(names) -> list[int]:
        if isinstance(names, dict):
            items = names.items()
        elif isinstance(names, (list, tuple)):
            items = enumerate(names)
        else:
            raise TypeError("YOLO person model did not expose a class-name mapping")
        person_ids = [
            int(class_id)
            for class_id, name in items
            if str(name).strip().lower() == "person"
        ]
        if len(person_ids) != 1:
            raise RuntimeError("YOLO tracking model must expose exactly one 'person' class")
        return person_ids

    @staticmethod
    def _class_name(names, class_id: int) -> str:
        if isinstance(names, dict):
            return str(names.get(class_id, class_id))
        if isinstance(names, (list, tuple)) and 0 <= class_id < len(names):
            return str(names[class_id])
        return str(class_id)

    def track_frame(self, frame_bgr: np.ndarray) -> list[TrackedPerson]:
        if frame_bgr is None or frame_bgr.size == 0:
            return []

        model = self._get_model()
        person_ids = self._person_class_ids(model.names)

        inference_options = {}
        if self._live_image_size is not None:
            inference_options["imgsz"] = self._live_image_size
        if self.device is not None:
            inference_options["device"] = self.device
        inference_options.update(self._live_precision_kwargs)

        results = model.track(
            source=frame_bgr,
            persist=True,
            tracker="bytetrack.yaml",
            classes=person_ids,
            conf=self.confidence,
            verbose=False,
            **inference_options,
        )
        if not results:
            return []

        boxes = results[0].boxes
        if boxes is None or len(boxes) == 0 or boxes.id is None:
            return []

        coordinates = boxes.xyxy.cpu().numpy().astype(int)
        track_ids = boxes.id.cpu().numpy().astype(int)
        confidences = boxes.conf.cpu().numpy()
        return [
            TrackedPerson(
                track_id=int(track_id),
                bounding_box=BoundingBox(
                    x1=int(box[0]),
                    y1=int(box[1]),
                    x2=int(box[2]),
                    y2=int(box[3]),
                ),
                confidence=float(confidence),
            )
            for box, track_id, confidence in zip(
                coordinates,
                track_ids,
                confidences,
            )
        ]

    def detect_persons(
        self,
        frame_bgr: np.ndarray,
        *,
        confidence: float | None = None,
    ) -> list[dict]:
        """Return raw person detections without invoking ByteTrack or requiring IDs.

        The non-tracking YOLO instance is independent from ``_model`` so this
        inference cannot reset or mutate ByteTrack's persistent predictor state.
        """
        if frame_bgr is None or not isinstance(frame_bgr, np.ndarray) or frame_bgr.size == 0:
            return []
        threshold = self.confidence if confidence is None else float(confidence)
        if not isfinite(threshold) or not 0.0 <= threshold <= 1.0:
            raise ValueError("Person detection confidence must be in [0,1]")

        model = self._get_object_model()
        person_ids = self._person_class_ids(model.names)
        inference_options = {}
        if self._live_image_size is not None:
            inference_options["imgsz"] = self._live_image_size
        if self.device is not None:
            inference_options["device"] = self.device
        inference_options.update(self._live_precision_kwargs)
        with self._object_inference_lock:
            results = model.predict(
                source=frame_bgr,
                classes=person_ids,
                conf=threshold,
                verbose=False,
                **inference_options,
            )
        if not results or results[0].boxes is None:
            return []

        height, width = frame_bgr.shape[:2]
        detections: list[dict] = []
        for box in results[0].boxes:
            class_id = int(box.cls.item())
            if class_id not in person_ids:
                continue
            score = float(box.conf.item())
            if not isfinite(score) or not threshold <= score <= 1.0:
                continue
            coordinates = np.asarray(box.xyxy[0].cpu().numpy(), dtype=np.float64)
            if coordinates.shape != (4,) or not np.isfinite(coordinates).all():
                continue
            x1, y1 = (int(value) for value in np.floor(coordinates[:2]))
            x2, y2 = (int(value) for value in np.ceil(coordinates[2:]))
            x1, x2 = max(0, x1), min(width, x2)
            y1, y2 = max(0, y1), min(height, y2)
            if x2 <= x1 or y2 <= y1:
                continue
            detections.append(
                {
                    "label": "person",
                    "confidence": score,
                    "x1": x1,
                    "y1": y1,
                    "x2": x2,
                    "y2": y2,
                }
            )
        return detections

    def detect_objects(
        self,
        frame_bgr: np.ndarray,
        *,
        confidence: float = 0.30,
        weapon_confidence: float = WEAPON_DETECTION_THRESHOLD,
    ) -> list[dict]:
        """Run all-class detection with a lower confidence floor only for weapons."""
        if frame_bgr is None or frame_bgr.size == 0:
            return []
        confidence = float(confidence)
        weapon_confidence = float(weapon_confidence)
        if not isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            raise ValueError("Object detection confidence must be in [0,1]")
        if not isfinite(weapon_confidence) or not 0.0 <= weapon_confidence <= 1.0:
            raise ValueError("Weapon confidence must be in [0,1]")

        inference_options = {}
        if self._live_image_size is not None:
            inference_options["imgsz"] = self._live_image_size
        if self.device is not None:
            inference_options["device"] = self.device
        inference_options.update(self._live_precision_kwargs)

        model = self._get_object_model()
        with self._object_inference_lock:
            results = model.predict(
                source=frame_bgr,
                conf=min(confidence, weapon_confidence),
                verbose=False,
                **inference_options,
            )
        if not results or results[0].boxes is None:
            return []

        result = results[0]
        detections: list[dict] = []
        for box in result.boxes:
            class_id = int(box.cls.item())
            label = self._class_name(result.names, class_id).strip().lower()
            score = float(box.conf.item())
            threshold = weapon_confidence if label in WEAPON_LABELS else confidence
            if not isfinite(score) or not threshold <= score <= 1.0:
                continue
            coordinates = box.xyxy[0].cpu().numpy().astype(int)
            detections.append(
                {
                    "label": label,
                    "confidence": score,
                    "x1": int(coordinates[0]),
                    "y1": int(coordinates[1]),
                    "x2": int(coordinates[2]),
                    "y2": int(coordinates[3]),
                }
            )
        return detections

    def reset(self) -> None:
        if self._model is not None:
            self._model.predictor = None
