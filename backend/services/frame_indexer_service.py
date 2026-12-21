import json
import sqlite3
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from backend.ai.action_detector import ActionVerifier
from backend.ai.attribute_extractor import AttributeExtractor
from backend.ai.contracts import BoundingBox, FrameAnalysis
from backend.ai.threat_detector import (
    DetectedObject,
    ThreatAndObjectDetector,
    ThreatEvent,
)
from backend.app.config import SNAPSHOTS_DIR, serialize_storage_path
from backend.app.models import EntityType, ThreatType
from backend.services.security_event_aggregator import SecurityEventAggregator


PERSON_ACCESSORY_LABELS = {
    "backpack",
    "handbag",
    "bag",
    "cell phone",
    "phone",
    "hat",
    "cap",
    "helmet",
    "umbrella",
    "glasses",
    "eyeglasses",
    "sunglasses",
}


class FrameIndexerService:
    """Indexes video frames, entity attributes, and danger threats into SQLite for fast Video QA."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        snapshots_dir: Path = SNAPSHOTS_DIR,
        action_verifier: ActionVerifier | None = None,
    ) -> None:
        self.connection = connection
        self.snapshots_dir = snapshots_dir
        self.attribute_extractor = AttributeExtractor()
        self.threat_detector = ThreatAndObjectDetector(
            confidence_threshold=0.10,
            weapon_confidence_threshold=0.10,
        )
        self.action_verifier = action_verifier or ActionVerifier()
        self._aggregators: dict[str, SecurityEventAggregator] = {}
        self._frame_buffers: dict[str, list[np.ndarray]] = {}
        self._track_identities: dict[tuple[str, int], int] = {}
        self._track_accessories: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._track_colors: dict[tuple[str, int], list[tuple[str, str]]] = {}

    def index_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        camera_id: int | None = None,
        session_or_video_id: str,
        timestamp_seconds: float,
        frame_number: int,
        analysis: FrameAnalysis,
        raw_object_detections: list[dict[str, Any]] | None = None,
        scene_caption_en: str | None = None,
    ) -> int:
        """Indexes one frame, its people, objects, and any detected threats."""
        person_boxes = [track.bounding_box for track in analysis.tracks]
        detected_objects, threat_events = self.threat_detector.evaluate_detections(
            raw_object_detections or [],
            person_boxes=person_boxes,
            frame_bgr=frame_bgr,
        )

        # Buffer recent frames for temporal action analysis (VideoMAE / ActionVerifier)
        buffer = self._frame_buffers.setdefault(session_or_video_id, [])
        buffer.append(frame_bgr)
        if len(buffer) > 16:
            buffer.pop(0)

        # Check interaction: Two or more people in close proximity -> Verify fighting
        if len(analysis.tracks) >= 2:
            for i in range(len(analysis.tracks)):
                for j in range(i + 1, len(analysis.tracks)):
                    b1 = analysis.tracks[i].bounding_box
                    b2 = analysis.tracks[j].bounding_box
                    if (max(b1.x1, b2.x1) < min(b1.x2, b2.x2) + 150) and (max(b1.y1, b2.y1) < min(b1.y2, b2.y2) + 150):
                        u_box = BoundingBox(
                            min(b1.x1, b2.x1),
                            min(b1.y1, b2.y1),
                            max(b1.x2, b2.x2),
                            max(b1.y2, b2.y2),
                        )
                        act_res = self.action_verifier.verify_clip(
                            buffer,
                            interaction_box=u_box,
                            suspected_action=ThreatType.FIGHTING,
                        )
                        if act_res.is_suspicious and act_res.action_type in [ThreatType.FIGHTING, ThreatType.VIOLENCE, "fighting"]:
                            threat_events.append(
                                ThreatEvent(
                                    threat_type=ThreatType.FIGHTING,
                                    confidence=act_res.confidence,
                                    description_en=act_res.description_en,
                                    bounding_box=u_box,
                                )
                            )
                            break
        elif len(analysis.tracks) == 1 and len(buffer) >= 2:
            # Single merged track during close wrestling/altercation
            b1 = analysis.tracks[0].bounding_box
            act_res = self.action_verifier.verify_clip(
                buffer,
                interaction_box=b1,
                suspected_action=ThreatType.FIGHTING,
            )
            if act_res.is_suspicious and act_res.action_type in [ThreatType.FIGHTING, ThreatType.VIOLENCE, "fighting"]:
                threat_events.append(
                    ThreatEvent(
                        threat_type=ThreatType.FIGHTING,
                        confidence=act_res.confidence,
                        description_en=act_res.description_en,
                        bounding_box=b1,
                    )
                )

        # Check interaction: Weapon drawn (gun conf >= 0.65) or knife threat -> verify with VideoMAE
        for threat in list(threat_events):
            if threat.threat_type == ThreatType.WEAPON_DRAWN and float(threat.confidence) >= 0.65:
                act_res = self.action_verifier.verify_clip(
                    buffer,
                    interaction_box=threat.bounding_box,
                    suspected_action=ThreatType.SHOOTING,
                )
                if act_res.is_suspicious and act_res.action_type in [ThreatType.SHOOTING, "shooting"]:
                    threat_events.append(
                        ThreatEvent(
                            threat_type=ThreatType.SHOOTING,
                            confidence=act_res.confidence,
                            description_en=act_res.description_en,
                            bounding_box=threat.bounding_box,
                        )
                    )
            elif threat.threat_type == ThreatType.KNIFE_THREAT and len(buffer) >= 2:
                act_res = self.action_verifier.verify_clip(
                    buffer,
                    interaction_box=threat.bounding_box,
                    suspected_action=ThreatType.KNIFE_THREAT,
                )
                if act_res.is_suspicious and act_res.action_type in [ThreatType.KNIFE_THREAT, ThreatType.VIOLENCE, "knife_threat"]:
                    threat_events.append(
                        ThreatEvent(
                            threat_type=ThreatType.KNIFE_THREAT,
                            confidence=max(threat.confidence, act_res.confidence),
                            description_en=act_res.description_en,
                            bounding_box=threat.bounding_box,
                        )
                    )

        # Shooting requires BOTH YOLO gun detection (conf >= 0.65) AND VideoMAE confirmation above.

        # Detect glasses / eyewear accessory for each person
        for track in analysis.tracks:
            pbox = track.bounding_box
            ph = pbox.y2 - pbox.y1
            pw = pbox.x2 - pbox.x1
            if ph >= 40 and pw >= 20:
                ey1 = int(pbox.y1 + ph * 0.08)
                ey2 = int(pbox.y1 + ph * 0.25)
                ex1 = int(pbox.x1 + pw * 0.20)
                ex2 = int(pbox.x1 + pw * 0.80)
                if ey2 > ey1 and ex2 > ex1 and ey2 <= frame_bgr.shape[0] and ex2 <= frame_bgr.shape[1]:
                    eye_crop = frame_bgr[ey1:ey2, ex1:ex2]
                    if eye_crop.size > 0:
                        gray_eye = cv2.cvtColor(eye_crop, cv2.COLOR_BGR2GRAY)
                        edges_eye = cv2.Canny(gray_eye, 30, 100)
                        edge_score = float(np.count_nonzero(edges_eye)) / float(edges_eye.size)
                        if edge_score >= 0.055:
                            g_box = BoundingBox(x1=ex1, y1=ey1, x2=ex2, y2=ey2)
                            detected_objects.append(
                                DetectedObject(
                                    label="glasses",
                                    entity_type=EntityType.OBJECT,
                                    bounding_box=g_box,
                                    confidence=round(min(0.95, 0.65 + edge_score * 2.5), 2),
                                )
                            )

        accessories_by_track = self._associate_accessories(
            analysis,
            detected_objects,
        )

        person_count = len(analysis.tracks)
        frame_snapshot_path = ""

        # Lưu ảnh snapshot nếu có người hoặc có threat
        if person_count > 0 or threat_events:
            target_dir = self.snapshots_dir
            if camera_id is not None and session_or_video_id.startswith("live_session_"):
                _threat_folder_map = {
                    "knife_threat": "knife_threat",
                    "weapon_drawn": "weapon_drawn",
                    "shooting": "weapon_drawn",
                    "fire_smoke": "fire_smoke",
                    "theft": "robbery",
                    "robbery_motorbike": "robbery",
                    "robbery_backpack": "robbery",
                    "robbery_phone": "robbery",
                    "violence": "fighting",
                    "fighting": "fighting",
                }
                if threat_events:
                    raw_t = getattr(threat_events[0].threat_type, "value", str(threat_events[0].threat_type))
                    folder_name = _threat_folder_map.get(raw_t, raw_t)
                    target_dir = self.snapshots_dir / folder_name
                elif any(t.member_id is not None for t in analysis.tracks):
                    target_dir = self.snapshots_dir / "known"
            target_dir.mkdir(parents=True, exist_ok=True)
            snapshot_filename = f"frame_{session_or_video_id}_{frame_number}_{int(timestamp_seconds*1000)}.jpg"
            full_path = target_dir / snapshot_filename
            cv2.imwrite(str(full_path), frame_bgr)
            frame_snapshot_path = serialize_storage_path(full_path)

        # 1. Insert video_frames
        cursor = self.connection.execute(
            """
            INSERT INTO video_frames (
                camera_id, session_or_video_id, timestamp_seconds,
                frame_number, frame_path, person_count, scene_caption_en
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                camera_id,
                session_or_video_id,
                timestamp_seconds,
                frame_number,
                frame_snapshot_path,
                person_count,
                scene_caption_en,
            ),
        )
        frame_id = int(cursor.lastrowid)

        # 2. Insert detected_entities for people (with colors and actions)
        for track in analysis.tracks:
            bbox = track.bounding_box
            track_key = (session_or_video_id, track.track_id)
            if track.member_id is not None:
                self._track_identities[track_key] = track.member_id
            effective_member_id = self._track_identities.get(track_key, track.member_id)

            attrs = self.attribute_extractor.analyze_person(
                frame_bgr=frame_bgr,
                track_id=track.track_id,
                x1=bbox.x1,
                y1=bbox.y1,
                x2=bbox.x2,
                y2=bbox.y2,
                timestamp_seconds=timestamp_seconds,
            )

            # Accumulate accessories for this track across frames (e.g. glasses, backpacks)
            curr_accs = accessories_by_track.get(track.track_id, [])
            if curr_accs:
                saved_accs = self._track_accessories.setdefault(track_key, [])
                saved_labels = {a.get("label") for a in saved_accs}
                for a in curr_accs:
                    if a.get("label") not in saved_labels:
                        saved_accs.append(a)
                        saved_labels.add(a.get("label"))
            effective_accs = self._track_accessories.get(track_key, curr_accs)

            # Track color smoothing
            if attrs.top_color and attrs.top_color != "unknown" and attrs.bottom_color and attrs.bottom_color != "unknown":
                self._track_colors.setdefault(track_key, []).append((attrs.top_color, attrs.bottom_color))

            colors_hist = self._track_colors.get(track_key, [])
            if len(colors_hist) >= 3:
                from collections import Counter
                top_color = Counter([c[0] for c in colors_hist]).most_common(1)[0][0]
                bottom_color = Counter([c[1] for c in colors_hist]).most_common(1)[0][0]
            else:
                top_color = attrs.top_color
                bottom_color = attrs.bottom_color

            self.connection.execute(
                """
                INSERT INTO detected_entities (
                    frame_id, track_id, member_id, entity_type, label,
                    bbox_json, confidence, clothing_top_color,
                    clothing_bottom_color, accessories_json,
                    movement_direction, action_label
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    frame_id,
                    track.track_id,
                    effective_member_id,
                    EntityType.PERSON,
                    "person",
                    json.dumps([bbox.x1, bbox.y1, bbox.x2, bbox.y2]),
                    track.person_confidence,
                    top_color,
                    bottom_color,
                    json.dumps(effective_accs, ensure_ascii=False),
                    attrs.movement_direction,
                    attrs.action_label,
                ),
            )

        # 3. Insert detected_entities for objects (backpack, knife, phone)
        for obj in detected_objects:
            self.connection.execute(
                """
                INSERT INTO detected_entities (
                    frame_id, entity_type, label, bbox_json, confidence
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    frame_id,
                    obj.entity_type,
                    obj.label,
                    json.dumps([
                        obj.bounding_box.x1,
                        obj.bounding_box.y1,
                        obj.bounding_box.x2,
                        obj.bounding_box.y2,
                    ]),
                    obj.confidence,
                ),
            )

        # 4. Insert danger_threats if any
        for threat in threat_events:
            self.connection.execute(
                """
                INSERT INTO danger_threats (
                    frame_id, threat_type, confidence, snapshot_path,
                    description_en, bbox_json
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    frame_id,
                    threat.threat_type,
                    threat.confidence,
                    frame_snapshot_path,
                    threat.description_en,
                    (
                        json.dumps([
                            threat.bounding_box.x1,
                            threat.bounding_box.y1,
                            threat.bounding_box.x2,
                            threat.bounding_box.y2,
                        ])
                        if threat.bounding_box is not None
                        else None
                    ),
                ),
            )

        # Aggregate threats into persistent security_events
        aggregator = self._get_aggregator(session_or_video_id, camera_id=camera_id)
        aggregator.process_frame(
            frame_id=frame_id,
            timestamp_seconds=timestamp_seconds,
            analysis=analysis,
        )

        self.connection.commit()
        return frame_id

    @staticmethod
    def _associate_accessories(
        analysis: FrameAnalysis,
        detected_objects: list,
    ) -> dict[int, list[dict[str, Any]]]:
        associations: dict[int, list[dict[str, Any]]] = {}
        for obj in detected_objects:
            if obj.label not in PERSON_ACCESSORY_LABELS:
                continue
            object_box = obj.bounding_box
            object_area = max(
                (object_box.x2 - object_box.x1)
                * (object_box.y2 - object_box.y1),
                1,
            )
            center_x = (object_box.x1 + object_box.x2) / 2.0
            center_y = (object_box.y1 + object_box.y2) / 2.0
            best_track_id = None
            best_score = 0.0
            for track in analysis.tracks:
                person_box = track.bounding_box
                intersection_width = max(
                    0,
                    min(person_box.x2, object_box.x2)
                    - max(person_box.x1, object_box.x1),
                )
                intersection_height = max(
                    0,
                    min(person_box.y2, object_box.y2)
                    - max(person_box.y1, object_box.y1),
                )
                overlap = (
                    intersection_width * intersection_height / object_area
                )
                person_width = person_box.x2 - person_box.x1
                person_height = person_box.y2 - person_box.y1
                center_is_near_person = (
                    person_box.x1 - person_width * 0.20
                    <= center_x
                    <= person_box.x2 + person_width * 0.20
                    and person_box.y1 - person_height * 0.10
                    <= center_y
                    <= person_box.y2 + person_height * 0.10
                )
                score = overlap + (0.20 if center_is_near_person else 0.0)
                if score > best_score:
                    best_score = score
                    best_track_id = track.track_id

            if best_track_id is None or best_score < 0.20:
                continue
            associations.setdefault(best_track_id, []).append(
                {
                    "label": obj.label,
                    "confidence": obj.confidence,
                    "bbox": [
                        object_box.x1,
                        object_box.y1,
                        object_box.x2,
                        object_box.y2,
                    ],
                }
            )
        return associations

    def _get_aggregator(self, session_or_video_id: str, camera_id: int | None = None) -> SecurityEventAggregator:
        if session_or_video_id not in self._aggregators:
            self._aggregators[session_or_video_id] = SecurityEventAggregator(
                self.connection,
                session_or_video_id=session_or_video_id,
                min_confirmations=1,
            )
        return self._aggregators[session_or_video_id]

    def flush(self, session_or_video_id: str | None = None) -> None:
        if session_or_video_id is not None:
            # Finalize track identities, clothing colors, and accessories across all frames for this video
            for (vid, track_id), member_id in list(self._track_identities.items()):
                if vid == session_or_video_id and member_id is not None:
                    self.connection.execute(
                        """
                        UPDATE detected_entities
                        SET member_id = ?
                        WHERE track_id = ? AND frame_id IN (
                            SELECT id FROM video_frames WHERE session_or_video_id = ?
                        )
                        """,
                        (member_id, track_id, session_or_video_id),
                    )

            for (vid, track_id), colors_hist in list(self._track_colors.items()):
                if vid == session_or_video_id and colors_hist:
                    from collections import Counter
                    dom_top = Counter([c[0] for c in colors_hist]).most_common(1)[0][0]
                    dom_bot = Counter([c[1] for c in colors_hist]).most_common(1)[0][0]
                    self.connection.execute(
                        """
                        UPDATE detected_entities
                        SET clothing_top_color = ?, clothing_bottom_color = ?
                        WHERE track_id = ? AND entity_type = 'person' AND frame_id IN (
                            SELECT id FROM video_frames WHERE session_or_video_id = ?
                        )
                        """,
                        (dom_top, dom_bot, track_id, session_or_video_id),
                    )

            for (vid, track_id), accs in list(self._track_accessories.items()):
                if vid == session_or_video_id and accs:
                    self.connection.execute(
                        """
                        UPDATE detected_entities
                        SET accessories_json = ?
                        WHERE track_id = ? AND entity_type = 'person' AND frame_id IN (
                            SELECT id FROM video_frames WHERE session_or_video_id = ?
                        )
                        """,
                        (json.dumps(accs, ensure_ascii=False), track_id, session_or_video_id),
                    )
            self.connection.commit()

            agg = self._aggregators.pop(session_or_video_id, None)
            if agg is not None:
                agg.flush()
            self._frame_buffers.pop(session_or_video_id, None)
            for k in list(self._track_identities.keys()):
                if k[0] == session_or_video_id:
                    self._track_identities.pop(k, None)
                    self._track_accessories.pop(k, None)
                    self._track_colors.pop(k, None)
        else:
            for agg in self._aggregators.values():
                agg.flush()
            self._aggregators.clear()
            self._frame_buffers.clear()
            self._track_identities.clear()
            self._track_accessories.clear()
            self._track_colors.clear()

    def reset(self) -> None:
        self.flush()
        self.attribute_extractor.movement_tracker.reset()
