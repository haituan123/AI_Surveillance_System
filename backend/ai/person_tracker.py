from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock

import numpy as np

from backend.ai.contracts import BoundingBox, TrackedPerson
from backend.app.config import (
    PERSON_DETECTION_THRESHOLD,
    WEAPON_YOLO_MODEL_PATH,
    YOLO_MODEL_PATH,
)


class YoloByteTracker:
    """Lazy YOLO person detector with per-instance ByteTrack state."""

    def __init__(
        self,
        *,
        model_path: str = YOLO_MODEL_PATH,
        weapon_model_path: str = WEAPON_YOLO_MODEL_PATH,
        confidence: float = PERSON_DETECTION_THRESHOLD,
    ) -> None:
        self.model_path = model_path
        self.weapon_model_path = weapon_model_path
        self.confidence = confidence
        self._model = None
        self._object_model = None
        self._weapon_model = None
        self._weapon_checked = False
        self._load_lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=2)
        self._device = self._resolve_device()

    @staticmethod
    def _resolve_device() -> str:
        try:
            import torch
            return "0" if torch.cuda.is_available() else "cpu"
        except Exception:
            return "cpu"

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
        # Share the same YOLO model instance to avoid double RAM/VRAM usage.
        return self._get_model()

    def _get_weapon_model(self):
        with self._load_lock:
            if not self._weapon_checked:
                self._weapon_checked = True
                if self.weapon_model_path and Path(self.weapon_model_path).is_file():
                    try:
                        from ultralytics import YOLO
                        self._weapon_model = YOLO(self.weapon_model_path)
                    except Exception:
                        self._weapon_model = None
            return self._weapon_model

    def track_frame(self, frame_bgr: np.ndarray) -> list[TrackedPerson]:
        if frame_bgr is None or frame_bgr.size == 0:
            return []

        results = self._get_model().track(
            source=frame_bgr,
            persist=True,
            tracker="bytetrack.yaml",
            classes=[0],
            conf=self.confidence,
            device=self._device,
            verbose=False,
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

    def detect_objects(
        self,
        frame_bgr: np.ndarray,
        *,
        confidence: float = 0.30,
    ) -> list[dict]:
        """Run an all-class detection pass for security-event analysis."""
        if frame_bgr is None or frame_bgr.size == 0:
            return []

        weapon_model = self._get_weapon_model()
        obj_model = self._get_object_model()

        def _run_coco():
            return obj_model.predict(
                source=frame_bgr,
                conf=confidence,
                device=self._device,
                verbose=False,
            )

        def _run_weapon():
            return weapon_model.predict(
                source=frame_bgr,
                conf=max(confidence, 0.45),
                device=self._device,
                verbose=False,
            )

        if weapon_model is not None:
            fut_coco = self._executor.submit(_run_coco)
            fut_weapon = self._executor.submit(_run_weapon)
            results = fut_coco.result()
            w_results = fut_weapon.result()
        else:
            results = _run_coco()
            w_results = None

        detections: list[dict] = []
        if results and results[0].boxes is not None:
            result = results[0]
            for box in result.boxes:
                class_id = int(box.cls.item())
                lbl = str(result.names.get(class_id, class_id))
                # Only yolov8n_weapon detects knives/guns; standard yolov8n skips knife
                if lbl.lower() == "knife":
                    continue
                coordinates = box.xyxy[0].cpu().numpy().astype(int)
                detections.append(
                    {
                        "label": lbl,
                        "confidence": float(box.conf.item()),
                        "x1": int(coordinates[0]),
                        "y1": int(coordinates[1]),
                        "x2": int(coordinates[2]),
                        "y2": int(coordinates[3]),
                    }
                )

        if w_results and w_results[0].boxes is not None:
            _weapon_labels = {
                "knife", "scissors", "gun", "pistol", "rifle",
                "handgun", "shotgun", "firearm", "weapon", "fire", "smoke",
            }
            w_res = w_results[0]
            for box in w_res.boxes:
                class_id = int(box.cls.item())
                lbl = str(w_res.names.get(class_id, class_id)).lower()
                if lbl not in _weapon_labels:
                    continue
                coordinates = box.xyxy[0].cpu().numpy().astype(int)
                detections.append(
                    {
                        "label": lbl,
                        "confidence": float(box.conf.item()),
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
