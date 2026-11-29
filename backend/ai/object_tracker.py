"""Class-aware multi-object tracking for detector-produced bounding boxes.

Person identity remains owned by YOLO + ByteTrack. This tracker assigns a
separate ID namespace to every non-person detection (including D-FINE-S
classes) using motion-predicted IoU association and global assignment.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import hypot, isfinite

import numpy as np
from scipy.optimize import linear_sum_assignment

OBJECT_TRACK_ID_START = 1_000_000


@dataclass
class _ObjectTrack:
    track_id: int
    label: str
    bbox: np.ndarray
    velocity: np.ndarray
    confidence: float
    first_seen_at: float
    last_seen_at: float
    hits: int = 1
    missed_frames: int = 0


class MultiObjectTracker:
    """Maintain class-aware object identities across sequential video frames.

    The tracker is deliberately detector-agnostic: it consumes the common
    ``label/confidence/x1/y1/x2/y2`` detection contract and returns copies with
    ``track_id`` metadata. It does not perform detection or action recognition.

    IDs start above one million so they cannot be confused with the person IDs
    emitted by the existing YOLO + ByteTrack pipeline in the same source.
    Tracks expire after either the configured missed-frame or time limit.
    """

    def __init__(
        self,
        *,
        max_age_frames: int = 30,
        max_age_seconds: float = 2.5,
        max_prediction_seconds: float = 1.0,
        min_hits: int = 2,
        max_active_tracks: int = 500,
        max_match_cost: float = 0.92,
    ) -> None:
        if max_age_frames <= 0:
            raise ValueError("max_age_frames must be positive")
        if max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be positive")
        if max_prediction_seconds <= 0:
            raise ValueError("max_prediction_seconds must be positive")
        if min_hits <= 0:
            raise ValueError("min_hits must be positive")
        if max_active_tracks <= 0:
            raise ValueError("max_active_tracks must be positive")
        if not 0.0 < max_match_cost <= 1.0:
            raise ValueError("max_match_cost must be in (0, 1]")

        self.max_age_frames = int(max_age_frames)
        self.max_age_seconds = float(max_age_seconds)
        self.max_prediction_seconds = float(max_prediction_seconds)
        self.min_hits = int(min_hits)
        self.max_active_tracks = int(max_active_tracks)
        self.max_match_cost = float(max_match_cost)
        self._tracks: dict[int, _ObjectTrack] = {}
        self._next_track_id = OBJECT_TRACK_ID_START + 1
        self._last_timestamp: float | None = None

    def update(
        self,
        detections: list[dict],
        *,
        timestamp_seconds: float,
    ) -> list[dict]:
        """Attach stable track metadata to each valid non-person detection."""
        timestamp = float(timestamp_seconds)
        if not isfinite(timestamp):
            raise ValueError("timestamp_seconds must be finite")

        # A seek/restarted media clock must not associate new frames with stale
        # tracks from the previous timeline.
        if self._last_timestamp is not None and timestamp < self._last_timestamp:
            self.reset()

        output = [dict(detection) for detection in detections]
        valid: list[tuple[int, str, np.ndarray, float]] = []
        for index, detection in enumerate(output):
            label = str(detection.get("label", "")).strip().lower()
            if not label or label == "person":
                # Person IDs are exclusively assigned by YOLO + ByteTrack.
                continue
            parsed = self._parse_detection(detection)
            if parsed is None:
                continue
            bbox, confidence = parsed
            valid.append((index, label, bbox, confidence))

        for track_id, track in list(self._tracks.items()):
            track.missed_frames += 1
            if (
                track.missed_frames > self.max_age_frames
                or timestamp - track.last_seen_at > self.max_age_seconds
            ):
                self._tracks.pop(track_id, None)

        if len(self._tracks) > self.max_active_tracks:
            keep_ids = {
                track.track_id
                for track in sorted(
                    self._tracks.values(),
                    key=lambda item: (
                        item.missed_frames,
                        -item.hits,
                        -item.last_seen_at,
                    ),
                )[: self.max_active_tracks]
            }
            self._tracks = {
                track_id: track
                for track_id, track in self._tracks.items()
                if track_id in keep_ids
            }

        track_ids = sorted(self._tracks)
        matched_detections: set[int] = set()

        if track_ids and valid:
            labels = dict.fromkeys(item[1] for item in valid)
            for label in labels:
                class_track_ids = [
                    track_id
                    for track_id in track_ids
                    if self._tracks[track_id].label == label
                ]
                detection_columns = [
                    column
                    for column, item in enumerate(valid)
                    if item[1] == label
                ]
                if not class_track_ids or not detection_columns:
                    continue

                costs = np.full(
                    (len(class_track_ids), len(detection_columns)),
                    1_000_000.0,
                    dtype=np.float64,
                )
                for row, track_id in enumerate(class_track_ids):
                    track = self._tracks[track_id]
                    predicted = self._predict(track, timestamp)
                    for column, detection_column in enumerate(detection_columns):
                        bbox = valid[detection_column][2]
                        cost = self._association_cost(predicted, bbox)
                        if cost is not None:
                            costs[row, column] = cost

                rows, columns = linear_sum_assignment(costs)
                for row, column in zip(rows.tolist(), columns.tolist()):
                    if float(costs[row, column]) > self.max_match_cost:
                        continue
                    track_id = class_track_ids[row]
                    detection_column = detection_columns[column]
                    detection_index, _, bbox, confidence = valid[detection_column]
                    track = self._tracks[track_id]
                    self._update_track(track, bbox, confidence, timestamp)
                    self._attach_track(output[detection_index], track, timestamp)
                    matched_detections.add(detection_column)

        for column, (detection_index, label, bbox, confidence) in enumerate(valid):
            if column in matched_detections:
                continue
            track = _ObjectTrack(
                track_id=self._next_track_id,
                label=label,
                bbox=bbox.copy(),
                velocity=np.zeros(4, dtype=np.float64),
                confidence=confidence,
                first_seen_at=timestamp,
                last_seen_at=timestamp,
            )
            self._tracks[track.track_id] = track
            self._next_track_id += 1
            self._attach_track(output[detection_index], track, timestamp)

        self._last_timestamp = timestamp
        return output

    def reset(self) -> None:
        """Forget all tracks; call when a source/session is finished."""
        self._tracks.clear()
        self._next_track_id = OBJECT_TRACK_ID_START + 1
        self._last_timestamp = None

    @staticmethod
    def _parse_detection(
        detection: dict,
    ) -> tuple[np.ndarray, float] | None:
        try:
            bbox = np.asarray(
                [
                    float(detection[key])
                    for key in ("x1", "y1", "x2", "y2")
                ],
                dtype=np.float64,
            )
            confidence = float(detection.get("confidence", 0.0))
        except (KeyError, TypeError, ValueError):
            return None
        if not np.isfinite(bbox).all() or not isfinite(confidence):
            return None
        if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
            return None
        return bbox, confidence

    def _predict(self, track: _ObjectTrack, timestamp: float) -> np.ndarray:
        elapsed = min(
            max(0.0, timestamp - track.last_seen_at),
            self.max_prediction_seconds,
        )
        return track.bbox + track.velocity * elapsed

    @staticmethod
    def _association_cost(
        predicted_bbox: np.ndarray,
        detection_bbox: np.ndarray,
    ) -> float | None:
        ix1 = max(predicted_bbox[0], detection_bbox[0])
        iy1 = max(predicted_bbox[1], detection_bbox[1])
        ix2 = min(predicted_bbox[2], detection_bbox[2])
        iy2 = min(predicted_bbox[3], detection_bbox[3])
        intersection = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        predicted_area = max(0.0, predicted_bbox[2] - predicted_bbox[0]) * max(
            0.0, predicted_bbox[3] - predicted_bbox[1]
        )
        detection_area = max(0.0, detection_bbox[2] - detection_bbox[0]) * max(
            0.0, detection_bbox[3] - detection_bbox[1]
        )
        union = predicted_area + detection_area - intersection
        overlap = intersection / union if union > 0.0 else 0.0

        predicted_center = (
            (predicted_bbox[0] + predicted_bbox[2]) / 2.0,
            (predicted_bbox[1] + predicted_bbox[3]) / 2.0,
        )
        detection_center = (
            (detection_bbox[0] + detection_bbox[2]) / 2.0,
            (detection_bbox[1] + detection_bbox[3]) / 2.0,
        )
        predicted_diagonal = hypot(
            predicted_bbox[2] - predicted_bbox[0],
            predicted_bbox[3] - predicted_bbox[1],
        )
        detection_diagonal = hypot(
            detection_bbox[2] - detection_bbox[0],
            detection_bbox[3] - detection_bbox[1],
        )
        scale = max(1.0, (predicted_diagonal + detection_diagonal) / 2.0)
        center_distance = hypot(
            predicted_center[0] - detection_center[0],
            predicted_center[1] - detection_center[1],
        ) / scale

        # Reject spatially unrelated detections while still tolerating modest
        # motion and detector jitter when the boxes no longer overlap.
        if center_distance > 1.75 or (overlap < 0.01 and center_distance > 0.75):
            return None
        normalized_distance = min(center_distance / 1.75, 1.0)
        return 0.75 * (1.0 - overlap) + 0.25 * normalized_distance

    @staticmethod
    def _update_track(
        track: _ObjectTrack,
        bbox: np.ndarray,
        confidence: float,
        timestamp: float,
    ) -> None:
        elapsed = timestamp - track.last_seen_at
        if elapsed > 1e-6:
            observed_velocity = (bbox - track.bbox) / elapsed
            track.velocity = 0.65 * track.velocity + 0.35 * observed_velocity
        track.bbox = bbox.copy()
        track.confidence = confidence
        track.last_seen_at = timestamp
        track.hits += 1
        track.missed_frames = 0

    def _attach_track(
        self,
        detection: dict,
        track: _ObjectTrack,
        timestamp: float,
    ) -> None:
        detection.update(
            {
                "track_id": track.track_id,
                "track_hits": track.hits,
                "track_confirmed": track.hits >= self.min_hits,
                "track_age_seconds": round(
                    max(0.0, timestamp - track.first_seen_at),
                    3,
                ),
            }
        )
