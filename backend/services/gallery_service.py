import sqlite3
from dataclasses import dataclass

import numpy as np

from backend.ai.analysis_engine import FrameAnalysisEngine
from backend.ai.dfine_detector import DFINEDetector
from backend.ai.face_recognizer import (
    InMemoryFaceGallery,
    InsightFaceTrackRecognizer,
)
from backend.ai.person_tracker import YoloByteTracker
from backend.app.config import (
    DFINE_CONFIDENCE,
    DFINE_DEVICE,
    DFINE_ENABLED,
    DFINE_MODEL_PATH,
    DFINE_SOURCE_ROOT,
    WEAPON_DETECTION_THRESHOLD,
    resolve_storage_path,
)


@dataclass(frozen=True)
class AnalysisRuntime:
    engine: FrameAnalysisEngine
    member_names: dict[int, str]
    object_detector: DFINEDetector | None = None
    object_detector_error: str | None = None


def build_analysis_runtime(connection: sqlite3.Connection) -> AnalysisRuntime:
    gallery = InMemoryFaceGallery()
    member_names = {
        int(row["id"]): str(row["name"])
        for row in connection.execute(
            "SELECT id, name FROM people ORDER BY id"
        ).fetchall()
    }

    rows = connection.execute(
        """
        SELECT person_id, embedding_path
        FROM face_embeddings
        WHERE embedding_path IS NOT NULL
        ORDER BY person_id, id
        """
    ).fetchall()
    embeddings: dict[int, list[np.ndarray]] = {}
    for row in rows:
        path = resolve_storage_path(row["embedding_path"])
        try:
            embedding = np.load(path, allow_pickle=False)
            embeddings.setdefault(int(row["person_id"]), []).append(embedding)
        except (OSError, ValueError):
            continue
    gallery.replace(embeddings)

    engine = FrameAnalysisEngine(
        person_tracker=YoloByteTracker(),
        face_recognizer=InsightFaceTrackRecognizer(gallery),
    )
    detector = None
    detector_error = None
    if DFINE_ENABLED:
        try:
            detector = DFINEDetector(
                DFINE_MODEL_PATH,
                source_root=DFINE_SOURCE_ROOT,
                device=DFINE_DEVICE,
                confidence=DFINE_CONFIDENCE,
                weapon_confidence=WEAPON_DETECTION_THRESHOLD,
            )
        except Exception as exc:  # noqa: BLE001 - keep person tracking available if optional D-FINE setup fails
            # Person tracking remains usable when the optional object detector
            # cannot be configured; the indexing worker records the degraded
            # capability and attempts its explicitly reported fallback.
            detector_error = f"{type(exc).__name__}: {exc}"
    return AnalysisRuntime(
        engine=engine,
        member_names=member_names,
        object_detector=detector,
        object_detector_error=detector_error,
    )
