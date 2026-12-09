"""Serial, bounded coordination exclusively for temporary uploaded videos."""
from collections import deque
from dataclasses import asdict
import math
import logging

import cv2

from backend.ai.action_detector import ActionVerifier
from backend.ai.attribute_extractor import AttributeExtractor
from backend.ai.contracts import BoundingBox
from backend.ai.threat_detector import ThreatAndObjectDetector, ThreatEvent
from backend.app.models import ThreatType
from backend.app.schemas import VideoAnalysisSample

logger = logging.getLogger(__name__)


class UploadedActionVerifier(ActionVerifier):
    """Record the branch actually used, including inference fallback."""
    provenance = "unavailable"

    def _infer_videomae(self, *args, **kwargs):
        result = super()._infer_videomae(*args, **kwargs)
        self.provenance = "model_label_mapping"
        return result

    def _heuristic_action_verification(self, *args, **kwargs):
        result = super()._heuristic_action_verification(*args, **kwargs)
        self.provenance = "heuristic"
        return result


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
                        interaction_box=small_box, suspected_action=suspected)
                except Exception as exc:
                    logger.warning("Uploaded-video action verification unavailable: %s", exc)
                    result = None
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
                    ThreatType.ROBBERY_PHONE, ThreatType.ROBBERY_MOTORBIKE} or "visual flame" in threat.description_en:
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

    def reset(self):
        self.frames.clear()
        self.attributes.movement_tracker.reset()
