import re
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np

from backend.ai.contracts import ActiveZoneViolation, FrameAnalysis, TrackAnalysis
from backend.ai.threat_detector import ThreatAndObjectDetector
from backend.app.config import (
    ALERT_COOLDOWN_SECONDS,
    LIVE_SNAPSHOTS_DIR,
    RESTRICTED_ZONE_ALERT_COOLDOWN_SECONDS,
    RESTRICTED_ZONE_DWELL_SECONDS,
    SNAPSHOTS_DIR,
    UNKNOWN_CONFIRMATION_FRAMES,
    serialize_storage_path,
)
from backend.app.models import AlertType, DetectionStatus
from backend.services.zone_service import RestrictedZone


# Mapping AlertType / ThreatType → subfolder name inside each camera directory
_ALERT_TYPE_FOLDER: dict[str, str] = {
    AlertType.UNKNOWN_PERSON.value: "known",
    "known": "known",
    AlertType.RESTRICTED_AREA.value: "restricted_area",
    AlertType.LOITERING.value: "loitering",
    AlertType.KNIFE_THREAT.value: "knife_threat",
    AlertType.WEAPON_DRAWN.value: "weapon_drawn",
    "shooting": "weapon_drawn",
    AlertType.FIRE_SMOKE.value: "fire_smoke",
    AlertType.THEFT.value: "robbery",
    "robbery_motorbike": "robbery",
    "robbery_backpack": "robbery",
    "robbery_phone": "robbery",
    AlertType.VIOLENCE.value: "fighting",
    "fighting": "fighting",
}

CAMERA_ALERT_FOLDERS: tuple[str, ...] = (
    "known",
    "restricted_area",
    "fighting",
    "loitering",
    "knife_threat",
    "weapon_drawn",
    "fire_smoke",
    "robbery",
)


def _sanitize_camera_name(name: str) -> str:
    """Convert camera name to a safe filesystem directory name."""
    sanitized = re.sub(r"[^\w\-. ]", "_", name).strip()
    return sanitized or "unnamed_camera"


def camera_snapshot_dir(
    camera_id: int,
    camera_name: str = "",
    *,
    live_snapshots_dir: Path = LIVE_SNAPSHOTS_DIR,
) -> Path:
    """Return the dedicated snapshot directory for a camera stream."""
    folder = (
        f"camera_{camera_id}_{_sanitize_camera_name(camera_name)}"
        if camera_name
        else f"camera_{camera_id}"
    )
    return live_snapshots_dir / folder


def ensure_camera_alert_dirs(camera_dir: Path) -> None:
    """Pre-create all standard alert subfolders inside a camera directory."""
    for folder in CAMERA_ALERT_FOLDERS:
        (camera_dir / folder).mkdir(parents=True, exist_ok=True)


def delete_camera_snapshots(
    camera_id: int,
    camera_name: str = "",
    *,
    live_snapshots_dir: Path = LIVE_SNAPSHOTS_DIR,
) -> bool:
    """Delete the entire snapshot directory for a camera stream."""
    target = camera_snapshot_dir(
        camera_id,
        camera_name,
        live_snapshots_dir=live_snapshots_dir,
    )
    if target.exists() and target.is_dir():
        shutil.rmtree(target)
        return True
    return False


@dataclass
class _ZoneDwellState:
    entered_at: float
    zone: RestrictedZone
    restricted_alert_recorded: bool = False
    loitering_alert_recorded: bool = False


@dataclass
class _TrackEventState:
    unknown_streak: int = 0
    last_log_key: tuple[str, int | None] | None = None
    last_alert_at: float | None = None
    last_seen_at: float | None = None
    unknown_alert_recorded: bool = False
    zone_dwell: dict[int, _ZoneDwellState] | None = None


@dataclass(frozen=True)
class PersistedAlertEvent:
    alert_id: int
    detection_log_id: int
    track_id: int
    snapshot_path: str
    alert_type: AlertType = AlertType.UNKNOWN_PERSON


class LiveEventRecorder:
    """Persist selected events from live mode only."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: int,
        camera_id: int,
        camera_name: str = "",
        snapshots_dir: Path = SNAPSHOTS_DIR,
        live_snapshots_dir: Path = LIVE_SNAPSHOTS_DIR,
        unknown_confirmation_frames: int = UNKNOWN_CONFIRMATION_FRAMES,
        alert_cooldown_seconds: float = ALERT_COOLDOWN_SECONDS,
        restricted_zones: list[RestrictedZone] | None = None,
        restricted_zone_dwell_seconds: float = RESTRICTED_ZONE_DWELL_SECONDS,
        restricted_zone_alert_cooldown_seconds: float = (
            RESTRICTED_ZONE_ALERT_COOLDOWN_SECONDS
        ),
    ) -> None:
        if unknown_confirmation_frames <= 0:
            raise ValueError("Unknown confirmation frames must be positive")
        if alert_cooldown_seconds < 0:
            raise ValueError("Alert cooldown cannot be negative")
        if restricted_zone_dwell_seconds < 0:
            raise ValueError("Restricted-zone dwell time cannot be negative")
        if restricted_zone_alert_cooldown_seconds < 0:
            raise ValueError("Restricted-zone cooldown cannot be negative")
        self.connection = connection
        self.session_id = session_id
        self.camera_id = camera_id
        self.camera_name = camera_name
        self.snapshots_dir = snapshots_dir
        self.live_snapshots_dir = live_snapshots_dir
        self.unknown_confirmation_frames = unknown_confirmation_frames
        self.alert_cooldown_seconds = alert_cooldown_seconds
        self.restricted_zones = restricted_zones or []
        self.restricted_zone_dwell_seconds = restricted_zone_dwell_seconds
        self.restricted_zone_alert_cooldown_seconds = (
            restricted_zone_alert_cooldown_seconds
        )
        self.track_state_ttl_seconds = max(alert_cooldown_seconds, 1.0)
        self._track_states: dict[int, _TrackEventState] = {}
        self._threat_last_alert_at: dict[str, float] = {}

        # Pre-compute and initialize the camera-specific snapshot base directory
        self._camera_snapshot_base = camera_snapshot_dir(
            self.camera_id,
            self.camera_name,
            live_snapshots_dir=self.live_snapshots_dir,
        )
        ensure_camera_alert_dirs(self._camera_snapshot_base)

    def process(
        self,
        analysis: FrameAnalysis,
        annotated_frame_jpeg: bytes,
    ) -> list[PersistedAlertEvent]:
        pending_logs: list[TrackAnalysis] = []
        pending_alerts: list[tuple[TrackAnalysis, AlertType, str]] = []
        stale_track_ids = [
            track_id
            for track_id, state in self._track_states.items()
            if state.last_seen_at is not None
            and analysis.timestamp_seconds - state.last_seen_at
            >= self.track_state_ttl_seconds
        ]
        for track_id in stale_track_ids:
            self._track_states.pop(track_id, None)

        visible_track_ids = {track.track_id for track in analysis.tracks}
        for track_id, state in self._track_states.items():
            if track_id not in visible_track_ids:
                state.zone_dwell = None
                state.unknown_streak = 0

        for track in analysis.tracks:
            state = self._track_states.setdefault(
                track.track_id,
                _TrackEventState(),
            )
            state.last_seen_at = analysis.timestamp_seconds
            if (
                track.status is DetectionStatus.KNOWN
                and track.member_id is not None
            ):
                state.unknown_streak = 0
                state.unknown_alert_recorded = False
                state.zone_dwell = None
                key = (DetectionStatus.KNOWN.value, track.member_id)
                if state.last_log_key != key:
                    pending_logs.append(track)
                continue

            if track.status is DetectionStatus.UNKNOWN:
                state.unknown_streak += 1
                if state.unknown_streak < self.unknown_confirmation_frames:
                    state.zone_dwell = None
                    continue
                if not state.unknown_alert_recorded and self._unknown_alert_due(
                    state, analysis.timestamp_seconds
                ):
                    pending_logs.append(track)
                    pending_alerts.append(
                        (
                            track,
                            AlertType.UNKNOWN_PERSON,
                            "Unknown person detected",
                        )
                    )
            # A previously confirmed unknown track remains eligible for zone
            # monitoring even when its face is temporarily unavailable. A
            # low-quality track alone is not sufficient to establish identity.
            if state.unknown_streak >= self.unknown_confirmation_frames:
                self._collect_restricted_zone_alerts(
                    analysis,
                    track,
                    state,
                    pending_logs,
                    pending_alerts,
                )
            else:
                state.zone_dwell = None

        if not pending_logs:
            return []

        # Group alerts by type to save snapshots into type-specific folders
        snapshot_by_type: dict[str, str] = {}
        if pending_alerts:
            for _, alert_type, _ in pending_alerts:
                type_key = alert_type.value
                if type_key not in snapshot_by_type:
                    snapshot_by_type[type_key] = self._save_snapshot(
                        annotated_frame_jpeg,
                        analysis,
                        alert_type=alert_type,
                    )

        persisted_alerts: list[PersistedAlertEvent] = []
        detected_at = datetime.now(timezone.utc).isoformat()
        try:
            for track in pending_logs:
                track_alerts = [
                    alert
                    for alert in pending_alerts
                    if alert[0] is track
                ]
                if not track_alerts:
                    known_snapshot_path = None
                    if track.status is DetectionStatus.KNOWN:
                        known_snapshot_path = self._save_snapshot(
                            annotated_frame_jpeg,
                            analysis,
                            alert_type="known",
                        )
                    self._insert_detection_log(track, known_snapshot_path, detected_at)
                    continue

                if not snapshot_by_type:
                    continue

                for _, alert_type, message in track_alerts:
                    type_key = alert_type.value
                    snapshot_path = snapshot_by_type.get(type_key)
                    if snapshot_path is None:
                        continue
                    detection_log_id = self._insert_detection_log(
                        track,
                        snapshot_path,
                        detected_at,
                    )
                    alert_cursor = self.connection.execute(
                        """
                        INSERT INTO alerts (
                            session_id,
                            camera_id,
                            detection_log_id,
                            member_id,
                            alert_type,
                            message,
                            confidence,
                            snapshot_path,
                            created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            self.session_id,
                            self.camera_id,
                            detection_log_id,
                            None,
                            alert_type.value,
                            message,
                            track.similarity,
                            snapshot_path,
                            detected_at,
                        ),
                    )
                    persisted_alerts.append(
                        PersistedAlertEvent(
                            alert_id=int(alert_cursor.lastrowid),
                            detection_log_id=detection_log_id,
                            track_id=track.track_id,
                            snapshot_path=snapshot_path,
                            alert_type=alert_type,
                        )
                    )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            for sp in snapshot_by_type.values():
                self._delete_snapshot(sp)
            raise

        for track in pending_logs:
            state = self._track_states[track.track_id]
            state.last_log_key = (track.status.value, track.member_id)
            track_alert_types = {
                alert_type
                for pending_track, alert_type, _ in pending_alerts
                if pending_track is track
            }
            if AlertType.UNKNOWN_PERSON in track_alert_types:
                state.last_alert_at = analysis.timestamp_seconds
                state.unknown_alert_recorded = True
        return persisted_alerts

    def active_zone_violations(self) -> tuple[ActiveZoneViolation, ...]:
        """Current confirmed violations, not just newly persisted alerts."""
        zones = {zone.id: zone for zone in self.restricted_zones
                 if zone.is_active and zone.camera_id == self.camera_id}
        violations = []
        for track_id, state in self._track_states.items():
            for zone_id, dwell in (state.zone_dwell or {}).items():
                zone = zones.get(zone_id)
                if zone is None or zone.points != dwell.zone.points:
                    continue
                if not dwell.restricted_alert_recorded:
                    continue
                violations.append(ActiveZoneViolation(
                    track_id=track_id,
                    zone_id=zone_id,
                    zone_name=zone.name,
                    alert_type=(AlertType.LOITERING if dwell.loitering_alert_recorded
                                else AlertType.RESTRICTED_AREA),
                ))
        return tuple(violations)

    def _insert_detection_log(
        self,
        track: TrackAnalysis,
        snapshot_path: str | None,
        detected_at: str,
    ) -> int:
        cursor = self.connection.execute(
            """
            INSERT INTO detection_logs (
                session_id,
                camera_id,
                member_id,
                track_id,
                status,
                confidence,
                snapshot_path,
                detected_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.session_id,
                self.camera_id,
                track.member_id,
                track.track_id,
                track.status.value,
                track.similarity,
                snapshot_path,
                detected_at,
            ),
        )
        return int(cursor.lastrowid)

    def _unknown_alert_due(
        self,
        state: _TrackEventState,
        timestamp_seconds: float,
    ) -> bool:
        return (
            state.last_alert_at is None
            or timestamp_seconds - state.last_alert_at
            >= self.alert_cooldown_seconds
        )

    def _collect_restricted_zone_alerts(
        self,
        analysis: FrameAnalysis,
        track: TrackAnalysis,
        state: _TrackEventState,
        pending_logs: list[TrackAnalysis],
        pending_alerts: list[tuple[TrackAnalysis, AlertType, str]],
    ) -> None:
        if not self.restricted_zones:
            state.zone_dwell = None
            return

        state.zone_dwell = state.zone_dwell or {}
        timestamp = analysis.timestamp_seconds
        active_zone_ids: set[int] = set()
        for zone in self.restricted_zones:
            if not zone.is_active or zone.camera_id != self.camera_id:
                continue
            if not self._track_overlaps_zone(track, zone):
                continue
            active_zone_ids.add(zone.id)
            dwell = state.zone_dwell.get(zone.id)
            if dwell is None or dwell.zone.points != zone.points:
                dwell = _ZoneDwellState(entered_at=timestamp, zone=zone)
                state.zone_dwell[zone.id] = dwell
            dwell_time = timestamp - dwell.entered_at
            if dwell_time < self.restricted_zone_dwell_seconds:
                continue
            # Each stage is emitted once per continuous visit. A loitering
            # escalation is a different event, not a repeated entry alert.
            if not dwell.restricted_alert_recorded:
                if track not in pending_logs:
                    pending_logs.append(track)
                pending_alerts.append((
                    track, AlertType.RESTRICTED_AREA,
                    f"Unknown person entered {zone.name}",
                ))
                dwell.restricted_alert_recorded = True
            if (
                not dwell.loitering_alert_recorded
                and dwell_time >= self.restricted_zone_dwell_seconds * 1.5
            ):
                if track not in pending_logs:
                    pending_logs.append(track)
                pending_alerts.append((
                    track, AlertType.LOITERING,
                    f"Phát hiện người lảng vảng tại {zone.name} ({dwell_time:.1f}s)",
                ))
                dwell.loitering_alert_recorded = True

        for zone_id in list(state.zone_dwell):
            if zone_id not in active_zone_ids:
                state.zone_dwell.pop(zone_id, None)

    @staticmethod
    def _track_overlaps_zone(track: TrackAnalysis, zone: RestrictedZone) -> bool:
        box = track.bounding_box
        x_values = (
            box.x1,
            (box.x1 + box.x2) // 2,
            box.x2,
        )
        y_values = (
            box.y1,
            (box.y1 + box.y2) // 2,
            box.y2,
        )
        sample_points = tuple((x, y) for x in x_values for y in y_values)
        if any(
            LiveEventRecorder._point_in_zone(point, zone)
            for point in sample_points
        ):
            return True

        return any(
            box.x1 <= point.x <= box.x2 and box.y1 <= point.y <= box.y2
            for point in zone.points
        )

    @staticmethod
    def _point_in_zone(point: tuple[int, int], zone: RestrictedZone) -> bool:
        contour = np.array(
            [[zone_point.x, zone_point.y] for zone_point in zone.points],
            dtype=np.int32,
        )
        return cv2.pointPolygonTest(contour, point, False) >= 0

    def _save_snapshot(
        self,
        content: bytes,
        analysis: FrameAnalysis,
        *,
        alert_type: AlertType | str | None = None,
    ) -> str:
        if not content:
            raise ValueError("Annotated snapshot cannot be empty")

        # Determine target directory based on camera directory and alert type
        if alert_type is not None:
            raw_type = alert_type.value if isinstance(alert_type, AlertType) else str(alert_type)
            folder_name = _ALERT_TYPE_FOLDER.get(raw_type, raw_type)
            target_dir = self._camera_snapshot_base / folder_name
        else:
            target_dir = self._camera_snapshot_base

        target_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        filename = (
            f"session_{self.session_id}_frame_{analysis.frame_index}_"
            f"{timestamp}_{uuid4().hex}.jpg"
        )
        target = target_dir / filename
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

    def process_threats(
        self,
        threat_events: list,
        analysis: FrameAnalysis,
        annotated_frame_jpeg: bytes,
    ) -> list[int]:
        """Persist live VideoMAE / YOLO threat alerts into per-camera alert folders."""
        if not threat_events or not annotated_frame_jpeg:
            return []

        _THREAT_TO_ALERT: dict[str, AlertType] = {
            "knife_threat": AlertType.KNIFE_THREAT,
            "weapon_drawn": AlertType.WEAPON_DRAWN,
            "shooting": AlertType.WEAPON_DRAWN,
            "fire_smoke": AlertType.FIRE_SMOKE,
            "theft": AlertType.THEFT,
            "robbery_motorbike": AlertType.THEFT,
            "robbery_backpack": AlertType.THEFT,
            "robbery_phone": AlertType.THEFT,
            "violence": AlertType.VIOLENCE,
            "fighting": AlertType.VIOLENCE,
        }

        now_ts = analysis.timestamp_seconds
        pending: list[tuple[str, AlertType, float, str]] = []
        for threat in threat_events:
            raw_type = getattr(threat.threat_type, "value", str(threat.threat_type))
            alert_type = _THREAT_TO_ALERT.get(raw_type)
            if alert_type is None:
                continue
            last_at = self._threat_last_alert_at.get(raw_type)
            if last_at is not None and now_ts - last_at < self.alert_cooldown_seconds:
                continue
            self._threat_last_alert_at[raw_type] = now_ts
            msg = str(getattr(threat, "description_en", "") or raw_type)
            pending.append((raw_type, alert_type, float(threat.confidence), msg))

        if not pending:
            return []

        detected_at = datetime.now(timezone.utc).isoformat()
        snapshot_by_raw_type: dict[str, str] = {}
        alert_ids: list[int] = []
        try:
            for raw_type, _, _, _ in pending:
                if raw_type not in snapshot_by_raw_type:
                    snapshot_by_raw_type[raw_type] = self._save_snapshot(
                        annotated_frame_jpeg,
                        analysis,
                        alert_type=raw_type,
                    )
            for raw_type, alert_type, conf, msg in pending:
                cursor = self.connection.execute(
                    """
                    INSERT INTO alerts (
                        session_id, camera_id, detection_log_id, member_id,
                        alert_type, message, confidence, snapshot_path, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.session_id,
                        self.camera_id,
                        None,
                        None,
                        alert_type.value,
                        msg,
                        conf,
                        snapshot_by_raw_type[raw_type],
                        detected_at,
                    ),
                )
                alert_ids.append(int(cursor.lastrowid))
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            for sp in snapshot_by_raw_type.values():
                self._delete_snapshot(sp)
            raise
        return alert_ids
