import json
import unittest

from backend.app.schemas import QAAskRequest
from backend.services.qa_history import collect_camera_history
from backend.services.qa_service import QAService
from backend.tests.test_qa_service import make_test_connection


class CameraHistoryTests(unittest.TestCase):
    def setUp(self):
        self.connection = make_test_connection()
        self.addCleanup(self.connection.close)
        self.service = QAService(self.connection, api_key="")
        self.connection.executescript("""
            INSERT INTO cameras (id, name, source, location, is_active)
            VALUES (1, 'Gate camera', '0', 'North entrance', 0),
                   (2, 'Lobby camera', '1', 'Main lobby', 1);
            INSERT INTO surveillance_sessions (id, camera_id, status, started_at)
            VALUES (10, 1, 'stopped', '2026-06-01T09:00:00+00:00'),
                   (11, 2, 'stopped', '2026-06-02T10:00:00+00:00');
            INSERT INTO video_frames (id, camera_id, session_or_video_id, timestamp_seconds, frame_number, frame_path)
            VALUES (1, 1, 'live_session_10', 35, 1, ''),
                   (2, 2, 'live_session_11', 20, 1, ''),
                   (3, NULL, 'upload', 90, 1, '');
            INSERT INTO security_events
                (session_or_video_id, camera_id, event_type, start_timestamp, end_timestamp, confidence, primary_frame_id)
            VALUES ('live_session_10', 1, 'shooting', 35, 40, 0.9, 1),
                   ('live_session_11', 2, 'robbery_backpack', 20, 25, 0.8, 2),
                   ('upload', NULL, 'shooting', 90, 100, 0.9, 3);
            INSERT INTO detection_logs (session_id, camera_id, track_id, status, detected_at)
            VALUES (10, 1, 7, 'unknown', '2026-06-01T09:00:35+00:00');
            INSERT INTO alerts (session_id, camera_id, alert_type, message, created_at)
            VALUES (10, 1, 'unknown_person', 'Unidentified person', '2026-06-01T09:00:35+00:00');
        """)

    def test_searches_stopped_sessions_and_excludes_uploads(self):
        result = self.service.ask(QAAskRequest(
            question="When did the shooting and backpack robbery happen?",
            response_language="en", camera_history=True,
        ))
        self.assertIn("Gate camera", result.response_vi)
        self.assertIn("Lobby camera", result.response_vi)
        self.assertIn("2026-06-01T09:00:35+00:00", result.response_vi)
        self.assertEqual(len(result.evidences), 2)
        detail = self.service.get_conversation_detail(result.conversation_id)
        self.assertEqual(
            {item.camera_name for item in detail.messages[0].evidences},
            {"Gate camera", "Lobby camera"},
        )

    def test_history_filters_camera_and_date_and_includes_recognition_logs(self):
        context = collect_camera_history(self.connection, "What happened on 01/06/2026?", 1)
        self.assertEqual([row["event_type"] for row in context["security_events"]], ["shooting"])
        self.assertEqual(context["alerts"][0]["camera_name"], "Gate camera")
        self.assertEqual(context["detection_logs"][0]["occurred_at"], "2026-06-01T09:00:35+00:00")
        self.assertEqual(collect_camera_history(self.connection, "What happened on 2026-06-02?", 1)["security_events"], [])

    def test_retrieval_prioritizes_an_older_matching_incident_and_counts_all_rows(self):
        self.connection.executemany(
            """INSERT INTO security_events
               (session_or_video_id, camera_id, event_type, start_timestamp, end_timestamp, confidence)
               VALUES ('live_session_11', 2, 'fighting', ?, ?, 0.8)""",
            ((seconds, seconds + 1) for seconds in range(500, 700)),
        )
        context = collect_camera_history(self.connection, "How many shootings were recorded?", None)
        self.assertEqual(context["security_events"][0]["event_type"], "shooting")
        self.assertIn("security_events", context["retrieval_limits_reached"])
        self.assertIn(
            {"camera_name": "Lobby camera", "camera_location": "Main lobby", "event_type": "fighting", "total": 200},
            context["security_event_totals"],
        )

    def test_camera_history_day_is_evaluated_in_requested_timezone(self):
        self.connection.execute(
            "UPDATE surveillance_sessions SET started_at = '2026-06-01T18:00:00+00:00' WHERE id = 10",
        )
        context = collect_camera_history(
            self.connection, "What happened on 2026-06-02?", 1, timezone_offset_minutes=420,
        )
        self.assertEqual(context["security_events"][0]["occurred_at"], "2026-06-01T18:00:35+00:00")

    def test_all_uploads_searches_more_than_twenty_videos_in_the_selected_conversation(self):
        conversation = self.service.create_conversation()
        self.connection.executemany(
            """INSERT INTO qa_uploaded_videos
               (conversation_id, video_id, filename, file_path, created_at)
               VALUES (?, ?, ?, 'clip.mp4', '2026-06-04 12:00:00')""",
            [(conversation.id, f"clip-{i}", f"Clip {i}.mp4") for i in range(21)],
        )
        self.connection.execute(
            """INSERT INTO security_events
               (session_or_video_id, event_type, start_timestamp, end_timestamp, confidence)
               VALUES ('clip-20', 'shooting', 12, 16, 0.9)""",
        )
        result = self.service.ask(QAAskRequest(
            question="When did the shooting happen?", response_language="en",
            conversation_id=conversation.id, all_conversation_uploads=True,
        ))
        self.assertIn("Clip 20.mp4", result.response_vi)
        self.assertNotIn("Lobby camera", result.response_vi)

    def test_upload_uses_upload_time_while_evidence_keeps_clip_offset(self):
        conversation = self.service.create_conversation()
        self.connection.execute(
            """INSERT INTO qa_uploaded_videos
               (conversation_id, video_id, filename, file_path, created_at)
               VALUES (?, 'upload', 'clip.mp4', 'clip.mp4', '2026-06-04 12:00:00')""",
            (conversation.id,),
        )
        result = self.service.ask(QAAskRequest(
            question="When did the shooting happen?", response_language="en",
            conversation_id=conversation.id, session_or_video_id="upload",
        ))
        self.assertIn("2026-06-04T12:00:00+00:00", result.response_vi)
        self.assertEqual(result.evidences[0].start_timestamp, 90)
        self.assertEqual(result.evidences[0].occurred_at, "2026-06-04T12:00:00+00:00")

    def test_accessories_stay_on_the_observed_session(self):
        self.connection.executemany(
            """INSERT INTO detected_entities
               (frame_id, track_id, entity_type, label, bbox_json, accessories_json)
               VALUES (?, 7, 'person', 'person', '[]', ?)""",
            [(1, json.dumps([{"label": "glasses"}])), (2, json.dumps([{"label": "backpack"}]))],
        )
        result = self.service.ask(QAAskRequest(
            question="Where did the person wearing glasses appear?",
            response_language="en", camera_history=True,
        ))
        self.assertIn("Gate camera", result.response_vi)
        self.assertIn("glasses", result.response_vi)
        self.assertNotIn("Lobby camera", result.response_vi)

    def test_historical_backfill_does_not_create_an_earlier_accessory_observation(self):
        accessory = json.dumps([{"label": "glasses"}])
        self.connection.execute(
            """INSERT INTO video_frames
               (id, camera_id, session_or_video_id, timestamp_seconds, frame_number, frame_path, person_count)
               VALUES (4, 1, 'live_session_10', 10, 2, '', 1)""",
        )
        self.connection.executemany(
            """INSERT INTO detected_entities
               (frame_id, track_id, entity_type, label, bbox_json, accessories_json, observed_accessories_json)
               VALUES (?, 7, 'person', 'person', '[]', ?, ?)""",
            [(4, accessory, "[]"), (1, accessory, accessory)],
        )
        result = self.service.ask(QAAskRequest(
            question="When was someone wearing glasses?", response_language="en", camera_history=True,
        ))
        self.assertIn("09:00:35", result.response_vi)
        self.assertNotIn("09:00:10", result.response_vi)
