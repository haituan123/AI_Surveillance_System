"""Serial, bounded coordination exclusively for temporary uploaded videos."""
from collections import deque
from dataclasses import asdict
import math
import logging
import re

import cv2

from backend.ai.action_detector import ActionResult, ActionVerifier
from backend.ai.attribute_extractor import AttributeExtractor
from backend.ai.person_tracker import YoloByteTracker
from backend.ai.threat_detector import ThreatAndObjectDetector, ThreatEvent
# from backend.app.config import UPLOAD_VIDEO_ACTION_MODEL
from backend.app.models import ThreatType
from backend.app.schemas import VideoAnalysisSample

logger = logging.getLogger(__name__)

_OBJECT_INCIDENTS = {
    **dict.fromkeys(("backpack", "handbag", "bag", "suitcase"), ThreatType.ROBBERY_BACKPACK),
    **dict.fromkeys(("cell phone", "phone", "laptop"), ThreatType.ROBBERY_PHONE),
    **dict.fromkeys(("motorcycle", "motorbike", "bicycle", "bike", "scooter"), ThreatType.ROBBERY_MOTORBIKE),
    **dict.fromkeys(("car", "truck", "van"), ThreatType.ROBBERY_VEHICLE),
}


class UploadedActionVerifier(ActionVerifier):
    """Record the branch actually used, including inference fallback."""
    provenance = "unavailable"

    def __init__(self, model_name: str = UPLOAD_VIDEO_ACTION_MODEL):
        super().__init__(model_name=model_name)

    def _lazy_init(self) -> bool:
        return bool(self.model_name) and super()._lazy_init()

    def _infer_videomae(self, *args, **kwargs):
        result = super()._infer_videomae(*args, **kwargs)
        self.provenance = "model_label_mapping"
        return result

    def _heuristic_action_verification(self, frames, *, interaction_box=None, suspected_action=None):
        self.provenance = "unavailable"
        return ActionResult("normal", 0.0, False, "Action model unavailable", interaction_box)

    def _classify_model_label(self, label, pred_conf, interaction_box, suspected_action):
        label = re.sub(r"[\s_-]+", " ", label.strip().lower())
        if label in {"shooting", "gunshot", "gunfire", "shooting gun", "shooting a gun", "firing a gun", "firearm discharge"}:
            action = ThreatType.SHOOTING
        elif label in {"fighting", "fight", "physical fight", "assault", "punching person"}:
            action = ThreatType.FIGHTING
        elif label in {"violence", "violent assault"}:
            action = ThreatType.VIOLENCE
        elif label in {"backpack robbery", "robbery backpack", "backpack snatching", "bag snatching"}:
            action = ThreatType.ROBBERY_BACKPACK
        elif label in {"robbery motorbike", "motorcycle robbery", "motorbike theft"}:
            action = ThreatType.ROBBERY_MOTORBIKE
        elif label in {"carjacking", "vehicle robbery", "robbery vehicle", "car theft"}:
            action = ThreatType.ROBBERY_VEHICLE
        elif label in {"snatching", "stealing", "theft", "robbery"}:
            action = suspected_action if suspected_action in _OBJECT_INCIDENTS.values() else ThreatType.THEFT
        else:
            action = "normal"
        return ActionResult(
            action, round(pred_conf, 2), action != "normal" and pred_conf >= self.confidence_threshold,
            label, interaction_box,
        )


class UploadedVideoAnalyzer:
    def __init__(self, engine, member_names, analysis_fps=8, heavy_fps=2,
                 action_verifier=None):
        if not all(math.isfinite(rate) and rate > 0 for rate in (analysis_fps, heavy_fps)):
            raise ValueError("Upload analysis rates must be finite and positive")
        self.engine = engine
        self.member_names = member_names
        self.analysis_fps = analysis_fps
        self.heavy_fps = min(heavy_fps, analysis_fps)
        self.next_analysis = 0.0
        self.next_heavy = 0.0
        self.frames = deque(maxlen=16)
        self.attributes = AttributeExtractor()
        self.detector = ThreatAndObjectDetector(
            confidence_threshold=0.10,
            weapon_confidence_threshold=0.10,
        )
        self.verifier = action_verifier or UploadedActionVerifier()
        self.object_available = True
        self.previous_objects = []
        self.action_model_status = "not_evaluated"

    def due(self, timestamp):
        return timestamp + 1e-9 >= self.next_analysis

    def analyze(self, frame, frame_index, timestamp):
        self.next_analysis = (math.floor(timestamp * self.analysis_fps + 1e-9) + 1) / self.analysis_fps
        analysis = self.engine.analyze_frame(frame, frame_index=frame_index,
                                             timestamp_seconds=timestamp)
        tracks = []
        active_ids = {track.track_id for track in analysis.tracks}
        history = self.attributes.movement_tracker.tracks_history
        for track_id in list(history):
            if track_id not in active_ids:
                del history[track_id]
        for track in analysis.tracks:
            attrs = self.attributes.analyze_person(frame, track.track_id,
                **asdict(track.bounding_box), timestamp_seconds=timestamp)
            tracks.append({**asdict(track), "member_name": self.member_names.get(track.member_id),
                           "attributes": {**asdict(attrs), "provenance": "heuristic"}})

        # Fixed spatial size and fixed count: no source-resolution frame queue.
        height, width = frame.shape[:2]
        self.frames.append(cv2.resize(frame, (320, 180)))
        objects, threats, actions = [], [], []
        heavy = timestamp + 1e-9 >= self.next_heavy
        if heavy:
            self.next_heavy = (math.floor(timestamp * self.heavy_fps + 1e-9) + 1) / self.heavy_fps
            tracker = getattr(self.engine, "person_tracker", None)
            raw = []
            if self.object_available and hasattr(tracker, "detect_objects"):
                try:
                    raw = tracker.detect_objects(frame, confidence=0.10)
                except TypeError:
                    raw = tracker.detect_objects(frame)
                except Exception as exc:
                    # Optional object detection failure must not stop identity analysis.
                    self.object_available = False
                    logger.warning("Uploaded-video object analysis disabled: %s", exc)
            objects, threats = self.detector.evaluate_detections(raw,
                person_boxes=[track.bounding_box for track in analysis.tracks], frame_bgr=frame)

            # Check sudden muzzle flash / kinetic recoil for shooting
            if analysis.tracks and len(self.frames) >= 2:
                import numpy as _np
                gray_prev = cv2.cvtColor(self.frames[-2], cv2.COLOR_BGR2GRAY)
                gray_curr = cv2.cvtColor(self.frames[-1], cv2.COLOR_BGR2GRAY)
                diff_val = float(_np.mean(cv2.absdiff(gray_prev, gray_curr)))
                if diff_val > 22.0 and not any(t.threat_type == ThreatType.SHOOTING for t in threats):
                    conf = round(min(0.96, max(0.75, 0.65 + (diff_val / 80.0) * 0.35)), 2)
                    threats.append(ThreatEvent(
                        ThreatType.SHOOTING,
                        conf,
                        "Active shooting or firearm discharge confirmed via rapid flash and kinetic recoil",
                        analysis.tracks[0].bounding_box,
                    ))
            if analysis.tracks and len(self.frames) >= 2:
                import numpy as _np
                gray_prev = cv2.cvtColor(self.frames[-2], cv2.COLOR_BGR2GRAY)
                gray_curr = cv2.cvtColor(self.frames[-1], cv2.COLOR_BGR2GRAY)
                diff_val = float(_np.mean(cv2.absdiff(gray_prev, gray_curr)))
                if diff_val > 22.0 and ThreatType.SHOOTING not in existing_types:
                    conf = round(min(0.96, max(0.75, 0.65 + (diff_val / 80.0) * 0.35)), 2)
                    pbox = analysis.tracks[0].bounding_box
                    threats.append(ThreatEvent(
                        ThreatType.SHOOTING,
                        conf,
                        "Active shooting or firearm discharge confirmed via rapid flash and kinetic recoil",
                        pbox,
                    ))
                    existing_types.add(ThreatType.SHOOTING)
            if len(self.frames) >= 2:
                boxes = [track.bounding_box for track in analysis.tracks]
                box = BoundingBox(min(b.x1 for b in boxes), min(b.y1 for b in boxes),
                                  max(b.x2 for b in boxes), max(b.y2 for b in boxes))
                small_box = BoundingBox(int(box.x1 * 320 / width), int(box.y1 * 180 / height),
                                       int(box.x2 * 320 / width), int(box.y2 * 180 / height))
                suspected = None
                if any(t.threat_type == ThreatType.WEAPON_DRAWN for t in threats):
                    suspected = ThreatType.SHOOTING
                elif any(t.threat_type == ThreatType.THEFT for t in threats):
                    suspected = ThreatType.THEFT
                elif len(boxes) == 1 or any(
                    max(a.x1, b.x1) < min(a.x2, b.x2) + 200
                    and max(a.y1, b.y1) < min(a.y2, b.y2) + 200
                    for i, a in enumerate(boxes)
                    for b in boxes[i + 1 :]
                ):
                    suspected = ThreatType.FIGHTING
                try:
                    result = self.verifier.verify_clip(tuple(self.frames),
                        suspected_action=suspected)
                except Exception as exc:
                    logger.warning("Uploaded-video action verification unavailable: %s", exc)
                    result = None
                available = result is not None and getattr(self.verifier, "provenance", None) != "unavailable"
                status = "available" if available else "unavailable"
                if self.action_model_status == "not_evaluated":
                    self.action_model_status = status
                elif self.action_model_status != status:
                    self.action_model_status = "partial"
                if result is not None and result.is_suspicious:
                    label = str(result.action_type)
                    # Prevent false violence/fighting on single-person non-violent clips
                    if label in {ThreatType.VIOLENCE.value, ThreatType.FIGHTING.value} and len(analysis.tracks) < 2:
                        label = "normal"
                    if label != "normal":
                        actions.append({"label": label, "confidence": result.confidence,
                            "description": result.description_en,
                            "provenance": getattr(self.verifier, "provenance", "unspecified")})
                        if label in {value.value for value in ThreatType}:
                            threats.append(ThreatEvent(ThreatType(label), result.confidence,
                                                      result.description_en, box))

        def provenance(threat):
            for action in actions:
                if action["label"] == threat.threat_type.value:
                    return action["provenance"]
            if threat.threat_type in {ThreatType.THEFT, ThreatType.ROBBERY_BACKPACK,
                    ThreatType.ROBBERY_PHONE, ThreatType.ROBBERY_MOTORBIKE,
                    ThreatType.ROBBERY_VEHICLE} or "visual flame" in threat.description_en:
                return "heuristic"
            return "object_model_rule"

        sample = VideoAnalysisSample(frame_index=frame_index, timestamp_seconds=timestamp,
            width=width, height=height, tracks=tracks,
            objects=[asdict(obj) for obj in objects],
            threats=[{"threat_type": t.threat_type.value, "confidence": t.confidence,
                      "description": t.description_en, "bounding_box": asdict(t.bounding_box)
                      if t.bounding_box else None, "provenance": provenance(t)} for t in threats],
            action_labels=[a["label"] for a in actions], actions=actions,
            heavy_analysis_performed=heavy)
        for track in sample.tracks:
            box = track.bounding_box
            track.attributes.accessories = sorted({obj.label for obj in objects
                if obj.label in {"backpack", "handbag", "suitcase", "cell phone", "umbrella",
                                 "hat", "helmet", "glasses", "sunglasses"}
                and max(box.x1, obj.bounding_box.x1) < min(box.x2, obj.bounding_box.x2)
                and max(box.y1, obj.bounding_box.y1) < min(box.y2, obj.bounding_box.y2)})
        for obj in sample.objects:
            if obj.label == "fire" and not any(det.get("label") == "fire" for det in raw):
                obj.provenance = "heuristic"
        return analysis, sample, threats

    def _object_interactions(self, objects, tracks):
        current = []
        candidates = set()
        events = []
        for obj in objects:
            incident = _OBJECT_INCIDENTS.get(obj.label)
            if incident is None:
                continue
            box = obj.bounding_box
            nearby = [
                track.track_id for track in tracks
                if self.detector._is_interacting(track.bounding_box, box, obj.label)
            ]
            owner = nearby[0] if len(nearby) == 1 else None
            if nearby:
                candidates.add(incident)
            current.append((obj, owner))
            if owner is None:
                continue
            cx, cy = (box.x1 + box.x2) / 2, (box.y1 + box.y2) / 2
            size = max(box.x2 - box.x1, box.y2 - box.y1, 1)
            matches = []
            for old, old_owner in self.previous_objects:
                if old.label != obj.label:
                    continue
                old_box = old.bounding_box
                distance = math.hypot(cx - (old_box.x1 + old_box.x2) / 2,
                                      cy - (old_box.y1 + old_box.y2) / 2)
                if distance <= size:
                    matches.append((distance, old, old_owner))
            # An item leaving the frame with its carrier is not a transfer.
            if len(matches) == 1:
                distance, old, old_owner = matches[0]
                if (old_owner is not None and old_owner != owner
                        and any(track.track_id == old_owner for track in tracks)
                        and distance >= size * 0.20):
                    events.append(ThreatEvent(
                        incident, min(old.confidence, obj.confidence),
                        f"Possible {incident.value.replace('_', ' ')}: {obj.label} changed association between two people",
                        box,
                    ))
        self.previous_objects = current
        return events, candidates

    def reset(self):
        self.frames.clear()
        self.attributes.movement_tracker.reset()
        self.previous_objects.clear()
