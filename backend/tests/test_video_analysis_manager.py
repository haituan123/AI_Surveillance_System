import sqlite3
import tempfile
import time
import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from pathlib import Path

import numpy as np

from backend.ai.contracts import (
    BoundingBox,
    FrameAnalysis,
    TrackAnalysis,
)
from backend.ai.action_detector import ActionResult
from backend.app.models import ThreatType
from backend.app.database import create_schema
from backend.app.models import DetectionStatus, VideoAnalysisState
from backend.app.schemas import VideoAnalysisSample
from backend.services.gallery_service import AnalysisRuntime
from backend.services.video_analysis_manager import (
    VideoAnalysisBusyError,
    VideoAnalysisManager,
    VideoAnalysisNotFoundError,
    _AnalysisTimeline,
)


class FakeVideoEngine:
    def __init__(self, status=DetectionStatus.UNKNOWN):
        self.status = status
        self.reset_called = False
        self.person_tracker = None

    def analyze_frame(self, frame, *, frame_index, timestamp_seconds):
        return FrameAnalysis(
            frame_index=frame_index,
            timestamp_seconds=timestamp_seconds,
            width=frame.shape[1],
            height=frame.shape[0],
            tracks=(
                TrackAnalysis(
                    track_id=1,
                    bounding_box=BoundingBox(1, 1, 12, 14),
                    person_confidence=0.9,
                    status=self.status,
                    member_id=None,
                    similarity=0.2,
                    face_confidence=0.9,
                ),
            ),
        )

    def reset(self):
        self.reset_called = True


class FiniteVideoCapture:
    def __init__(self, path, *, frames=6, opened=True, delay=0.0):
        self.path = path
        self.frames_remaining = frames
        self.total_frames = frames
        self.opened = opened
        self.delay = delay
        self.released = False

    def isOpened(self):
        return self.opened

    def get(self, property_id):
        import cv2

        if property_id == cv2.CAP_PROP_FPS:
            return 25.0
        if property_id == cv2.CAP_PROP_FRAME_COUNT:
            return float(self.total_frames)
        return 0.0

    def read(self):
        if self.delay:
            time.sleep(self.delay)
        if not self.opened or self.frames_remaining <= 0:
            return False, None
        self.frames_remaining -= 1
        return True, np.zeros((20, 30, 3), dtype=np.uint8)

    def release(self):
        self.released = True


class VideoAnalysisManagerTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.database_path = self.root / "app.db"
        connection = self.connection_factory()
        create_schema(connection)
        connection.close()
        self.engine = FakeVideoEngine()
        self.captures = []

    def connection_factory(self):
        connection = sqlite3.connect(
            self.database_path,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def make_input(self, name="video.mp4"):
        path = self.root / name
        path.write_bytes(b"temporary video")
        return path

    def test_review_result_can_be_saved_and_queried_after_clearing_video(self):
        from backend.app.schemas import QAAskRequest
        from backend.services.qa_service import QAService

        manager = self.make_manager()
        manager.gemini_reviewer.review = lambda *_: [{
            "event_type": "shooting", "timestamp_seconds": 0.04,
            "end_timestamp_seconds": 0.16, "description": "The clip shows a firearm discharge.",
            "evidence_source": "gemini_video", "verification_status": "needs_review",
        }]
        job_id = manager.submit(self.make_input(), "fixture.mp4", review_with_gemini=True)["job_id"]
        status = self.wait_for_terminal(manager, job_id)
        self.assertEqual(status["gemini_review_status"], "completed")
        manager.save_to_history(job_id)
        manager.save_to_history(job_id)
        manager.delete(job_id)
        db = self.connection_factory()
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM surveillance_upload_history").fetchone()[0], 1)
            reply = QAService(db, api_key="").ask(QAAskRequest(
                question="When was the shooting?",
                surveillance_upload_history=True,
                response_language="en",
            ))
            self.assertIn("Needs review", reply.response_vi)
            self.assertIn("fixture.mp4", reply.response_vi)
            self.assertEqual(reply.evidences, [])
        finally:
            db.close()

    def make_manager(self, *, capture_factory=None):
        if capture_factory is None:
            def capture_factory(path):
                capture = FiniteVideoCapture(path)
                self.captures.append(capture)
                return capture

        manager = VideoAnalysisManager(
            connection_factory=self.connection_factory,
            capture_factory=capture_factory,
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=self.engine,
                member_names={},
            ),
            result_ttl_seconds=60,
            stop_timeout_seconds=1,
            upload_root=self.root,
            analysis_fps=25,
        )
        self.addCleanup(manager.shutdown)
        return manager

    def wait_for_terminal(self, manager, job_id, timeout=1.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = manager.status(job_id)
            if status["state"] in {
                VideoAnalysisState.COMPLETED,
                VideoAnalysisState.FAILED,
                VideoAnalysisState.CANCELLED,
            }:
                return status
            time.sleep(0.005)
        self.fail("Timed out waiting for video analysis")

    def test_completed_job_is_temporary_and_does_not_touch_database(self):
        manager = self.make_manager()
        input_path = self.make_input()

        submitted = manager.submit(input_path, "video.mp4")
        status = self.wait_for_terminal(manager, submitted["job_id"])
        results = manager.results(submitted["job_id"])
        frame = manager.latest_frame(submitted["job_id"])

        self.assertEqual(status["state"], VideoAnalysisState.COMPLETED)
        self.assertFalse(status["persistent"])
        self.assertEqual(status["processed_frames"], 6)
        self.assertEqual(status["progress"], 1.0)
        self.assertTrue(input_path.exists())
        with manager.open_source(submitted["job_id"]) as (source, _, _):
            self.assertEqual(source.read(), b"temporary video")
        self.assertTrue(self.engine.reset_called)
        self.assertTrue(self.captures[0].released)
        self.assertTrue(frame.startswith(b"\xff\xd8"))
        self.assertEqual(results["summary"]["unknown_events"], 1)
        self.assertEqual(results["summary"]["total_frames"], 6)
        self.assertFalse(results["persistent"])
        sample = manager.analysis(submitted["job_id"], 0.0)
        self.assertEqual(sample["frame_index"], 0)
        self.assertEqual((sample["width"], sample["height"]), (30, 20))
        self.assertEqual(sample["tracks"][0]["track_id"], 1)
        self.assertEqual(sample["tracks"][0]["bounding_box"]["x1"], 1)
        self.assertEqual(sample["tracks"][0]["person_confidence"], 0.9)

        connection = self.connection_factory()
        counts = {
            table: connection.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
            for table in (
                "surveillance_sessions",
                "detection_logs",
                "alerts",
            )
        }
        connection.close()
        self.assertEqual(
            counts,
            {
                "surveillance_sessions": 0,
                "detection_logs": 0,
                "alerts": 0,
            },
        )

    def test_knife_event_exposes_temporary_evidence_snapshot(self):
        class FakeObjectDetector:
            @staticmethod
            def detect_objects(frame):
                return [
                    {
                        "label": "knife",
                        "confidence": 0.91,
                        "x1": 2,
                        "y1": 3,
                        "x2": 8,
                        "y2": 12,
                    }
                ]

        self.engine.person_tracker = FakeObjectDetector()
        manager = self.make_manager()
        submitted = manager.submit(self.make_input(), "knife.mp4")
        self.wait_for_terminal(manager, submitted["job_id"])

        results = manager.results(submitted["job_id"])
        threats = [event for event in results["events"] if event["is_threat"]]

        self.assertEqual(results["summary"]["threat_events"], 1)
        self.assertEqual(len(threats), 1)
        self.assertEqual(threats[0]["event_type"], "knife_threat")
        self.assertEqual(threats[0]["confidence"], 0.91)
        self.assertEqual(threats[0]["bounding_box"], [2, 3, 8, 12])
        self.assertTrue(threats[0]["snapshot_url"])
        snapshot = manager.event_snapshot(
            submitted["job_id"],
            threats[0]["event_id"],
        )
        self.assertTrue(snapshot.startswith(b"\xff\xd8"))
        sample = manager.analysis(submitted["job_id"], 0)
        self.assertEqual(sample["objects"][0]["label"], "knife")
        self.assertEqual(sample["threats"][0]["threat_type"], "knife_threat")

    def test_failed_job_retains_input_until_delete(self):
        captures = []

        def capture_factory(path):
            capture = FiniteVideoCapture(path, opened=False)
            captures.append(capture)
            return capture

        manager = self.make_manager(capture_factory=capture_factory)
        input_path = self.make_input()
        submitted = manager.submit(input_path, "video.mp4")

        failed = self.wait_for_terminal(manager, submitted["job_id"])

        self.assertEqual(failed["state"], VideoAnalysisState.FAILED)
        self.assertIn("Could not open uploaded video", failed["error_message"])
        self.assertTrue(input_path.exists())
        self.assertTrue(captures[0].released)
        manager.delete(submitted["job_id"])
        self.assertFalse(input_path.exists())

    def test_source_lease_defers_delete(self):
        manager = self.make_manager()
        path = self.make_input()
        job_id = manager.submit(path, "video.mp4")["job_id"]
        self.wait_for_terminal(manager, job_id)
        with manager.open_source(job_id) as (source, filename, size):
            manager.delete(job_id)
            self.assertTrue(path.exists())
            self.assertEqual(source.read(), b"temporary video")
        self.assertFalse(path.exists())

    def test_ttl_and_shutdown_remove_sources(self):
        for operation in ("ttl", "shutdown"):
            with self.subTest(operation=operation):
                manager = self.make_manager()
                path = self.make_input()
                job_id = manager.submit(path, "video.mp4")["job_id"]
                self.wait_for_terminal(manager, job_id)
                if operation == "ttl":
                    manager.result_ttl_seconds = 0
                    manager.cleanup_expired()
                else:
                    manager.shutdown()
                self.assertFalse(path.exists())
                with self.assertRaises(VideoAnalysisNotFoundError):
                    manager.status(job_id)

    def test_outside_root_cannot_be_registered_or_deleted(self):
        manager = self.make_manager()
        with tempfile.TemporaryDirectory() as outside:
            path = Path(outside) / "private.mp4"
            path.write_bytes(b"private")
            with self.assertRaises(VideoAnalysisNotFoundError):
                manager.submit(path, "private.mp4")
            manager._delete_input_file(path)
            self.assertEqual(path.read_bytes(), b"private")

    def test_cancelled_job_source_expires(self):
        manager = self.make_manager(capture_factory=lambda path: FiniteVideoCapture(
            path, frames=1000, delay=0.002,
        ))
        path = self.make_input()
        job_id = manager.submit(path, "video.mp4")["job_id"]
        manager._jobs[job_id].cancel_event.set()
        status = self.wait_for_terminal(manager, job_id)
        self.assertEqual(status["state"], VideoAnalysisState.CANCELLED)
        manager._jobs[job_id].thread.join(timeout=1)
        self.assertTrue(path.exists())
        manager.result_ttl_seconds = 0
        manager.cleanup_expired()
        self.assertFalse(path.exists())

    def test_timeline_bounds_coalescing_and_concurrent_reads(self):
        timeline = _AnalysisTimeline(capacity=3)

        def sample(timestamp):
            return VideoAnalysisSample(
                frame_index=int(timestamp * 100), timestamp_seconds=timestamp,
                width=30, height=20, tracks=[], objects=[], threats=[], action_labels=[],
            )

        timeline.append(sample(0))
        timeline.append(sample(0.1))
        self.assertEqual(timeline.at_or_before(0.1)["timestamp_seconds"], 0)
        self.assertIsNone(timeline.at_or_before(-0.1))

        def append():
            for index in range(1, 1001):
                timeline.append(sample(index * 0.25))

        def read():
            for _ in range(1000):
                result = timeline.at_or_before(250)
                if result is not None:
                    self.assertLessEqual(result["timestamp_seconds"], 250)
                    result["tracks"].append({"mutation": True})

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(append)] + [executor.submit(read) for _ in range(3)]
            for future in futures:
                future.result()
        self.assertEqual(len(timeline._items), 3)
        self.assertIsNone(timeline.at_or_before(0))
        self.assertEqual(timeline.at_or_before(250)["tracks"], [])

    def test_actions_reach_timeline_and_temporary_results(self):
        manager = self.make_manager(capture_factory=lambda path: FiniteVideoCapture(path, frames=50))
        action = ActionResult(ThreatType.FIGHTING, 0.8, True, "Synthetic motion evidence")
        with patch("backend.services.uploaded_video_analyzer.UploadedActionVerifier.verify_clip",
                   return_value=action):
            job_id = manager.submit(self.make_input(), "action.mp4")["job_id"]
            self.wait_for_terminal(manager, job_id)
        result = manager.analysis(job_id, 0.52)
        self.assertIn("fighting", result["action_labels"])
        self.assertIn("fighting", [event["event_type"] for event in result["events"]])
        events = manager.results(job_id)["events"]
        self.assertIn("fighting", [event["event_type"] for event in events])
        self.assertTrue(manager.latest_frame(job_id).startswith(b"\xff\xd8"))

    def test_only_one_job_can_run_and_delete_cancels_it(self):
        def capture_factory(path):
            return FiniteVideoCapture(path, frames=1000, delay=0.002)

        manager = self.make_manager(capture_factory=capture_factory)
        first_path = self.make_input("first.mp4")
        second_path = self.make_input("second.mp4")
        first = manager.submit(first_path, "first.mp4")

        with self.assertRaises(VideoAnalysisBusyError):
            manager.submit(second_path, "second.mp4")

        manager.delete(first["job_id"])

        self.assertFalse(first_path.exists())
        with self.assertRaises(VideoAnalysisNotFoundError):
            manager.status(first["job_id"])
        second_path.unlink()

    def test_shutdown_before_worker_initialization_cleans_source(self):
        manager = self.make_manager()
        manager.stop_timeout_seconds = 0.01
        entered, proceed = threading.Event(), threading.Event()
        original = manager._run_job

        def delayed(job):
            entered.set()
            proceed.wait(timeout=2)
            original(job)

        with patch.object(manager, "_run_job", side_effect=delayed):
            path = self.make_input()
            job_id = manager.submit(path, "video.mp4")["job_id"]
            job = manager._jobs[job_id]
            self.assertTrue(entered.wait(timeout=1))
            manager.shutdown()
            self.assertTrue(path.exists())
            proceed.set()
            job.thread.join(timeout=2)
        self.assertFalse(job.thread.is_alive())
        self.assertFalse(path.exists())
        self.assertTrue(job.source_released)

    def test_cleanup_rejects_redirected_source_inside_upload_root(self):
        manager = self.make_manager()
        first = self.make_input("first.mp4")
        other = self.make_input("other.mp4")
        with patch.object(Path, "resolve", return_value=other):
            manager._delete_input_file(first)
        self.assertTrue(first.exists())
        self.assertTrue(other.exists())

    def test_upload_content_and_timestamp_analysis_integration(self):
        from fastapi.testclient import TestClient
        from backend.main import create_app
        from backend.routes.video_analysis_routes import get_video_analysis_manager
        from backend.routes.surveillance_routes import get_surveillance_manager
        from backend.tests.test_video_analysis_api import FakeLiveManager

        manager = self.make_manager(capture_factory=lambda path: FiniteVideoCapture(
            path, frames=30, delay=0.003,
        ))
        app = create_app(initialize_database=False)
        app.dependency_overrides[get_video_analysis_manager] = lambda: manager
        app.dependency_overrides[get_surveillance_manager] = lambda: FakeLiveManager()
        with TestClient(app) as client, patch(
            "backend.routes.video_analysis_routes.TEMP_UPLOADS_DIR", self.root,
        ):
            response = client.post("/video-analysis", files={
                "file": ("demo.mp4", b"original-video-bytes", "video/mp4"),
            })
            self.assertEqual(response.status_code, 202)
            job_id = response.json()["job_id"]
            content = client.get(f"/video-analysis/{job_id}/content", headers={"Range": "bytes=0-7"})
            self.assertEqual(content.status_code, 206)
            self.assertEqual(content.content, b"original")
            self.assertEqual(content.headers["cache-control"], "private, no-store")
            self.wait_for_terminal(manager, job_id, timeout=2)
            analysis = client.get(f"/video-analysis/{job_id}/analysis", params={"timestamp_seconds": 0.52})
            self.assertEqual(analysis.status_code, 200)
            self.assertLessEqual(analysis.json()["timestamp_seconds"], 0.52)
            self.assertEqual(client.get(f"/video-analysis/{job_id}/content").content, b"original-video-bytes")
            self.assertEqual(client.delete(f"/video-analysis/{job_id}").status_code, 200)
            self.assertEqual(client.get(f"/video-analysis/{job_id}/content").status_code, 404)


if __name__ == "__main__":
    unittest.main()
