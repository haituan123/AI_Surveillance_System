from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from threading import Lock

import cv2
import numpy as np
from PIL import Image, ImageOps

from backend.ai.face_detector import FaceBox
from backend.app.config import (
    EMBEDDINGS_DIR,
    FACE_DETECTION_THRESHOLD,
    INSIGHTFACE_DET_SIZE,
    INSIGHTFACE_MODEL_NAME,
    INSIGHTFACE_ROOT,
    MIN_DETECTED_FACE_SIZE,
    SFACE_MODEL_PATH,
    serialize_storage_path,
)


class EmbeddingExtractionError(ValueError):
    pass


@dataclass(frozen=True)
class SingleFaceEmbedding:
    face_box: FaceBox
    embedding: np.ndarray


class InsightFaceEmbeddingManager:
    """Detects faces with InsightFace and extracts L2-normalized SFace embeddings (128-dim)."""

    _app = None
    _sface = None
    _lock = Lock()

    def extract_embedding(self, image_content: bytes, filename: str) -> np.ndarray:
        return self.extract_single_face_embedding(image_content, filename).embedding

    def extract_single_face_embedding(
        self,
        image_content: bytes,
        filename: str,
    ) -> SingleFaceEmbedding:
        app = self._get_app()
        image = self._decode_image(image_content, filename)
        faces = app.get(image)

        if len(faces) == 0:
            raise EmbeddingExtractionError(
                f"Embedding model could not detect a face: {filename}"
            )
        if len(faces) > 1:
            raise EmbeddingExtractionError(
                f"Embedding model detected multiple faces: {filename}"
            )

        embedding = self._extract_sface_feature(image, faces[0])
        if embedding.size == 0:
            raise EmbeddingExtractionError(
                f"SFace model returned an empty vector: {filename}"
            )
        face_box = self._face_box_from_embedding_face(faces[0], filename)
        return SingleFaceEmbedding(face_box=face_box, embedding=embedding)

    def save_embedding(self, embedding: np.ndarray, target_path: Path) -> str:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        np.save(target_path, embedding)
        return serialize_storage_path(target_path)

    def extract_best_embedding_from_bgr(
        self,
        image_bgr: np.ndarray,
        *,
        padding_ratio: float = 0.0,
    ) -> tuple[np.ndarray | None, float | None]:
        if image_bgr is None or image_bgr.size == 0:
            return None, None

        image = image_bgr
        if padding_ratio > 0:
            height, width = image.shape[:2]
            pad_y = int(height * padding_ratio)
            pad_x = int(width * padding_ratio)
            image = cv2.copyMakeBorder(
                image,
                pad_y,
                pad_y,
                pad_x,
                pad_x,
                cv2.BORDER_REFLECT,
            )

        faces = self._get_app().get(image)
        if not faces:
            return None, None

        best_face = max(faces, key=lambda face: float(face.det_score))
        embedding = self._extract_sface_feature(image, best_face)
        if embedding.size == 0:
            return None, float(best_face.det_score)
        return embedding, float(best_face.det_score)

    @classmethod
    def _extract_sface_feature(cls, image_bgr: np.ndarray, face) -> np.ndarray:
        sface = cls._get_sface()
        bbox = np.asarray(face.bbox, dtype=np.float32)
        h, w = image_bgr.shape[:2]
        x1 = max(0, int(bbox[0]))
        y1 = max(0, int(bbox[1]))
        x2 = min(w, int(bbox[2]))
        y2 = min(h, int(bbox[3]))

        kps = getattr(face, "kps", None)
        if kps is not None and np.asarray(kps).shape == (5, 2):
            pts = np.asarray(kps, dtype=np.float32).reshape(-1)
            face_info = np.concatenate(
                [
                    np.array([x1, y1, max(1.0, x2 - x1), max(1.0, y2 - y1)], dtype=np.float32),
                    pts,
                    np.array([float(getattr(face, "det_score", 1.0))], dtype=np.float32),
                ]
            ).reshape(1, -1)
            aligned = sface.alignCrop(image_bgr, face_info[0])
        else:
            crop = image_bgr[y1:y2, x1:x2]
            if crop.size == 0:
                return np.empty(0, dtype=np.float32)
            aligned = cv2.resize(crop, (112, 112))

        feat = sface.feature(aligned).reshape(-1).astype(np.float32)
        norm = float(np.linalg.norm(feat))
        if norm <= 1e-10:
            return np.empty(0, dtype=np.float32)
        return feat / norm

    @classmethod
    def _get_sface(cls):
        with cls._lock:
            if cls._sface is None:
                if not SFACE_MODEL_PATH.is_file():
                    raise RuntimeError(
                        f"SFace model not found at {SFACE_MODEL_PATH}. "
                        "Download face_recognition_sface_2021dec.onnx from OpenCV Zoo."
                    )
                cls._sface = cv2.FaceRecognizerSF.create(str(SFACE_MODEL_PATH), "")
            return cls._sface

    @classmethod
    def _get_app(cls):
        with cls._lock:
            if cls._app is None:
                from insightface.app import FaceAnalysis

                INSIGHTFACE_ROOT.mkdir(parents=True, exist_ok=True)
                app = FaceAnalysis(
                    name=INSIGHTFACE_MODEL_NAME,
                    root=str(INSIGHTFACE_ROOT),
                    providers=["CPUExecutionProvider"],
                )
                app.prepare(
                    ctx_id=-1,
                    det_size=INSIGHTFACE_DET_SIZE,
                    det_thresh=FACE_DETECTION_THRESHOLD,
                )
                cls._app = app
            return cls._app

    @staticmethod
    def _decode_image(image_content: bytes, filename: str) -> np.ndarray:
        try:
            with Image.open(BytesIO(image_content)) as source:
                image = ImageOps.exif_transpose(source).convert("RGB")
        except OSError as exc:
            raise EmbeddingExtractionError(f"Unreadable face crop: {filename}") from exc

        rgb_array = np.asarray(image)
        return cv2.cvtColor(rgb_array, cv2.COLOR_RGB2BGR)

    @staticmethod
    def _face_box_from_embedding_face(face, filename: str) -> FaceBox:
        bbox = np.asarray(face.bbox, dtype=np.float32)
        if bbox.size < 4:
            raise EmbeddingExtractionError(
                f"Embedding model returned an invalid face box: {filename}"
            )

        x1, y1, x2, y2 = bbox[:4]
        width = int(round(float(x2 - x1)))
        height = int(round(float(y2 - y1)))
        if width < MIN_DETECTED_FACE_SIZE or height < MIN_DETECTED_FACE_SIZE:
            raise EmbeddingExtractionError(f"Detected face is too small: {filename}")

        return FaceBox(
            x=max(int(round(float(x1))), 0),
            y=max(int(round(float(y1))), 0),
            width=width,
            height=height,
        )
