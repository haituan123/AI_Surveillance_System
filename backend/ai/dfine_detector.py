"""Inference adapter for the Track-A V2.2 D-FINE-S checkpoint."""

from __future__ import annotations

import importlib
import logging
import math
import sys
from pathlib import Path
from threading import Lock
from types import ModuleType

import numpy as np
from PIL import Image

CLASSES = (
    "person",
    "fire",
    "smoke",
    "gun",
    "knife",
    "backpack",
    "handbag",
    "suitcase",
    "phone",
    "laptop",
    "motorcycle",
    "bicycle",
)
SIZE = 640
MAX_DETECTIONS = 100
MODEL_NAME = "dfine-s"
MODEL_VERSION = "track-a-v22"
_UPSTREAM_NAMESPACE = "_backend_dfine_upstream"
logger = logging.getLogger(__name__)


def preprocess(frame: np.ndarray) -> tuple[np.ndarray, tuple[int, int, int, int, int, int]]:
    """Mirror Track-A D-FINE preprocessing: RGB, centered 640 letterbox, /255 only."""
    if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3:
        raise ValueError("Expected a BGR image with shape [height, width, 3]")
    height, width = frame.shape[:2]
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be positive")

    scale = min(SIZE / width, SIZE / height)
    resized_width = min(SIZE, max(1, round(width * scale)))
    resized_height = min(SIZE, max(1, round(height * scale)))
    pad_left = (SIZE - resized_width) // 2
    pad_top = (SIZE - resized_height) // 2

    rgb = np.ascontiguousarray(frame[:, :, ::-1])
    resized = Image.fromarray(rgb).resize(
        (resized_width, resized_height),
        resample=Image.Resampling.BILINEAR,
    )
    canvas = Image.new("RGB", (SIZE, SIZE), (114, 114, 114))
    canvas.paste(resized, (pad_left, pad_top))
    image = np.asarray(canvas, dtype=np.float32).copy() / 255.0
    image = np.ascontiguousarray(image.transpose(2, 0, 1))
    geometry = (width, height, resized_width, resized_height, pad_left, pad_top)
    return image, geometry


def decode(
    predictions: dict,
    geometry: tuple[int, int, int, int, int, int],
    confidence: float,
    *,
    class_confidences: dict[str, float] | None = None,
) -> list[dict]:
    """Filter the 12 canonical labels and map 640-letterbox xyxy to source pixels."""
    confidence = float(confidence)
    if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
        raise ValueError("D-FINE confidence must be in [0,1]")
    if len(geometry) != 6:
        raise ValueError("D-FINE geometry must contain six values")
    width, height, resized_width, resized_height, pad_left, pad_top = geometry
    if (
        min(width, height, resized_width, resized_height) <= 0
        or min(pad_left, pad_top) < 0
        or pad_left + resized_width > SIZE
        or pad_top + resized_height > SIZE
    ):
        raise ValueError("Invalid D-FINE letterbox geometry")
    thresholds = {}
    for class_name, value in (class_confidences or {}).items():
        if class_name not in CLASSES:
            raise ValueError(f"Unknown D-FINE class confidence override: {class_name}")
        threshold = float(value)
        if not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
            raise ValueError(f"Invalid D-FINE confidence for class {class_name}")
        thresholds[class_name] = threshold

    labels = np.asarray(predictions["labels"]).reshape(-1)
    scores = np.asarray(predictions["scores"], dtype=np.float32).reshape(-1)
    boxes = np.asarray(predictions["boxes"], dtype=np.float32).reshape(-1, 4)
    if not (len(labels) == len(scores) == len(boxes)):
        raise ValueError("D-FINE postprocessor returned mismatched prediction lengths")

    offset = np.asarray((pad_left, pad_top, pad_left, pad_top), dtype=np.float32)
    scale = np.asarray(
        (resized_width, resized_height, resized_width, resized_height),
        dtype=np.float32,
    )
    source_scale = np.asarray((width, height, width, height), dtype=np.float32)
    rows: list[dict] = []
    for label_value, score_value, box in zip(labels, scores, boxes):
        try:
            raw_label = float(label_value)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(raw_label) or not raw_label.is_integer():
            continue
        label = int(raw_label)
        score = float(score_value)
        if not 0 <= label < len(CLASSES):
            continue
        class_name = CLASSES[label]
        if (
            not math.isfinite(score)
            or not 0.0 <= score <= 1.0
            or score < thresholds.get(class_name, confidence)
            or not np.isfinite(box).all()
        ):
            continue

        coords = np.clip((box - offset) / scale, 0.0, 1.0) * source_scale
        x1, y1 = (int(value) for value in np.floor(coords[:2]))
        x2, y2 = (int(value) for value in np.ceil(coords[2:]))
        if x2 <= x1 or y2 <= y1:
            continue
        rows.append(
            {
                "label": class_name,
                "confidence": score,
                "x1": x1,
                "y1": y1,
                "x2": x2,
                "y2": y2,
                "model_name": MODEL_NAME,
                "model_version": MODEL_VERSION,
            }
        )
    rows.sort(
        key=lambda row: (
            -row["confidence"],
            CLASSES.index(row["label"]),
            row["x1"],
            row["y1"],
            row["x2"],
            row["y2"],
        )
    )
    return rows[:MAX_DETECTIONS]


def annotate_detections(
    frame: np.ndarray,
    detections: list[dict],
    *,
    copy_frame: bool = True,
) -> np.ndarray:
    import cv2

    annotated = frame.copy() if copy_frame else frame
    for detection in detections:
        x1, y1, x2, y2 = (
            detection[key] for key in ("x1", "y1", "x2", "y2")
        )
        color = (
            (0, 80, 255)
            if detection["label"] in {"fire", "smoke", "gun", "knife"}
            else (255, 190, 0)
        )
        cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 1)
        track_suffix = (
            f' #{detection["track_id"]}'
            if detection.get("track_id") is not None
            else ""
        )
        cv2.putText(
            annotated,
            f'D-FINE {detection["label"]}{track_suffix} {detection["confidence"]:.2f}',
            (x1, max(15, y1 + 15)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            color,
            1,
        )
    return annotated


def _load_dfine_modules(source_root: Path):
    """Load only D-FINE's core/model registries, not training/evaluation datasets."""
    source_root = source_root.resolve()
    source_dir = source_root / "src"
    if not (source_dir / "core" / "yaml_config.py").is_file():
        raise FileNotFoundError(f"D-FINE source is incomplete: {source_root}")

    existing = sys.modules.get(_UPSTREAM_NAMESPACE)
    if existing is None:
        package = ModuleType(_UPSTREAM_NAMESPACE)
        package.__path__ = [str(source_dir)]
        package.__package__ = _UPSTREAM_NAMESPACE
        sys.modules[_UPSTREAM_NAMESPACE] = package
    else:
        loaded_paths = {
            Path(path).resolve()
            for path in getattr(existing, "__path__", ())
        }
        if source_dir.resolve() not in loaded_paths:
            raise RuntimeError(
                "A different D-FINE source tree is already loaded in this process"
            )

    try:
        importlib.import_module(f"{_UPSTREAM_NAMESPACE}.core")
        importlib.import_module(f"{_UPSTREAM_NAMESPACE}.nn")
        importlib.import_module(f"{_UPSTREAM_NAMESPACE}.zoo")
    except BaseException:
        for name in tuple(sys.modules):
            if name == _UPSTREAM_NAMESPACE or name.startswith(_UPSTREAM_NAMESPACE + "."):
                del sys.modules[name]
        raise
    return importlib.import_module(f"{_UPSTREAM_NAMESPACE}.core").YAMLConfig


class DFINEDetector:
    """Lazy FP32 inference for the selected Track-A D-FINE-S EMA checkpoint."""

    classes = CLASSES

    def __init__(
        self,
        model_path: str | Path,
        *,
        source_root: str | Path,
        device: str = "auto",
        confidence: float = 0.25,
        weapon_confidence: float = 0.15,
    ) -> None:
        self.model_path = Path(model_path)
        self.source_root = Path(source_root)
        self.device = str(device).strip() or "auto"
        self.confidence = float(confidence)
        self.weapon_confidence = float(weapon_confidence)
        if not math.isfinite(self.confidence) or not 0.0 <= self.confidence <= 1.0:
            raise ValueError("D-FINE confidence must be in [0,1]")
        if not math.isfinite(self.weapon_confidence) or not 0.0 <= self.weapon_confidence <= 1.0:
            raise ValueError("D-FINE weapon confidence must be in [0,1]")
        self._model = None
        self._postprocessor = None
        self._device = None
        self._lock = Lock()

    def _resolve_device(self, torch):
        if self.device == "auto":
            return torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
        device = torch.device(self.device)
        if device.type == "cuda" and not torch.cuda.is_available():
            raise RuntimeError(
                f"D-FINE was configured for {device}, but CUDA is unavailable"
            )
        return device

    def _load(self) -> None:
        import torch

        config_path = self.source_root / "configs" / "dfine" / "dfine_hgnetv2_s_coco.yml"
        if not self.model_path.is_file():
            raise RuntimeError(f"D-FINE checkpoint missing: {self.model_path}")
        if not config_path.is_file():
            raise RuntimeError(f"D-FINE model config missing: {config_path}")

        checkpoint = torch.load(
            self.model_path,
            map_location="cpu",
            weights_only=True,
        )
        selected_state = (
            checkpoint.get("selected_model")
            if isinstance(checkpoint, dict)
            else None
        )
        if (
            not isinstance(checkpoint, dict)
            or checkpoint.get("candidate") != "dfine_s"
            or not str(checkpoint.get("run_id", "")).startswith(
                "common_640_v22__dfine_s__seed_"
            )
            or not isinstance(selected_state, dict)
        ):
            raise ValueError("Expected a Track-A D-FINE-S selected EMA checkpoint")
        if not selected_state or not all(torch.is_tensor(value) for value in selected_state.values()):
            raise ValueError("D-FINE selected_model must contain only state-dict tensors")

        device = self._resolve_device(torch)
        yaml_config = _load_dfine_modules(self.source_root)
        config = yaml_config(
            str(config_path),
            num_classes=len(CLASSES),
            remap_mscoco_category=False,
            HGNetv2={"pretrained": False},
        )
        if config.yaml_cfg.get("num_classes") != len(CLASSES):
            raise RuntimeError("D-FINE config does not define the canonical 12 classes")
        if config.yaml_cfg.get("eval_spatial_size") != [SIZE, SIZE]:
            raise RuntimeError("D-FINE config must use the trained 640x640 evaluation size")

        model = config.model.to(device).eval()
        model.load_state_dict(selected_state, strict=True)
        postprocessor = config.postprocessor.to(device).eval()
        if (
            postprocessor.num_classes != len(CLASSES)
            or postprocessor.remap_mscoco_category
        ):
            raise RuntimeError("D-FINE postprocessor must preserve canonical class IDs 0-11")

        self._device = device
        self._model = model
        self._postprocessor = postprocessor
        logger.info(
            "Loaded D-FINE-S checkpoint=%s device=%s classes=%d version=%s",
            self.model_path,
            device,
            len(CLASSES),
            MODEL_VERSION,
        )

    def detect_objects(
        self,
        frame: np.ndarray,
        *,
        confidence: float | None = None,
        class_confidences: dict[str, float] | None = None,
    ) -> list[dict]:
        if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
            return []
        threshold = self.confidence if confidence is None else float(confidence)
        if not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
            raise ValueError("D-FINE confidence must be in [0,1]")
        image, geometry = preprocess(frame)

        import torch

        with self._lock, torch.inference_mode():
            if self._model is None:
                self._load()
            tensor = torch.from_numpy(image).unsqueeze(0).to(self._device)
            outputs = self._model(tensor)
            if outputs["pred_logits"].shape[-1] != len(CLASSES):
                raise RuntimeError("Expected D-FINE logits for exactly 12 canonical classes")
            target_sizes = tensor.new_full((1, 2), SIZE)
            prediction = self._postprocessor(outputs, target_sizes)[0]
            prediction = {
                key: prediction[key].detach().cpu().numpy()
                for key in ("labels", "scores", "boxes")
            }
        overrides = (
            {"gun": self.weapon_confidence, "knife": self.weapon_confidence}
            if class_confidences is None
            else class_confidences
        )
        return decode(
            prediction,
            geometry,
            threshold,
            class_confidences=overrides,
        )
