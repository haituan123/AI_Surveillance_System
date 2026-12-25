import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.ai.contracts import (
    BoundingBox,
    FrameAnalysis,
    TrackAnalysis,
)
from backend.app.database import create_schema
from backend.app.models import DetectionStatus
from backend.services.live_event_service import LiveEventRecorder
from backend.services.zone_service import RestrictedZone, ZonePoint


def make_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    create_schema(connection)
    return connection


def make_track(
    *,
    track_id=1,
    status=DetectionStatus.UNKNOWN,
    member_id=None,
    similarity=0.20,
    bounding_box=BoundingBox(1, 1, 10, 12),
):
    return TrackAnalysis(
        track_id=track_id,
        bounding_box=bounding_box,
        person_confidence=0.9,
        status=status,
        member_id=member_id,
        similarity=similarity,
        face_confidence=0.92,
    )


def make_analysis(frame_index, timestamp, *tracks):
    return FrameAnalysis(
        frame_index=frame_index,
        timestamp_seconds=timestamp,
        width=20,
        height=16,
        tracks=tuple(tracks),
    )


class LiveEventRecorderTestCase(unittest.TestCase):
    def setUp(self):
        self.connection = make_connection()
        self.addCleanup(self.connection.close)
        camera = self.connection.execute(
            "INSERT INTO cameras (name, source) VALUES (?, ?)",
            ("Laptop Webcam", "0"),
        )
        session = self.connection.execute(
            """
            INSERT INTO surveillance_sessions (camera_id)
            VALUES (?)
            """,
            (camera.lastrowid,),
        )
        member = self.connection.execute(
            "INSERT INTO people (name) VALUES (?)",
            ("Known Member",),
        )
        self.connection.commit()
        self.camera_id = int(camera.lastrowid)
        self.session_id = int(session.lastrowid)
        self.member_id = int(member.lastrowid)
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.snapshots_dir = Path(self.temporary_directory.name)

    def recorder(self, *, confirmation=3, cooldown=10):
        return LiveEventRecorder(
            self.connection,
            session_id=self.session_id,
            camera_id=self.camera_id,
            snapshots_dir=self.snapshots_dir,
            live_snapshots_dir=self.snapshots_dir,
            unknown_confirmation_frames=confirmation,
            alert_cooldown_seconds=cooldown,
        )

    def counts(self):
        logs = self.connection.execute(
            "SELECT COUNT(*) FROM detection_logs"
        ).fetchone()[0]
        alerts = self.connection.execute(
            "SELECT COUNT(*) FROM alerts"
        ).fetchone()[0]
        return logs, alerts

    def test_known_identity_is_logged_once_until_it_changes(self):
        recorder = self.recorder()
        known = make_track(
            status=DetectionStatus.KNOWN,
            member_id=self.member_id,
            similarity=0.78,
        )

        recorder.process(make_analysis(0, 0.0, known), b"jpeg")
        recorder.process(make_analysis(1, 0.1, known), b"jpeg")

        self.assertEqual(self.counts(), (1, 0))
        row = self.connection.execute(
            "SELECT status, member_id, snapshot_path FROM detection_logs"
        ).fetchone()
        self.assertEqual(row["status"], "known")
        self.assertEqual(row["member_id"], self.member_id)
        self.assertIsNotNone(row["snapshot_path"])
        self.assertEqual(len(list(self.snapshots_dir.rglob("*.jpg"))), 1)

    def test_unknown_requires_confirmation_and_alerts_once_per_visible_track(self):
        recorder = self.recorder(confirmation=3, cooldown=10)
        unknown = make_track()

        self.assertEqual(
            recorder.process(make_analysis(0, 0.0, unknown), b"jpeg-0"),
            [],
        )
        self.assertEqual(
            recorder.process(make_analysis(1, 1.0, unknown), b"jpeg-1"),
            [],
        )
        first = recorder.process(
            make_analysis(2, 2.0, unknown),
            b"jpeg-2",
        )
        within_cooldown = recorder.process(
            make_analysis(3, 5.0, unknown),
            b"jpeg-3",
        )
        repeated_after_cooldown = recorder.process(
            make_analysis(4, 12.0, unknown),
            b"jpeg-4",
        )

        self.assertEqual(len(first), 1)
        self.assertEqual(within_cooldown, [])
        self.assertEqual(repeated_after_cooldown, [])
        self.assertEqual(self.counts(), (1, 1))
        self.assertEqual(len(list(self.snapshots_dir.rglob("*.jpg"))), 1)

    def test_unknown_track_can_alert_again_after_it_disappears(self):
        recorder = self.recorder(confirmation=1, cooldown=3)
        unknown = make_track()

        first = recorder.process(make_analysis(0, 0.0, unknown), b"jpeg-0")
        recorder.process(make_analysis(1, 1.0), b"jpeg-1")
        second = recorder.process(make_analysis(2, 4.0, unknown), b"jpeg-2")

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(self.counts(), (2, 2))

    def test_low_quality_frame_does_not_increment_unknown_streak(self):
        recorder = self.recorder(confirmation=3)
        unknown = make_track()
        low_quality = make_track(
            status=DetectionStatus.LOW_QUALITY,
            similarity=None,
        )

        recorder.process(make_analysis(0, 0.0, unknown), b"jpeg")
        recorder.process(make_analysis(1, 1.0, low_quality), b"jpeg")
        recorder.process(make_analysis(2, 2.0, unknown), b"jpeg")

        self.assertEqual(self.counts(), (0, 0))

        recorder.process(make_analysis(3, 3.0, unknown), b"jpeg")
        self.assertEqual(self.counts(), (1, 1))

    def test_simultaneous_unknown_alerts_share_one_snapshot(self):
        recorder = self.recorder(confirmation=1)
        events = recorder.process(
            make_analysis(
                0,
                0.0,
                make_track(track_id=1),
                make_track(track_id=2),
            ),
            b"same-frame",
        )

        self.assertEqual(len(events), 2)
        self.assertEqual(self.counts(), (2, 2))
        self.assertEqual(
            len({event.snapshot_path for event in events}),
            1,
        )
        self.assertEqual(len(list(self.snapshots_dir.rglob("*.jpg"))), 1)

    def test_database_failure_removes_new_snapshot(self):
        recorder = LiveEventRecorder(
            self.connection,
            session_id=999,
            camera_id=self.camera_id,
            snapshots_dir=self.snapshots_dir,
            live_snapshots_dir=self.snapshots_dir,
            unknown_confirmation_frames=1,
        )

        with self.assertRaises(sqlite3.IntegrityError):
            recorder.process(
                make_analysis(0, 0.0, make_track()),
                b"temporary-snapshot",
            )

        self.assertEqual(list(self.snapshots_dir.rglob("*.jpg")), [])
        self.assertEqual(self.counts(), (0, 0))

    def test_unknown_lingering_in_restricted_zone_creates_alert(self):
        zone = RestrictedZone(
            id=7,
            camera_id=self.camera_id,
            name="Storage",
            points=(
                ZonePoint(0, 0),
                ZonePoint(12, 0),
                ZonePoint(12, 14),
                ZonePoint(0, 14),
            ),
        )
        recorder = LiveEventRecorder(
            self.connection,
            session_id=self.session_id,
            camera_id=self.camera_id,
            snapshots_dir=self.snapshots_dir,
            live_snapshots_dir=self.snapshots_dir,
            unknown_confirmation_frames=1,
            restricted_zones=[zone],
            restricted_zone_dwell_seconds=3,
        )
        inside = make_track()

        first = recorder.process(make_analysis(0, 0.0, inside), b"jpeg-0")
        second = recorder.process(make_analysis(1, 2.0, inside), b"jpeg-1")
        third = recorder.process(make_analysis(2, 3.0, inside), b"jpeg-2")
        repeated = recorder.process(make_analysis(3, 6.0, inside), b"jpeg-3")

        self.assertEqual(
            [event.alert_type.value for event in first],
            ["unknown_person"],
        )
        self.assertEqual(second, [])
        self.assertEqual(
            [event.alert_type.value for event in third],
            ["restricted_area"],
        )
        self.assertEqual([event.alert_type.value for event in repeated], ["loitering"])
        rows = self.connection.execute(
            "SELECT alert_type, message FROM alerts ORDER BY id"
        ).fetchall()
        self.assertEqual(
            [row["alert_type"] for row in rows],
            ["unknown_person", "restricted_area", "loitering"],
        )
        self.assertEqual(
            rows[1]["message"],
            "Unknown person entered Storage",
        )
        self.assertEqual(
            recorder.process(make_analysis(4, 8.0, inside), b"jpeg-4"), []
        )

    def zone_recorder(self, *, confirmation=1):
        zone = RestrictedZone(
            id=20,
            camera_id=self.camera_id,
            name="Storage",
            points=(ZonePoint(0, 0), ZonePoint(12, 0),
                    ZonePoint(12, 14), ZonePoint(0, 14)),
        )
        recorder = LiveEventRecorder(
            self.connection,
            session_id=self.session_id,
            camera_id=self.camera_id,
            live_snapshots_dir=self.snapshots_dir,
            unknown_confirmation_frames=confirmation,
            restricted_zones=[zone],
            restricted_zone_dwell_seconds=2,
        )
        return recorder, zone

    def test_confirmed_unknown_zone_dwell_survives_missing_face(self):
        recorder, _ = self.zone_recorder()
        unknown = make_track()
        low_quality = make_track(status=DetectionStatus.LOW_QUALITY, similarity=None)
        recorder.process(make_analysis(0, 0.0, unknown), b"jpeg")
        self.assertEqual(recorder.active_zone_violations(), ())
        recorder.process(make_analysis(1, 1.0, low_quality), b"jpeg")
        entry = recorder.process(make_analysis(2, 2.0, low_quality), b"jpeg")
        self.assertEqual(recorder.active_zone_violations()[0].alert_type.value, "restricted_area")
        escalation = recorder.process(make_analysis(3, 3.0, low_quality), b"jpeg")
        self.assertEqual([event.alert_type.value for event in entry], ["restricted_area"])
        self.assertEqual([event.alert_type.value for event in escalation], ["loitering"])
        self.assertEqual(recorder.process(make_analysis(4, 4.0, low_quality), b"jpeg"), [])
        self.assertEqual(recorder.active_zone_violations()[0].alert_type.value, "loitering")
        recorder.process(make_analysis(5, 5.0), b"jpeg")
        self.assertEqual(recorder.active_zone_violations(), ())

    def test_unconfirmed_and_known_tracks_do_not_create_zone_alerts(self):
        recorder, _ = self.zone_recorder(confirmation=2)
        low_quality = make_track(status=DetectionStatus.LOW_QUALITY, similarity=None)
        known = make_track(track_id=2, status=DetectionStatus.KNOWN, member_id=self.member_id)
        for index in range(5):
            recorder.process(make_analysis(index, float(index), low_quality, known), b"jpeg")
        self.assertEqual(self.counts()[1], 0)

    def test_zone_disable_and_reenable_resets_dwell(self):
        recorder, zone = self.zone_recorder()
        inside = make_track()
        recorder.process(make_analysis(0, 0.0, inside), b"jpeg")
        recorder.restricted_zones = []
        recorder.process(make_analysis(1, 1.0, inside), b"jpeg")
        recorder.restricted_zones = [zone]
        self.assertEqual(recorder.process(make_analysis(2, 3.0, inside), b"jpeg"), [])
        events = recorder.process(make_analysis(3, 5.0, inside), b"jpeg")
        self.assertEqual([event.alert_type.value for event in events], ["restricted_area"])

    def test_skipped_frames_still_emit_both_zone_stages(self):
        recorder, _ = self.zone_recorder()
        inside = make_track()
        recorder.process(make_analysis(0, 0.0, inside), b"jpeg")
        events = recorder.process(make_analysis(9, 3.5, inside), b"jpeg")
        self.assertEqual([event.alert_type.value for event in events],
                         ["restricted_area", "loitering"])

    def test_restricted_zone_dwell_resets_after_unknown_leaves_zone(self):
        zone = RestrictedZone(
            id=8,
            camera_id=self.camera_id,
            name="Door",
            points=(
                ZonePoint(0, 0),
                ZonePoint(12, 0),
                ZonePoint(12, 14),
                ZonePoint(0, 14),
            ),
        )
        recorder = LiveEventRecorder(
            self.connection,
            session_id=self.session_id,
            camera_id=self.camera_id,
            snapshots_dir=self.snapshots_dir,
            live_snapshots_dir=self.snapshots_dir,
            unknown_confirmation_frames=1,
            restricted_zones=[zone],
            restricted_zone_dwell_seconds=3,
        )
        inside = make_track()
        outside = make_track(bounding_box=BoundingBox(30, 30, 40, 42))

        recorder.process(make_analysis(0, 0.0, inside), b"jpeg-0")
        recorder.process(make_analysis(1, 2.0, outside), b"jpeg-1")
        recorder.process(make_analysis(2, 4.0, inside), b"jpeg-2")
        still_not_due = recorder.process(
            make_analysis(3, 6.0, inside),
            b"jpeg-3",
        )

        self.assertEqual(still_not_due, [])
        rows = self.connection.execute(
            "SELECT alert_type FROM alerts ORDER BY id"
        ).fetchall()
        self.assertEqual([row["alert_type"] for row in rows], ["unknown_person"])

    def test_restricted_zone_uses_box_overlap_not_only_bottom_point(self):
        zone = RestrictedZone(
            id=9,
            camera_id=self.camera_id,
            name="Upper Body Zone",
            points=(
                ZonePoint(2, 2),
                ZonePoint(18, 2),
                ZonePoint(18, 10),
                ZonePoint(2, 10),
            ),
        )
        recorder = LiveEventRecorder(
            self.connection,
            session_id=self.session_id,
            camera_id=self.camera_id,
            snapshots_dir=self.snapshots_dir,
            live_snapshots_dir=self.snapshots_dir,
            unknown_confirmation_frames=1,
            restricted_zones=[zone],
            restricted_zone_dwell_seconds=2,
        )
        overlapping = make_track(
            bounding_box=BoundingBox(6, 6, 14, 15),
        )

        recorder.process(make_analysis(0, 0.0, overlapping), b"jpeg-0")
        events = recorder.process(make_analysis(1, 2.0, overlapping), b"jpeg-1")

        self.assertEqual(
            [event.alert_type.value for event in events],
            ["restricted_area"],
        )

    def test_multiple_restricted_zones_create_separate_log_rows(self):
        first_zone = RestrictedZone(
            id=10,
            camera_id=self.camera_id,
            name="Backdoor",
            points=(
                ZonePoint(0, 0),
                ZonePoint(12, 0),
                ZonePoint(12, 14),
                ZonePoint(0, 14),
            ),
        )
        second_zone = RestrictedZone(
            id=11,
            camera_id=self.camera_id,
            name="Brush Door",
            points=(
                ZonePoint(0, 0),
                ZonePoint(12, 0),
                ZonePoint(12, 14),
                ZonePoint(0, 14),
            ),
        )
        recorder = LiveEventRecorder(
            self.connection,
            session_id=self.session_id,
            camera_id=self.camera_id,
            snapshots_dir=self.snapshots_dir,
            live_snapshots_dir=self.snapshots_dir,
            unknown_confirmation_frames=1,
            restricted_zones=[first_zone, second_zone],
            restricted_zone_dwell_seconds=1,
        )
        inside = make_track()

        recorder.process(make_analysis(0, 0.0, inside), b"jpeg-0")
        events = recorder.process(make_analysis(1, 1.0, inside), b"jpeg-1")

        self.assertEqual(
            [event.alert_type.value for event in events],
            ["restricted_area", "restricted_area"],
        )
        rows = self.connection.execute(
            """
            SELECT alert_type, message, detection_log_id
            FROM alerts
            ORDER BY id
            """
        ).fetchall()
        restricted_rows = [
            row for row in rows if row["alert_type"] == "restricted_area"
        ]
        self.assertEqual(
            [row["message"] for row in restricted_rows],
            [
                "Unknown person entered Backdoor",
                "Unknown person entered Brush Door",
            ],
        )
        self.assertEqual(
            len({row["detection_log_id"] for row in restricted_rows}),
            2,
        )
        self.assertEqual(self.counts(), (3, 3))

    def test_restricted_zone_dwell_resets_after_unknown_disappears(self):
        zone = RestrictedZone(
            id=12,
            camera_id=self.camera_id,
            name="Door",
            points=(
                ZonePoint(0, 0),
                ZonePoint(12, 0),
                ZonePoint(12, 14),
                ZonePoint(0, 14),
            ),
        )
        recorder = LiveEventRecorder(
            self.connection,
            session_id=self.session_id,
            camera_id=self.camera_id,
            snapshots_dir=self.snapshots_dir,
            live_snapshots_dir=self.snapshots_dir,
            unknown_confirmation_frames=1,
            restricted_zones=[zone],
            restricted_zone_dwell_seconds=1,
        )
        inside = make_track()

        recorder.process(make_analysis(0, 0.0, inside), b"jpeg-0")
        first_entry = recorder.process(make_analysis(1, 1.0, inside), b"jpeg-1")
        recorder.process(make_analysis(2, 2.0), b"jpeg-2")
        not_due_after_return = recorder.process(
            make_analysis(3, 3.0, inside),
            b"jpeg-3",
        )
        second_entry = recorder.process(
            make_analysis(4, 4.0, inside),
            b"jpeg-4",
        )

        self.assertEqual(
            [event.alert_type.value for event in first_entry],
            ["restricted_area"],
        )
        self.assertEqual(not_due_after_return, [])
        self.assertEqual(
            [event.alert_type.value for event in second_entry],
            ["restricted_area"],
        )


if __name__ == "__main__":
    unittest.main()
