import logging
from dataclasses import replace

import numpy as np

from backend.ai.contracts import BoundingBox
from backend.ai.explosion_verifier import ExplosionVerifier
from backend.ai.fire_smoke_detector import FireSmokeDetector
from backend.ai.threat_detector import ThreatEvent
from backend.app.config import (
    FIRE_SMOKE_ANALYSIS_FPS,
    FIRE_SMOKE_CONFIDENCE,
    FIRE_SMOKE_CONFIRMATION_WINDOW_SECONDS,
    FIRE_SMOKE_MIN_CONFIRMATIONS,
    HAZARD_DETECTION_ENABLED,
    HAZARD_EVENT_COOLDOWN_SECONDS,
)
from backend.app.models import ThreatType

logger = logging.getLogger(__name__)


class HazardDetectionPipeline:
    """Shared fire/smoke/explosion inference used by all video modes."""

    def __init__(
        self,
        *,
        enabled: bool = HAZARD_DETECTION_ENABLED,
        fire_smoke_detector: FireSmokeDetector | None = None,
        explosion_verifier: ExplosionVerifier | None = None,
        fire_smoke_analysis_fps: float = FIRE_SMOKE_ANALYSIS_FPS,
        fire_smoke_min_confirmations: int = FIRE_SMOKE_MIN_CONFIRMATIONS,
        confirmation_window_seconds: float = FIRE_SMOKE_CONFIRMATION_WINDOW_SECONDS,
        event_cooldown_seconds: float = HAZARD_EVENT_COOLDOWN_SECONDS,
    ) -> None:
        self.enabled = bool(enabled)
        self.fire_smoke_detector = fire_smoke_detector or FireSmokeDetector()
        self.explosion_verifier = explosion_verifier or ExplosionVerifier()
        self.fire_smoke_analysis_fps = max(float(fire_smoke_analysis_fps), 0.1)
        self.fire_smoke_min_confirmations = max(1, int(fire_smoke_min_confirmations))
        self.confirmation_window_seconds = max(float(confirmation_window_seconds), 0.1)
        self.event_cooldown_seconds = max(float(event_cooldown_seconds), 0.0)
        self._last_fire_sample_at: float | None = None
        self._fire_smoke_available = True
        self._explosion_available = True
        self._fire_smoke_error: str | None = None
        self._explosion_error: str | None = None
        self._states: dict[tuple[str, int], dict] = {}
        self._last_emitted_at: dict[tuple[str, int], float] = {}
        self._next_region_id = 1

    @property
    def fire_smoke_available(self) -> bool:
        return self.enabled and self._fire_smoke_available

    @property
    def explosion_available(self) -> bool:
        return self.enabled and self._explosion_available

    def process_frame(
        self,
        frame_bgr: np.ndarray,
        timestamp_seconds: float,
        *,
        raw_detections: list[dict] | None = None,
        raw_detections_fresh: bool = True,
    ) -> list[ThreatEvent]:
        if not self.enabled:
            return []
        emitted: list[ThreatEvent] = []
        timestamp_seconds = float(timestamp_seconds)

        sample_period = 1.0 / self.fire_smoke_analysis_fps
        if self._fire_smoke_available and (
            raw_detections is None or raw_detections_fresh
        ) and (
            self._last_fire_sample_at is None
            or timestamp_seconds - self._last_fire_sample_at >= sample_period
        ):
            self._last_fire_sample_at = timestamp_seconds
            try:
                if raw_detections is None:
                    fire_smoke = self.fire_smoke_detector.predict(frame_bgr)
                else:
                    fire_smoke = [
                        ThreatEvent(
                            threat_type=ThreatType.FIRE if det["label"] == "fire" else ThreatType.SMOKE,
                            confidence=det["confidence"],
                            description_en=f'{det["label"]} detected by D-FINE-S',
                            bounding_box=BoundingBox(**{key: det[key] for key in ("x1", "y1", "x2", "y2")}),
                            detected_label=det["label"],
                            model_name="dfine-s",
                            model_version="track-a-v22",
                        )
                        for det in raw_detections
                        if det["label"] in {"fire", "smoke"} and det["confidence"] >= FIRE_SMOKE_CONFIDENCE
                    ]
            except Exception as exc:
                self._fire_smoke_available = False
                self._fire_smoke_error = f"{type(exc).__name__}: {exc}"
                logger.warning("Fire/smoke detector disabled for this stream: %s", exc)
            else:
                emitted.extend(
                    self._confirm_fire_smoke(fire_smoke, timestamp_seconds)
                )

        explosion = None
        if self._explosion_available:
            try:
                explosion = self.explosion_verifier.push_frame(
                    frame_bgr,
                    timestamp_seconds,
                )
            except Exception as exc:
                self._explosion_available = False
                self._explosion_error = f"{type(exc).__name__}: {exc}"
                logger.warning("Explosion verifier disabled for this stream: %s", exc)
        explosion_key = ("explosion", 0)
        if explosion is not None and self._can_emit(explosion_key, timestamp_seconds):
            self._last_emitted_at[explosion_key] = timestamp_seconds
            emitted.append(explosion)
        return emitted

    def _confirm_fire_smoke(
        self,
        predictions: list[ThreatEvent],
        timestamp_seconds: float,
    ) -> list[ThreatEvent]:
        by_region: dict[tuple[str, int], ThreatEvent] = {}
        for prediction in predictions:
            label = prediction.detected_label or prediction.threat_type.value
            key = self._match_region_key(label, prediction, by_region)
            previous = by_region.get(key)
            if previous is None or prediction.confidence > previous.confidence:
                by_region[key] = prediction

        active_keys = set(by_region)
        for key in list(self._states):
            state = self._states[key]
            if (
                key not in active_keys
                and timestamp_seconds - state["last_seen"] > self.confirmation_window_seconds
            ):
                self._states.pop(key, None)
                self._last_emitted_at.pop(key, None)

        emitted: list[ThreatEvent] = []
        for key, prediction in by_region.items():
            state = self._states.get(key)
            if (
                state is None
                or timestamp_seconds - state["last_seen"] > self.confirmation_window_seconds
            ):
                state = {
                    "count": 0,
                    "first_seen": timestamp_seconds,
                    "last_seen": timestamp_seconds,
                    "best": prediction,
                    "last": prediction,
                }
                self._states[key] = state
            state["count"] += 1
            state["last_seen"] = timestamp_seconds
            state["last"] = prediction
            if prediction.confidence > state["best"].confidence:
                state["best"] = prediction
            if state["count"] < self.fire_smoke_min_confirmations:
                continue
            if not self._can_emit(key, timestamp_seconds):
                continue
            self._last_emitted_at[key] = timestamp_seconds
            best = state["best"]
            # The official event evidence must belong to the frame that
            # actually completed confirmation. Earlier detections are still
            # useful as diagnostics, but their score/bbox must not be paired
            # with the current frame snapshot.
            metadata = dict(prediction.metadata or {})
            metadata.update(
                {
                    "confirmations": state["count"],
                    "confirmation_start": state["first_seen"],
                    "confirmation_end": timestamp_seconds,
                    "confirmation_peak_confidence": float(best.confidence),
                }
            )
            emitted.append(replace(prediction, metadata=metadata))
        return emitted

    def _can_emit(
        self,
        key: tuple[str, int],
        timestamp_seconds: float,
    ) -> bool:
        last = self._last_emitted_at.get(key)
        return (
            last is None
            or timestamp_seconds - last >= self.event_cooldown_seconds
        )

    def _match_region_key(
        self,
        label: str,
        prediction: ThreatEvent,
        current: dict[tuple[str, int], ThreatEvent],
    ) -> tuple[str, int]:
        best_key = None
        best_score = 0.0
        for key, state in self._states.items():
            if key[0] != label:
                continue
            score = self._association_score(prediction, state["last"])
            if score > best_score:
                best_key = key
                best_score = score
        for key, existing in current.items():
            if key[0] != label:
                continue
            score = self._association_score(prediction, existing)
            if score > best_score:
                best_key = key
                best_score = score
        if best_key is not None and best_score > 0:
            return best_key
        key = (label, self._next_region_id)
        self._next_region_id += 1
        return key

    @staticmethod
    def _association_score(first: ThreatEvent, second: ThreatEvent) -> float:
        a = first.bounding_box
        b = second.bounding_box
        if a is None or b is None:
            return 1.0 if a is None and b is None else 0.0

        ix1 = max(a.x1, b.x1)
        iy1 = max(a.y1, b.y1)
        ix2 = min(a.x2, b.x2)
        iy2 = min(a.y2, b.y2)
        intersection = max(0, ix2 - ix1) * max(0, iy2 - iy1)
        area_a = max(1, (a.x2 - a.x1) * (a.y2 - a.y1))
        area_b = max(1, (b.x2 - b.x1) * (b.y2 - b.y1))
        union = max(1, area_a + area_b - intersection)
        iou = intersection / union
        if iou >= 0.10:
            return 2.0 + iou

        acx = (a.x1 + a.x2) / 2.0
        acy = (a.y1 + a.y2) / 2.0
        bcx = (b.x1 + b.x2) / 2.0
        bcy = (b.y1 + b.y2) / 2.0
        distance = ((acx - bcx) ** 2 + (acy - bcy) ** 2) ** 0.5
        scale = max(
            a.x2 - a.x1,
            a.y2 - a.y1,
            b.x2 - b.x1,
            b.y2 - b.y1,
            1,
        )
        max_distance = scale * 0.75
        if distance <= max_distance:
            return 1.0 - distance / max_distance
        return 0.0

    def reset(self) -> None:
        self._last_fire_sample_at = None
        self._fire_smoke_available = True
        self._explosion_available = True
        self._fire_smoke_error = None
        self._explosion_error = None
        self._states.clear()
        self._last_emitted_at.clear()
        self._next_region_id = 1
        self.explosion_verifier.reset()
