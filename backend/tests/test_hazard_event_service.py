import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.ai.contracts import BoundingBox
from backend.ai.threat_detector import ThreatEvent
from backend.app.database import create_schema
from backend.app.models import ThreatType
from backend.services.hazard_event_service import HazardEventService


def make_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    create_schema(connection)
    return connection


class HazardEventServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.connection = make_connection()
        self.addCleanup(self.connection.close)
        camera = self.connection.execute(
            "INSERT INTO cameras (name, source) VALUES (?, ?)",
            ("Hazard camera", "0"),
        )
        session = self.connection.execute(
            "INSERT INTO surveillance_sessions (camera_id) VALUES (?)",
            (camera.lastrowid,),
        )
        self.connection.commit()
        self.camera_id = int(camera.lastrowid)
        self.session_id = int(session.lastrowid)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    @staticmethod
    def fire(
        confidence: float,
        bbox: BoundingBox | None = None,
    ) -> ThreatEvent:
        return ThreatEvent(
            threat_type=ThreatType.FIRE,
            confidence=confidence,
            description_en="Fire detected by trained model",
            bounding_box=bbox,
            detected_label="fire",
            model_name="yolo",
            model_version="fire-v1",
            metadata={"source": "unit-test"},
        )

    def test_live_hazard_persists_one_event_and_alert_with_db_confidence(self):
        service = HazardEventService(
            self.connection,
            session_or_video_id=f"live-session:{self.session_id}",
            camera_id=self.camera_id,
            session_id=self.session_id,
            snapshots_dir=Path(self.temp_dir.name),
            max_gap_seconds=5,
        )

        first = service.process(
            timestamp_seconds=1.0,
            threats=[
                self.fire(
                    0.81,
                    BoundingBox(120, 20, 198, 110),
                )
            ],
            frame_jpeg=b"jpeg-one",
        )
        second = service.process(
            timestamp_seconds=3.0,
            threats=[
                self.fire(
                    0.93,
                    BoundingBox(124, 22, 202, 112),
                )
            ],
            frame_jpeg=b"jpeg-two",
        )

        self.assertEqual(first[0]["id"], second[0]["id"])
        event = self.connection.execute(
            "SELECT * FROM security_events"
        ).fetchone()
        alert = self.connection.execute("SELECT * FROM alerts").fetchone()
        self.assertAlmostEqual(float(event["confidence"]), 0.93)
        self.assertAlmostEqual(float(alert["confidence"]), 0.93)
        self.assertEqual(event["event_type"], "fire")
        self.assertEqual(event["model_version"], "fire-v1")
        self.assertEqual(alert["alert_type"], "fire")
        snapshots = list(Path(self.temp_dir.name).glob("*.jpg"))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].read_bytes(), b"jpeg-two")
        self.assertEqual(event["bbox_json"], "[124, 22, 202, 112]")
        self.assertEqual(event["snapshot_path"], alert["snapshot_path"])
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM alerts").fetchone()[0],
            1,
        )

    def test_uploaded_video_hazard_persists_without_fabricated_live_alert(self):
        service = HazardEventService(
            self.connection,
            session_or_video_id="video-analysis:test",
            snapshots_dir=Path(self.temp_dir.name),
        )
        persisted = service.process(
            timestamp_seconds=2.5,
            threats=[self.fire(0.88)],
        )

        self.assertEqual(persisted[0]["event_type"], "fire")
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM security_events").fetchone()[0],
            1,
        )
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM alerts").fetchone()[0],
            0,
        )

    def test_live_object_threats_keep_specific_event_and_supported_alert_types(self):
        service = HazardEventService(
            self.connection,
            session_or_video_id=f"live-session:{self.session_id}",
            camera_id=self.camera_id,
            session_id=self.session_id,
            snapshots_dir=Path(self.temp_dir.name),
        )
        threats = [
            ThreatEvent(
                threat_type=ThreatType.WEAPON_DRAWN,
                confidence=0.94,
                description_en="Firearm detected",
                bounding_box=BoundingBox(10, 10, 30, 30),
                detected_label="gun",
                model_name="dfine-s",
                model_version="track-a-v22",
            ),
            ThreatEvent(
                threat_type=ThreatType.KNIFE_THREAT,
                confidence=0.91,
                description_en="Knife detected",
                bounding_box=BoundingBox(40, 10, 60, 30),
                detected_label="knife",
                model_name="dfine-s",
                model_version="track-a-v22",
            ),
            ThreatEvent(
                threat_type=ThreatType.ROBBERY_BACKPACK,
                confidence=0.88,
                description_en="Possible robbery_backpack with backpack",
                bounding_box=BoundingBox(70, 10, 90, 30),
                detected_label="backpack",
                model_name="dfine-s",
                model_version="track-a-v22",
            ),
        ]

        service.process(
            timestamp_seconds=1.0,
            threats=threats,
            frame_jpeg=b"live-object-frame",
        )

        rows = self.connection.execute(
            """
            SELECT se.event_type, se.metadata_json, a.alert_type, a.message
            FROM security_events se
            JOIN alerts a ON a.security_event_id = se.id
            ORDER BY se.event_type
            """
        ).fetchall()
        by_event_type = {row["event_type"]: row for row in rows}

        self.assertEqual(
            set(by_event_type),
            {"weapon_drawn", "knife_threat", "robbery_backpack"},
        )
        self.assertEqual(by_event_type["weapon_drawn"]["alert_type"], "weapon_drawn")
        self.assertEqual(by_event_type["knife_threat"]["alert_type"], "knife_threat")
        self.assertEqual(by_event_type["robbery_backpack"]["alert_type"], "theft")
        self.assertIn("Possible", by_event_type["robbery_backpack"]["message"])

        weapon_metadata = json.loads(by_event_type["weapon_drawn"]["metadata_json"])
        interaction_metadata = json.loads(
            by_event_type["robbery_backpack"]["metadata_json"]
        )
        self.assertEqual(weapon_metadata["event_semantics"], "presence")
        self.assertEqual(weapon_metadata["semantic_level"], "presence")
        self.assertEqual(weapon_metadata["verification_status"], "not_verified")
        self.assertNotIn("verified_by", weapon_metadata)
        self.assertEqual(
            interaction_metadata["event_semantics"],
            "possible_interaction",
        )
        self.assertIn("Possible", interaction_metadata["description"])
        self.assertEqual(interaction_metadata["verification_status"], "not_verified")
        self.assertNotIn("verified_by", interaction_metadata)
        self.assertEqual(interaction_metadata["detected_label"], "backpack")
        self.assertEqual(interaction_metadata["model_name"], "dfine-s")

    def test_multiple_events_are_committed_in_one_transaction(self):
        service = HazardEventService(
            self.connection,
            session_or_video_id=f"live-session:{self.session_id}",
            camera_id=self.camera_id,
            session_id=self.session_id,
            snapshots_dir=Path(self.temp_dir.name),
        )
        statements = []
        self.connection.set_trace_callback(statements.append)
        threats = [
            self.fire(0.91, BoundingBox(10, 10, 40, 50)),
            ThreatEvent(
                threat_type=ThreatType.WEAPON_DRAWN,
                confidence=0.90,
                description_en="Firearm detected",
                bounding_box=BoundingBox(50, 10, 80, 50),
                detected_label="gun",
            ),
            ThreatEvent(
                threat_type=ThreatType.KNIFE_THREAT,
                confidence=0.89,
                description_en="Knife detected",
                bounding_box=BoundingBox(90, 10, 120, 50),
                detected_label="knife",
            ),
        ]

        service.process(timestamp_seconds=1.0, threats=threats)

        commits = [
            statement
            for statement in statements
            if statement.strip().upper() == "COMMIT"
        ]
        self.assertEqual(len(commits), 1)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM security_events").fetchone()[0],
            3,
        )

    def test_live_heartbeat_skips_unchanged_database_writes(self):
        service = HazardEventService(
            self.connection,
            session_or_video_id=f"live-session:{self.session_id}",
            camera_id=self.camera_id,
            session_id=self.session_id,
            snapshots_dir=Path(self.temp_dir.name),
            heartbeat_interval_seconds=1.0,
            return_persisted_rows=False,
        )
        statements = []
        self.connection.set_trace_callback(statements.append)
        bbox = BoundingBox(120, 20, 198, 110)
        threat = self.fire(0.81, bbox)

        self.assertEqual(
            service.process(timestamp_seconds=1.0, threats=[threat]),
            [],
        )
        statements.clear()
        self.assertEqual(
            service.process(timestamp_seconds=1.1, threats=[threat]),
            [],
        )
        self.assertFalse(
            any(statement.strip().upper() == "COMMIT" for statement in statements)
        )
        event = self.connection.execute(
            "SELECT end_timestamp FROM security_events"
        ).fetchone()
        self.assertAlmostEqual(float(event["end_timestamp"]), 1.0)

        statements.clear()
        service.process(timestamp_seconds=2.1, threats=[threat])
        self.assertTrue(
            any(statement.strip().upper() == "COMMIT" for statement in statements)
        )
        event = self.connection.execute(
            "SELECT end_timestamp FROM security_events"
        ).fetchone()
        self.assertAlmostEqual(float(event["end_timestamp"]), 2.1)

    def test_object_track_ids_keep_same_class_objects_in_separate_live_events(self):
        service = HazardEventService(
            self.connection,
            session_or_video_id=f"live-session:{self.session_id}",
            camera_id=self.camera_id,
            session_id=self.session_id,
            snapshots_dir=Path(self.temp_dir.name),
        )

        def gun(track_id, x1):
            return ThreatEvent(
                threat_type=ThreatType.WEAPON_DRAWN,
                confidence=0.9,
                description_en="Firearm object detected; handling is not verified",
                bounding_box=BoundingBox(x1, 10, x1 + 20, 30),
                detected_label="gun",
                model_name="dfine-s",
                model_version="track-a-v22",
                metadata={
                    "event_semantics": "presence",
                    "object_track_id": track_id,
                },
            )

        service.process(
            timestamp_seconds=1.0,
            threats=[gun(1_000_001, 10), gun(1_000_002, 10)],
        )
        service.process(
            timestamp_seconds=2.0,
            threats=[gun(1_000_001, 12), gun(1_000_002, 12)],
        )

        rows = self.connection.execute(
            "SELECT id, metadata_json FROM security_events WHERE event_type = 'weapon_drawn' ORDER BY id"
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            [json.loads(row["metadata_json"])["object_track_id"] for row in rows],
            [1_000_001, 1_000_002],
        )

    def test_action_event_semantics_are_derived_from_type_and_explicit_verification(self):
        service = HazardEventService(
            self.connection,
            session_or_video_id="video-analysis:semantic-levels",
            snapshots_dir=Path(self.temp_dir.name),
        )
        threats = [
            ThreatEvent(
                threat_type=ThreatType.SHOOTING,
                confidence=0.91,
                description_en="Possible shooting pattern",
                detected_label="heuristic-shooting",
                metadata={"event_semantics": "verified_action", "semantic_level": "verified_action"},
            ),
            ThreatEvent(
                threat_type=ThreatType.FIGHTING,
                confidence=0.89,
                description_en="Possible fighting pattern",
                detected_label="heuristic-fighting",
                metadata={"event_semantics": "verified_action", "semantic_level": "verified_action"},
            ),
            ThreatEvent(
                threat_type=ThreatType.WEAPON_DRAWN,
                confidence=0.95,
                description_en="Firearm object detected; handling is not verified",
                detected_label="gun",
                metadata={
                    "event_semantics": "suspicious_behavior",
                    "verification_status": "verified",
                    "verified_by": "reviewer-1",
                },
            ),
            ThreatEvent(
                threat_type=ThreatType.ROBBERY_BACKPACK,
                confidence=0.86,
                description_en="Possible backpack interaction",
                detected_label="backpack",
                metadata={
                    "event_semantics": "verified_action",
                    "verification_status": "verified",
                    "verified_by": "reviewer-1",
                },
            ),
            ThreatEvent(
                threat_type=ThreatType.SHOOTING,
                confidence=0.97,
                description_en="Explicitly verified shooting action",
                detected_label="reviewed-shooting",
                metadata={"verification_status": "verified", "verified_by": "reviewer-7"},
            ),
        ]

        service.process(timestamp_seconds=1.0, threats=threats)

        rows = self.connection.execute(
            "SELECT event_type, metadata_json FROM security_events ORDER BY id"
        ).fetchall()
        by_label = {
            (row["event_type"], metadata.get("detected_label")): metadata
            for row in rows
            for metadata in [json.loads(row["metadata_json"])]
        }
        self.assertEqual(
            by_label[("shooting", "heuristic-shooting")]["event_semantics"],
            "suspicious_behavior",
        )
        self.assertEqual(
            by_label[("shooting", "heuristic-shooting")]["verification_status"],
            "suspected",
        )
        self.assertEqual(
            by_label[("shooting", "reviewed-shooting")]["event_semantics"],
            "verified_action",
        )
        self.assertEqual(by_label[("shooting", "reviewed-shooting")]["verified_by"], "reviewer-7")
        self.assertEqual(
            by_label[("fighting", "heuristic-fighting")]["event_semantics"],
            "suspicious_behavior",
        )
        self.assertEqual(
            by_label[("fighting", "heuristic-fighting")]["verification_status"],
            "suspected",
        )
        self.assertEqual(by_label[("weapon_drawn", "gun")]["event_semantics"], "presence")
        self.assertEqual(
            by_label[("robbery_backpack", "backpack")]["event_semantics"],
            "possible_interaction",
        )

    def test_blank_verified_by_cannot_promote_suspicious_event(self):
        metadata = json.loads(HazardEventService._metadata_json(ThreatEvent(
            threat_type=ThreatType.SHOOTING,
            confidence=0.9,
            description_en="Possible shooting pattern",
            metadata={
                "event_semantics": "verified_action",
                "verification_status": "verified",
                "verified_by": "   ",
            },
        )))

        self.assertEqual(metadata["event_semantics"], "suspicious_behavior")
        self.assertEqual(metadata["verification_status"], "suspected")

    def test_delete_for_source_removes_rows_and_owned_snapshot(self):
        service = HazardEventService(
            self.connection,
            session_or_video_id="video-analysis:delete-me",
            snapshots_dir=Path(self.temp_dir.name),
        )
        service.process(
            timestamp_seconds=1.0,
            threats=[
                self.fire(
                    0.88,
                    BoundingBox(10, 10, 60, 80),
                )
            ],
            frame_jpeg=b"persistent-hazard",
        )
        self.assertEqual(len(list(Path(self.temp_dir.name).glob("*.jpg"))), 1)

        deleted = HazardEventService.delete_for_source(
            self.connection,
            session_or_video_id="video-analysis:delete-me",
            snapshots_dir=Path(self.temp_dir.name),
        )

        self.assertEqual(deleted, 1)
        self.assertEqual(
            self.connection.execute(
                "SELECT COUNT(*) FROM security_events"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(list(Path(self.temp_dir.name).glob("*.jpg")), [])


if __name__ == "__main__":
    unittest.main()
