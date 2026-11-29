from math import isfinite

import cv2
import numpy as np

from backend.ai.contracts import (
    FrameAnalysis,
    PersonTracker,
    TrackAnalysis,
    TrackFaceRecognizer,
)
from backend.ai.recognition_buffer import TrackRecognitionBuffer
from backend.app.config import FACE_MATCH_THRESHOLD, RECOGNITION_BUFFER_SIZE
from backend.app.models import DetectionStatus
from backend.services.zone_service import RestrictedZone


class FrameAnalysisEngine:
    """Shared, non-persistent AI pipeline for one analysis session."""

    def __init__(
        self,
        person_tracker: PersonTracker,
        face_recognizer: TrackFaceRecognizer,
        *,
        match_threshold: float = FACE_MATCH_THRESHOLD,
        recognition_buffer_size: int = RECOGNITION_BUFFER_SIZE,
        face_recognition_interval_seconds: float = 0.0,
    ) -> None:
        if not isfinite(face_recognition_interval_seconds) or face_recognition_interval_seconds < 0:
            raise ValueError("Face-recognition interval must be finite and non-negative")
        self.person_tracker = person_tracker
        self.face_recognizer = face_recognizer
        self.recognition_buffer = TrackRecognitionBuffer(
            size=recognition_buffer_size,
            match_threshold=match_threshold,
        )
        self.face_recognition_interval_seconds = float(
            face_recognition_interval_seconds
        )
        self._last_face_observation_at: dict[int, float] = {}
        self._last_track_seen_at: dict[int, float] = {}
        self._recognition_cache: dict[
            int,
            tuple[DetectionStatus, int | None, float | None, float | None],
        ] = {}

    def configure_face_recognition_interval(self, interval_seconds: float) -> None:
        """Set the minimum time between real face observations for each track."""
        interval = float(interval_seconds)
        if not isfinite(interval) or interval < 0:
            raise ValueError("Face-recognition interval must be finite and non-negative")
        self.face_recognition_interval_seconds = interval

    def analyze_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        frame_index: int,
        timestamp_seconds: float,
    ) -> FrameAnalysis:
        if frame_bgr is None or frame_bgr.size == 0:
            raise ValueError("Frame cannot be empty")
        if frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3:
            raise ValueError("Frame must be a BGR image with three channels")

        height, width = frame_bgr.shape[:2]
        track_analyses: list[TrackAnalysis] = []
        self._expire_stale_tracks(timestamp_seconds)

        for tracked_person in self.person_tracker.track_frame(frame_bgr):
            bounding_box = tracked_person.bounding_box.clamp(width, height)
            if not bounding_box.is_valid:
                continue

            track_id = tracked_person.track_id
            last_observed_at = self._last_face_observation_at.get(track_id)
            cached = self._recognition_cache.get(track_id)
            should_observe = (
                self.face_recognition_interval_seconds <= 0
                or cached is None
                or last_observed_at is None
                or timestamp_seconds < last_observed_at
                or timestamp_seconds - last_observed_at
                >= self.face_recognition_interval_seconds
            )

            if should_observe:
                crop = frame_bgr[
                    bounding_box.y1 : bounding_box.y2,
                    bounding_box.x1 : bounding_box.x2,
                ]
                observation = self.face_recognizer.observe(crop)
                self._last_face_observation_at[track_id] = timestamp_seconds

                if not observation.face_detected:
                    previous = self.recognition_buffer.decision(track_id)
                    if previous.status is DetectionStatus.KNOWN:
                        status = previous.status
                        member_id = previous.member_id
                        similarity = previous.similarity
                    else:
                        status = DetectionStatus.LOW_QUALITY
                        member_id = None
                        similarity = None
                else:
                    raw_similarity = (
                        observation.similarity
                        if observation.similarity is not None
                        else -1.0
                    )
                    decision = self.recognition_buffer.add(
                        track_id,
                        observation.candidate_member_id,
                        raw_similarity,
                    )
                    status = decision.status
                    member_id = decision.member_id
                    similarity = decision.similarity
                face_confidence = observation.face_confidence
                self._recognition_cache[track_id] = (
                    status,
                    member_id,
                    similarity,
                    face_confidence,
                )
            else:
                status, member_id, similarity, face_confidence = cached

            self._last_track_seen_at[track_id] = timestamp_seconds

            track_analyses.append(
                TrackAnalysis(
                    track_id=track_id,
                    bounding_box=bounding_box,
                    person_confidence=tracked_person.confidence,
                    status=status,
                    member_id=member_id,
                    similarity=similarity,
                    face_confidence=face_confidence,
                    face_observation_fresh=should_observe,
                )
            )

        return FrameAnalysis(
            frame_index=frame_index,
            timestamp_seconds=timestamp_seconds,
            width=width,
            height=height,
            tracks=tuple(track_analyses),
        )

    def reset(self) -> None:
        self.recognition_buffer.reset()
        self._last_face_observation_at.clear()
        self._last_track_seen_at.clear()
        self._recognition_cache.clear()
        self.person_tracker.reset()

    def _expire_stale_tracks(self, timestamp_seconds: float) -> None:
        cache_lifetime = max(
            5.0,
            self.face_recognition_interval_seconds * 3.0,
        )
        expired = [
            track_id
            for track_id, last_seen_at in self._last_track_seen_at.items()
            if timestamp_seconds < last_seen_at
            or timestamp_seconds - last_seen_at > cache_lifetime
        ]
        for track_id in expired:
            self._last_face_observation_at.pop(track_id, None)
            self._last_track_seen_at.pop(track_id, None)
            self._recognition_cache.pop(track_id, None)
            self.recognition_buffer.clear_track(track_id)


def annotate_frame(
    frame_bgr: np.ndarray,
    analysis: FrameAnalysis,
    *,
    member_names: dict[int, str] | None = None,
    restricted_zones: list[RestrictedZone] | None = None,
) -> np.ndarray:
    annotated = frame_bgr.copy()
    names = member_names or {}
    zones = restricted_zones or []
    colors = {
        DetectionStatus.KNOWN: (60, 180, 75),
        DetectionStatus.UNKNOWN: (40, 40, 220),
        DetectionStatus.LOW_QUALITY: (0, 165, 255),
    }

    for zone in zones:
        points = np.array(
            [[point.x, point.y] for point in zone.points],
            dtype=np.int32,
        )
        cv2.polylines(
            annotated,
            [points],
            isClosed=True,
            color=(0, 255, 255),
            thickness=2,
        )
        label_position = tuple(points.min(axis=0))
        cv2.putText(
            annotated,
            zone.name,
            (int(label_position[0]), max(20, int(label_position[1]) - 8)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (0, 255, 255),
            2,
            cv2.LINE_AA,
        )

    unknown_labels = _unknown_labels_by_position(analysis.tracks)

    for track in analysis.tracks:
        box = track.bounding_box
        color = colors[track.status]
        cv2.rectangle(annotated, (box.x1, box.y1), (box.x2, box.y2), color, 2)

        if track.status is DetectionStatus.KNOWN and track.member_id is not None:
            identity = names.get(track.member_id, f"Member {track.member_id}")
        elif track.status is DetectionStatus.UNKNOWN:
            identity = unknown_labels.get(id(track), "Unknown Person")
        else:
            identity = "Face unavailable"

        score = (
            f" {track.similarity:.2f}"
            if track.similarity is not None
            else ""
        )
        label = f"{identity}{score}"
        cv2.putText(
            annotated,
            label,
            (box.x1, max(20, box.y1 - 8)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            color,
            2,
            cv2.LINE_AA,
        )
    return annotated


def _unknown_labels_by_position(
    tracks: tuple[TrackAnalysis, ...],
) -> dict[int, str]:
    unknown_tracks = sorted(
        (track for track in tracks if track.status is DetectionStatus.UNKNOWN),
        key=lambda track: (track.bounding_box.y1, track.bounding_box.x1),
    )
    return {
        id(track): f"Unknown Person {index:02d}"
        for index, track in enumerate(unknown_tracks, start=1)
    }
