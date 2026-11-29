import json
import sqlite3
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from uuid import uuid4

from backend.ai.threat_detector import ThreatEvent
from backend.app.config import (
    HAZARD_MAX_GAP_SECONDS,
    SNAPSHOTS_DIR,
    resolve_storage_path,
    serialize_storage_path,
)
from backend.app.event_semantics import normalize_event_metadata

SECURITY_EVENT_ALERT_TYPES = {
    "knife_threat": "knife_threat",
    "weapon_drawn": "weapon_drawn",
    "theft": "theft",
    "robbery_backpack": "theft",
    "robbery_phone": "theft",
    "robbery_motorbike": "theft",
    "fighting": "violence",
    "violence": "violence",
    "shooting": "violence",
}
EVENT_ALERT_TYPES = {
    "fire": "fire",
    "smoke": "smoke",
    "explosion": "explosion",
    **SECURITY_EVENT_ALERT_TYPES,
}
EVENT_ALERT_MESSAGES = {
    "fire": "Fire detected",
    "smoke": "Smoke detected",
    "explosion": "Explosion detected",
    "knife_threat": "Knife detected",
    "weapon_drawn": "Firearm detected",
    "theft": "Possible theft interaction detected",
    "robbery_backpack": "Possible theft interaction involving a backpack",
    "robbery_phone": "Possible theft interaction involving a phone or device",
    "robbery_motorbike": "Possible theft interaction involving a vehicle",
    "fighting": "Suspicious physical altercation pattern detected",
    "violence": "Suspicious violence pattern detected",
    "shooting": "Suspicious shooting pattern detected",
}
class HazardEventService:
    """Persist confirmed hazards and mapped security events with live alerts.

    The service never decides whether a frame is hazardous or threatening. It
    only persists already-mapped detector output, keeping model scores intact.
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        session_or_video_id: str,
        camera_id: int | None = None,
        session_id: int | None = None,
        snapshots_dir: Path = SNAPSHOTS_DIR,
        max_gap_seconds: float = HAZARD_MAX_GAP_SECONDS,
        heartbeat_interval_seconds: float = 0.0,
        return_persisted_rows: bool = True,
    ) -> None:
        heartbeat_interval = float(heartbeat_interval_seconds)
        if not isfinite(heartbeat_interval) or heartbeat_interval < 0:
            raise ValueError(
                "Event heartbeat interval must be finite and non-negative"
            )
        self.connection = connection
        self.session_or_video_id = session_or_video_id
        self.camera_id = camera_id
        self.session_id = session_id
        self.snapshots_dir = snapshots_dir
        self.max_gap_seconds = max(0.0, float(max_gap_seconds))
        self.heartbeat_interval_seconds = heartbeat_interval
        self.return_persisted_rows = bool(return_persisted_rows)
        self._states: dict[
            tuple[str, str, int],
            dict,
        ] = {}
        self._next_region_id = 1
        self._alerts_have_security_event_id = self._column_exists(
            "alerts",
            "security_event_id",
        )

    def process(
        self,
        *,
        timestamp_seconds: float,
        threats: list[ThreatEvent],
        frame_jpeg: bytes | None = None,
    ) -> list[dict]:
        timestamp = float(timestamp_seconds)
        self._close_expired(timestamp)
        persisted: list[dict] = []
        original_states = {
            key: dict(state) for key, state in self._states.items()
        }
        original_next_region_id = self._next_region_id
        created_snapshots: list[str] = []
        snapshots_to_delete: list[str] = []
        has_writes = False

        try:
            for threat in threats:
                event_type = str(threat.threat_type.value)
                if event_type not in EVENT_ALERT_TYPES:
                    continue
                label = threat.detected_label or event_type
                key = self._match_state_key(event_type, label, threat)
                state = self._states.get(key) if key is not None else None
                if (
                    state is not None
                    and timestamp - float(state["last_seen"]) <= self.max_gap_seconds
                ):
                    previous_confidence = float(state["confidence"])
                    improved = float(threat.confidence) > previous_confidence
                    confidence = max(previous_confidence, float(threat.confidence))
                    last_persisted_at = float(
                        state.get("last_persisted_at", state["last_seen"])
                    )
                    should_persist = (
                        improved
                        or self.heartbeat_interval_seconds <= 0
                        or timestamp - last_persisted_at
                        >= self.heartbeat_interval_seconds
                    )
                    if not should_persist:
                        state["last_seen"] = timestamp
                        state["confidence"] = confidence
                        state["last_bbox"] = self._bbox_tuple(threat)
                        state["object_track_id"] = self._object_track_id(threat)
                        if self.return_persisted_rows:
                            persisted_row = self._get_event(int(state["event_id"]))
                            persisted_row["_evidence_updated"] = False
                            persisted.append(persisted_row)
                        continue

                    replacement_snapshot = None
                    if improved and frame_jpeg:
                        replacement_snapshot = self._save_snapshot(
                            frame_jpeg,
                            event_type=event_type,
                            timestamp_seconds=timestamp,
                        )
                        created_snapshots.append(replacement_snapshot)
                    replace_evidence = improved and (
                        replacement_snapshot is not None
                        or not state.get("snapshot_path")
                    )
                    new_snapshot_path = (
                        replacement_snapshot
                        if replacement_snapshot is not None
                        else str(state.get("snapshot_path") or "")
                    )
                    new_bbox_json = (
                        self._bbox_json(threat)
                        if replace_evidence
                        else state.get("bbox_json")
                    )
                    new_metadata_json = (
                        self._metadata_json(threat)
                        if replace_evidence
                        else state.get("metadata_json")
                    )
                    new_model_version = (
                        self._model_version(threat)
                        if replace_evidence
                        else state.get("model_version")
                    )
                    old_snapshot_path = str(state.get("snapshot_path") or "")
                    self.connection.execute(
                        """
                        UPDATE security_events
                        SET end_timestamp = ?,
                            confidence = ?,
                            snapshot_path = ?,
                            bbox_json = ?,
                            metadata_json = ?,
                            model_version = ?,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (
                            timestamp,
                            confidence,
                            new_snapshot_path,
                            new_bbox_json,
                            new_metadata_json,
                            new_model_version,
                            int(state["event_id"]),
                        ),
                    )
                    has_writes = True
                    if self._alerts_have_security_event_id:
                        if replacement_snapshot is not None:
                            self.connection.execute(
                                """
                                UPDATE alerts
                                SET confidence = ?, snapshot_path = ?
                                WHERE security_event_id = ?
                                """,
                                (
                                    confidence,
                                    new_snapshot_path,
                                    int(state["event_id"]),
                                ),
                            )
                        else:
                            self.connection.execute(
                                """
                                UPDATE alerts
                                SET confidence = ?
                                WHERE security_event_id = ?
                                """,
                                (confidence, int(state["event_id"])),
                            )
                    state["last_seen"] = timestamp
                    state["last_persisted_at"] = timestamp
                    state["confidence"] = confidence
                    state["last_bbox"] = self._bbox_tuple(threat)
                    state["snapshot_path"] = new_snapshot_path
                    state["bbox_json"] = new_bbox_json
                    state["metadata_json"] = new_metadata_json
                    state["model_version"] = new_model_version
                    state["object_track_id"] = self._object_track_id(threat)
                    if (
                        replacement_snapshot is not None
                        and old_snapshot_path
                        and old_snapshot_path != replacement_snapshot
                    ):
                        snapshots_to_delete.append(old_snapshot_path)
                    if self.return_persisted_rows:
                        persisted_row = self._get_event(int(state["event_id"]))
                        persisted_row["_evidence_updated"] = bool(replace_evidence)
                        persisted.append(persisted_row)
                    continue

                if key is None:
                    key = (event_type, label, self._next_region_id)
                    self._next_region_id += 1

                snapshot_path = ""
                if frame_jpeg:
                    snapshot_path = self._save_snapshot(
                        frame_jpeg,
                        event_type=event_type,
                        timestamp_seconds=timestamp,
                    )
                    created_snapshots.append(snapshot_path)

                bbox_json = self._bbox_json(threat)
                model_version = self._model_version(threat)
                metadata_json = self._metadata_json(threat)
                cursor = self.connection.execute(
                    """
                    INSERT INTO security_events (
                        session_or_video_id, camera_id, event_type,
                        start_timestamp, end_timestamp, confidence,
                        primary_frame_id, snapshot_path, clip_path,
                        actor_track_ids_json, object_labels_json,
                        bbox_json, metadata_json, model_version, status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL, '[]', ?, ?, ?, ?, 'open')
                    """,
                    (
                        self.session_or_video_id,
                        self.camera_id,
                        event_type,
                        timestamp,
                        timestamp,
                        float(threat.confidence),
                        snapshot_path,
                        json.dumps([label], ensure_ascii=False),
                        bbox_json,
                        metadata_json,
                        model_version,
                    ),
                )
                event_id = int(cursor.lastrowid)
                if (
                    self.session_id is not None
                    and self.camera_id is not None
                    and snapshot_path
                ):
                    self._insert_alert(
                        event_id=event_id,
                        event_type=event_type,
                        confidence=float(threat.confidence),
                        snapshot_path=snapshot_path,
                    )
                has_writes = True

                self._states[key] = {
                    "event_id": event_id,
                    "last_seen": timestamp,
                    "last_persisted_at": timestamp,
                    "confidence": float(threat.confidence),
                    "last_bbox": self._bbox_tuple(threat),
                    "snapshot_path": snapshot_path,
                    "bbox_json": bbox_json,
                    "metadata_json": metadata_json,
                    "model_version": model_version,
                    "object_track_id": self._object_track_id(threat),
                }
                if self.return_persisted_rows:
                    persisted_row = self._get_event(event_id)
                    persisted_row["_evidence_updated"] = True
                    persisted.append(persisted_row)

            if has_writes:
                self.connection.commit()
        except Exception:
            self.connection.rollback()
            self._states = original_states
            self._next_region_id = original_next_region_id
            for stored_path in created_snapshots:
                self._delete_snapshot(stored_path)
            raise

        for stored_path in snapshots_to_delete:
            self._delete_snapshot_if_unreferenced(stored_path)
        return persisted

    def _close_expired(self, timestamp_seconds: float) -> None:
        expired = [
            key
            for key, state in self._states.items()
            if timestamp_seconds - float(state["last_seen"]) > self.max_gap_seconds
        ]
        if not expired:
            return
        for key in expired:
            state = self._states.pop(key)
            self.connection.execute(
                """
                UPDATE security_events
                SET status = 'closed', updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (int(state["event_id"]),),
            )
        self.connection.commit()

    def flush(self) -> None:
        event_ids = [int(state["event_id"]) for state in self._states.values()]
        if event_ids:
            placeholders = ",".join("?" for _ in event_ids)
            self.connection.execute(
                f"""
                UPDATE security_events
                SET status = 'closed', updated_at = CURRENT_TIMESTAMP
                WHERE id IN ({placeholders})
                """,
                event_ids,
            )
            self.connection.commit()
        self._states.clear()

    def _insert_alert(
        self,
        *,
        event_id: int,
        event_type: str,
        confidence: float,
        snapshot_path: str,
    ) -> None:
        alert_type = EVENT_ALERT_TYPES[event_type]
        message = EVENT_ALERT_MESSAGES[event_type]
        created_at = datetime.now(UTC).isoformat()
        if self._alerts_have_security_event_id:
            self.connection.execute(
                """
                INSERT INTO alerts (
                    session_id, camera_id, detection_log_id, member_id,
                    security_event_id, alert_type, message, confidence,
                    snapshot_path, created_at
                )
                VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.session_id,
                    self.camera_id,
                    event_id,
                    alert_type,
                    message,
                    confidence,
                    snapshot_path,
                    created_at,
                ),
            )
            return
        self.connection.execute(
            """
            INSERT INTO alerts (
                session_id, camera_id, detection_log_id, member_id,
                alert_type, message, confidence, snapshot_path, created_at
            )
            VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?)
            """,
            (
                self.session_id,
                self.camera_id,
                alert_type,
                message,
                confidence,
                snapshot_path,
                created_at,
            ),
        )

    def _get_event(self, event_id: int) -> dict:
        row = self.connection.execute(
            "SELECT * FROM security_events WHERE id = ?",
            (event_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"Persisted security event {event_id} not found")
        return dict(row)

    @staticmethod
    def _metadata_json(threat: ThreatEvent) -> str:
        metadata = dict(threat.metadata or {})
        event_type = str(threat.threat_type.value)
        metadata.update(
            {
                "description": threat.description_en,
                "detected_label": threat.detected_label,
                "model_name": threat.model_name,
            }
        )
        metadata = normalize_event_metadata(event_type, metadata)
        semantic = metadata.get("semantic_level")
        if semantic is None and event_type in SECURITY_EVENT_ALERT_TYPES:
            metadata["event_semantics"] = "detected_threat"
            metadata["semantic_level"] = "detected_threat"
        return json.dumps(metadata, ensure_ascii=False)

    @staticmethod
    def _model_version(threat: ThreatEvent) -> str:
        return (
            threat.model_version
            or threat.model_name
            or "hazard-model"
        )

    @staticmethod
    def _bbox_tuple(
        threat: ThreatEvent,
    ) -> tuple[int, int, int, int] | None:
        box = threat.bounding_box
        if box is None:
            return None
        return (box.x1, box.y1, box.x2, box.y2)

    @classmethod
    def _bbox_json(cls, threat: ThreatEvent) -> str | None:
        bbox = cls._bbox_tuple(threat)
        return json.dumps(list(bbox)) if bbox is not None else None

    def _save_snapshot(
        self,
        content: bytes,
        *,
        event_type: str,
        timestamp_seconds: float,
    ) -> str:
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        filename = (
            f"hazard_{event_type}_{int(timestamp_seconds * 1000)}_"
            f"{uuid4().hex}.jpg"
        )
        target = self.snapshots_dir / filename
        temporary = target.with_suffix(".tmp")
        try:
            temporary.write_bytes(content)
            temporary.replace(target)
        finally:
            if temporary.exists():
                temporary.unlink()
        return serialize_storage_path(target)

    @staticmethod
    def _delete_snapshot(stored_path: str) -> None:
        from backend.app.config import resolve_storage_path

        path = resolve_storage_path(stored_path)
        try:
            if path.exists() and path.is_file():
                path.unlink()
        except OSError:
            pass

    def _column_exists(self, table: str, column: str) -> bool:
        return any(
            str(row[1]) == column
            for row in self.connection.execute(f"PRAGMA table_info({table})").fetchall()
        )

    def _match_state_key(
        self,
        event_type: str,
        label: str,
        threat: ThreatEvent,
    ) -> tuple[str, str, int] | None:
        object_track_id = self._object_track_id(threat)
        if object_track_id is not None:
            return next(
                (
                    key
                    for key, state in self._states.items()
                    if key[:2] == (event_type, label)
                    and state.get("object_track_id") == object_track_id
                ),
                None,
            )
        bbox = self._bbox_tuple(threat)
        best_key = None
        best_score = 0.0
        for key, state in self._states.items():
            if key[0] != event_type or key[1] != label:
                continue
            state_bbox = state.get("last_bbox")
            if bbox is None and state_bbox is None:
                return key
            score = self._bbox_association_score(bbox, state_bbox)
            if score > best_score:
                best_key = key
                best_score = score
        return best_key if best_score > 0 else None

    @staticmethod
    def _object_track_id(threat: ThreatEvent) -> int | None:
        raw_track_id = (threat.metadata or {}).get("object_track_id")
        if raw_track_id is None:
            return None
        try:
            return int(raw_track_id)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _bbox_association_score(
        first: tuple[int, int, int, int] | None,
        second: tuple[int, int, int, int] | None,
    ) -> float:
        if first is None or second is None:
            return 1.0 if first is None and second is None else 0.0
        ax1, ay1, ax2, ay2 = first
        bx1, by1, bx2, by2 = second
        ix1 = max(ax1, bx1)
        iy1 = max(ay1, by1)
        ix2 = min(ax2, bx2)
        iy2 = min(ay2, by2)
        intersection = max(0, ix2 - ix1) * max(0, iy2 - iy1)
        area_a = max(1, (ax2 - ax1) * (ay2 - ay1))
        area_b = max(1, (bx2 - bx1) * (by2 - by1))
        union = max(1, area_a + area_b - intersection)
        iou = intersection / union
        if iou >= 0.10:
            return 2.0 + iou

        acx = (ax1 + ax2) / 2.0
        acy = (ay1 + ay2) / 2.0
        bcx = (bx1 + bx2) / 2.0
        bcy = (by1 + by2) / 2.0
        distance = ((acx - bcx) ** 2 + (acy - bcy) ** 2) ** 0.5
        scale = max(
            ax2 - ax1,
            ay2 - ay1,
            bx2 - bx1,
            by2 - by1,
            1,
        )
        max_distance = scale * 0.75
        if distance <= max_distance:
            return 1.0 - distance / max_distance
        return 0.0

    def _delete_snapshot_if_unreferenced(self, stored_path: str) -> bool:
        if not stored_path:
            return False
        counts = []
        for table in ("detection_logs", "alerts", "security_events", "qa_evidences"):
            row = self.connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE snapshot_path = ?",
                (stored_path,),
            ).fetchone()
            counts.append(int(row[0]))
        if any(counts):
            return False
        path = resolve_storage_path(stored_path)
        try:
            if (
                path.is_relative_to(self.snapshots_dir.resolve())
                and path.exists()
                and path.is_file()
            ):
                path.unlink()
                return True
        except OSError:
            return False
        return False

    @classmethod
    def delete_for_source(
        cls,
        connection: sqlite3.Connection,
        *,
        session_or_video_id: str,
        snapshots_dir: Path = SNAPSHOTS_DIR,
    ) -> int:
        rows = connection.execute(
            """
            SELECT id, snapshot_path
            FROM security_events
            WHERE session_or_video_id = ?
            """,
            (session_or_video_id,),
        ).fetchall()
        if not rows:
            return 0
        event_ids = [int(row["id"]) for row in rows]
        snapshot_paths = {
            str(row["snapshot_path"])
            for row in rows
            if row["snapshot_path"]
        }
        placeholders = ",".join("?" for _ in event_ids)
        has_security_event_id = any(
            str(row[1]) == "security_event_id"
            for row in connection.execute("PRAGMA table_info(alerts)").fetchall()
        )
        try:
            if has_security_event_id:
                connection.execute(
                    f"DELETE FROM alerts WHERE security_event_id IN ({placeholders})",
                    event_ids,
                )
            connection.execute(
                f"DELETE FROM security_events WHERE id IN ({placeholders})",
                event_ids,
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        helper = cls(
            connection,
            session_or_video_id=session_or_video_id,
            snapshots_dir=snapshots_dir,
        )
        for stored_path in snapshot_paths:
            helper._delete_snapshot_if_unreferenced(stored_path)
        return len(event_ids)
