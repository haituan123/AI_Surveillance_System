import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from backend.ai.contracts import (
    BoundingBox,
    FrameAnalysis,
    TrackAnalysis,
)
from backend.ai.hazard_pipeline import HazardDetectionPipeline
from backend.ai.threat_detector import ThreatEvent
from backend.app.database import create_schema
from backend.app.models import DetectionStatus, LiveSurveillanceState, ThreatType
from backend.services.gallery_service import AnalysisRuntime
from backend.services.hazard_event_service import HazardEventService
from backend.services.surveillance_manager import (
    LiveSurveillanceManager,
    SurveillanceAlreadyRunningError,
    SurveillanceCameraInactiveError,
    SurveillanceCameraNotFoundError,
    SurveillanceNotRunningError,
    _should_use_fire_smoke_fallback,
)


class FakeAnalysisEngine:
    def __init__(self, person_tracker=None):
        self.reset_called = False
        self.person_tracker = person_tracker

    def analyze_frame(self, frame, *, frame_index, timestamp_seconds):
        return FrameAnalysis(
            frame_index=frame_index,
            timestamp_seconds=timestamp_seconds,
            width=frame.shape[1],
            height=frame.shape[0],
            tracks=(
                TrackAnalysis(
                    track_id=3,
                    bounding_box=BoundingBox(2, 2, 12, 14),
                    person_confidence=0.91,
                    status=DetectionStatus.KNOWN,
                    member_id=1,
                    similarity=0.78,
                    face_confidence=0.94,
                ),
            ),
        )

    def reset(self):
        self.reset_called = True


class LoopingCapture:
    def __init__(self, source, *, opened=True):
        self.source = source
        self.opened = opened
        self.released = False
        self.frame = np.zeros((20, 30, 3), dtype=np.uint8)

    def isOpened(self):
        return self.opened

    def read(self):
        time.sleep(0.002)
        return self.opened, self.frame.copy()

    def release(self):
        self.released = True


class FakeFrameIndexer:
    def __init__(self):
        self.calls = []
        self.flushed = []
        self.reset_called = False

    def index_frame(self, frame, **kwargs):
        self.calls.append(kwargs)
        return len(self.calls)

    def flush(self, source_id=None):
        self.flushed.append(source_id)

    def reset(self):
        self.reset_called = True


class LiveSurveillanceManagerTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.database_path = (
            Path(self.temporary_directory.name) / "surveillance.db"
        )

        connection = self.connection_factory()
        create_schema(connection)
        connection.execute(
            "INSERT INTO people (id, name) VALUES (?, ?)",
            (1, "Known Member"),
        )
        camera = connection.execute(
            """
            INSERT INTO cameras (name, source)
            VALUES (?, ?)
            """,
            ("Laptop Webcam", "0"),
        )
        self.camera_id = int(camera.lastrowid)
        inactive = connection.execute(
            """
            INSERT INTO cameras (name, source, is_active)
            VALUES (?, ?, 0)
            """,
            ("Inactive Webcam", "1"),
        )
        self.inactive_camera_id = int(inactive.lastrowid)
        connection.commit()
        connection.close()

        self.engine = FakeAnalysisEngine()
        self.captures = []

        def capture_factory(source):
            capture = LoopingCapture(source)
            self.captures.append(capture)
            return capture

        self.manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=capture_factory,
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=self.engine,
                member_names={1: "Known Member"},
            ),
            live_qa_analysis_fps=0,
            read_failure_limit=2,
            stop_timeout_seconds=1,
        )
        self.addCleanup(self.manager.shutdown)

    def connection_factory(self):
        connection = sqlite3.connect(
            self.database_path,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def wait_for(self, predicate, timeout=1.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.005)
        self.fail("Timed out waiting for surveillance worker")

    def test_start_process_stop_and_persist_known_state_once(self):
        started = self.manager.start(self.camera_id)
        self.wait_for(lambda: self.manager.status().frames_processed >= 2)

        latest = self.manager.latest_analysis()
        frame = self.manager.latest_frame_jpeg()
        stopped = self.manager.stop()

        self.assertEqual(started.state, LiveSurveillanceState.RUNNING)
        self.assertEqual(stopped.state, LiveSurveillanceState.STOPPED)
        self.assertFalse(stopped.running)
        self.assertGreaterEqual(stopped.frames_processed, 2)
        self.assertGreater(stopped.fps, 0)
        self.assertEqual(latest.member_names[1], "Known Member")
        self.assertEqual(latest.analysis.tracks[0].member_id, 1)
        self.assertTrue(frame.startswith(b"\xff\xd8"))
        self.assertTrue(self.captures[0].released)
        self.assertTrue(self.engine.reset_called)

        connection = self.connection_factory()
        session = connection.execute(
            """
            SELECT status, ended_at, frames_processed, average_fps
            FROM surveillance_sessions
            WHERE id = ?
            """,
            (stopped.session_id,),
        ).fetchone()
        log_count = connection.execute(
            "SELECT COUNT(*) FROM detection_logs"
        ).fetchone()[0]
        alert_count = connection.execute(
            "SELECT COUNT(*) FROM alerts"
        ).fetchone()[0]
        connection.close()

        self.assertEqual(session["status"], "stopped")
        self.assertIsNotNone(session["ended_at"])
        self.assertGreaterEqual(session["frames_processed"], 2)
        self.assertGreater(session["average_fps"], 0)
        self.assertEqual(log_count, 1)
        self.assertEqual(alert_count, 0)

    def test_live_fps_excludes_model_initialization_warmup(self):
        class SlowLoopingCapture(LoopingCapture):
            def read(self):
                time.sleep(0.02)
                return self.opened, self.frame.copy()

        def slow_runtime_factory(connection):
            time.sleep(0.5)
            return AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={1: "Known Member"},
            )

        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: SlowLoopingCapture(source),
            runtime_factory=slow_runtime_factory,
            live_qa_analysis_fps=0,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        manager.start(self.camera_id)
        self.wait_for(lambda: manager.status().frames_processed >= 4, timeout=1.5)
        running_fps = manager.status().fps
        stopped = manager.stop()

        self.assertGreater(running_fps, 10.0)
        self.assertGreater(stopped.fps, 10.0)

        connection = self.connection_factory()
        session = connection.execute(
            "SELECT average_fps FROM surveillance_sessions WHERE id = ?",
            (stopped.session_id,),
        ).fetchone()
        connection.close()
        self.assertGreater(session["average_fps"], 10.0)

    def test_live_frame_is_jpeg_encoded_once_at_configured_quality(self):
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={1: "Known Member"},
            ),
            live_qa_analysis_fps=0,
            live_frame_jpeg_quality=78,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        with patch(
            "backend.services.surveillance_manager.cv2.imencode",
            wraps=cv2.imencode,
        ) as encode:
            manager.start(self.camera_id)
            self.wait_for(lambda: manager.status().frames_processed >= 3)
            stopped = manager.stop()

        self.assertEqual(encode.call_count, stopped.frames_processed)
        self.assertTrue(
            all(
                call.args[2] == [cv2.IMWRITE_JPEG_QUALITY, 78]
                for call in encode.call_args_list
            )
        )

    def test_live_frames_are_sampled_for_qna_with_session_scope(self):
        indexer = FakeFrameIndexer()
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={1: "Known Member"},
            ),
            frame_indexer_factory=lambda connection: indexer,
            live_qa_analysis_fps=1000,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        started = manager.start(self.camera_id)
        self.wait_for(lambda: manager.status().frames_processed >= 2)
        manager.stop()

        self.assertGreaterEqual(len(indexer.calls), 1)
        self.assertEqual(indexer.calls[0]["camera_id"], self.camera_id)
        self.assertEqual(
            indexer.calls[0]["session_or_video_id"],
            f"live_session_{started.session_id}",
        )
        self.assertTrue(indexer.calls[0]["raw_object_detections_tracked"])
        self.assertIn(f"live_session_{started.session_id}", indexer.flushed)
        self.assertTrue(indexer.reset_called)

    def test_live_dfine_threats_and_interactions_persist_without_duplicate_hazards(self):
        class FakeDfineDetector:
            def __init__(self):
                self.calls = 0

            def detect_objects(self, _frame):
                self.calls += 1
                detections = [
                    ("gun", 0.94, 20, 15, 28, 23),
                    ("knife", 0.91, 20, 2, 28, 10),
                    ("backpack", 0.88, 2, 2, 14, 15),
                    ("phone", 0.87, 3, 3, 9, 9),
                    ("motorcycle", 0.86, 0, 0, 20, 20),
                    ("fire", 0.90, 15, 15, 25, 25),
                    ("smoke", 0.89, 15, 15, 25, 25),
                ]
                return [
                    {
                        "label": label,
                        "confidence": confidence,
                        "x1": x1,
                        "y1": y1,
                        "x2": x2,
                        "y2": y2,
                        "model_name": "dfine-s",
                        "model_version": "track-a-v22",
                    }
                    for label, confidence, x1, y1, x2, y2 in detections
                ]

        class FakeHazardPipeline:
            def __init__(self):
                self.reset_called = False
                self.received_detections = []

            def process_frame(
                self,
                _frame,
                _timestamp,
                *,
                raw_detections=None,
                raw_detections_fresh=True,
            ):
                self.received_detections.append(raw_detections)
                return [
                    ThreatEvent(
                        threat_type=ThreatType.FIRE,
                        confidence=0.90,
                        description_en="Fire detected by hazard pipeline",
                        detected_label="fire",
                        model_name="dfine-s",
                        model_version="track-a-v22",
                    ),
                    ThreatEvent(
                        threat_type=ThreatType.SMOKE,
                        confidence=0.89,
                        description_en="Smoke detected by hazard pipeline",
                        detected_label="smoke",
                        model_name="dfine-s",
                        model_version="track-a-v22",
                    ),
                ]

            def reset(self):
                self.reset_called = True

        detector = FakeDfineDetector()
        engine = FakeAnalysisEngine()
        hazard_pipeline = FakeHazardPipeline()
        indexer = FakeFrameIndexer()
        snapshots_dir = Path(self.temporary_directory.name) / "snapshots"
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=engine,
                member_names={1: "Known Member"},
                object_detector=detector,
            ),
            hazard_pipeline_factory=lambda: hazard_pipeline,
            hazard_event_service_factory=lambda connection, **kwargs: HazardEventService(
                connection,
                snapshots_dir=snapshots_dir,
                **kwargs,
            ),
            frame_indexer_factory=lambda connection: indexer,
            live_qa_analysis_fps=1000,
            live_object_detection_fps=0,
            read_failure_limit=2,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        manager.start(self.camera_id)
        self.wait_for(lambda: manager.status().frames_processed >= 2)
        manager.stop()

        self.assertGreaterEqual(detector.calls, 2)
        self.assertTrue(hazard_pipeline.reset_called)
        self.assertTrue(hazard_pipeline.received_detections)
        self.assertIn("fire", {item["label"] for item in hazard_pipeline.received_detections[0]})
        self.assertIn("smoke", {item["label"] for item in hazard_pipeline.received_detections[0]})
        self.assertTrue(indexer.calls)
        self.assertTrue(indexer.calls[0]["raw_object_detections_tracked"])
        indexed_objects = indexer.calls[0]["raw_object_detections"]
        self.assertTrue(indexed_objects)
        self.assertTrue(
            all(item["track_id"] > 1_000_000 for item in indexed_objects)
        )
        self.assertTrue(indexer.reset_called)

        connection = self.connection_factory()
        rows = connection.execute(
            """
            SELECT se.event_type, se.metadata_json, a.alert_type, a.message
            FROM security_events se
            JOIN alerts a ON a.security_event_id = se.id
            ORDER BY se.event_type
            """
        ).fetchall()
        connection.close()

        by_event_type = {row["event_type"]: row for row in rows}
        self.assertEqual(
            set(by_event_type),
            {
                "fire",
                "smoke",
                "weapon_drawn",
                "knife_threat",
                "robbery_backpack",
                "robbery_phone",
                "robbery_motorbike",
            },
        )
        self.assertEqual(len(rows), 7)
        self.assertEqual(by_event_type["weapon_drawn"]["alert_type"], "weapon_drawn")
        self.assertEqual(by_event_type["knife_threat"]["alert_type"], "knife_threat")
        for event_type in ("robbery_backpack", "robbery_phone", "robbery_motorbike"):
            row = by_event_type[event_type]
            self.assertEqual(row["alert_type"], "theft")
            self.assertIn("Possible", row["message"])
            metadata = json.loads(row["metadata_json"])
            self.assertEqual(metadata["event_semantics"], "possible_interaction")
            self.assertIn("Possible", metadata["description"])
            self.assertEqual(metadata["model_name"], "dfine-s")
            self.assertGreater(metadata["object_track_id"], 1_000_000)
        for event_type in ("weapon_drawn", "knife_threat"):
            metadata = json.loads(by_event_type[event_type]["metadata_json"])
            self.assertEqual(metadata["event_semantics"], "presence")
            self.assertEqual(metadata["semantic_level"], "presence")
            self.assertNotIn("Possible", metadata["description"])
            self.assertGreater(metadata["object_track_id"], 1_000_000)
        object_track_ids = {
            json.loads(by_event_type[event_type]["metadata_json"])["object_track_id"]
            for event_type in (
                "weapon_drawn",
                "knife_threat",
                "robbery_backpack",
                "robbery_phone",
                "robbery_motorbike",
            )
        }
        self.assertEqual(len(object_track_ids), 5)
        self.assertEqual(by_event_type["fire"]["alert_type"], "fire")
        self.assertEqual(by_event_type["smoke"]["alert_type"], "smoke")

    def test_live_object_detections_are_rate_limited_and_reused_for_qna(self):
        class FakeDfineDetector:
            classes = ("person", "backpack")

            def __init__(self):
                self.calls = 0

            def detect_objects(self, _frame):
                self.calls += 1
                return [
                    {
                        "label": "backpack",
                        "confidence": 0.88,
                        "x1": 20,
                        "y1": 2,
                        "x2": 28,
                        "y2": 10,
                        "model_name": "dfine-s",
                        "model_version": "track-a-v22",
                    }
                ]

        class SlowLoopingCapture(LoopingCapture):
            def read(self):
                time.sleep(0.01)
                return self.opened, self.frame.copy()

        detector = FakeDfineDetector()
        indexer = FakeFrameIndexer()
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: SlowLoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={1: "Known Member"},
                object_detector=detector,
            ),
            hazard_pipeline_factory=lambda: HazardDetectionPipeline(enabled=False),
            frame_indexer_factory=lambda connection: indexer,
            live_qa_analysis_fps=20,
            live_object_detection_fps=2,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        manager.start(self.camera_id)
        self.wait_for(lambda: len(indexer.calls) >= 3)
        manager.stop()

        self.assertEqual(detector.calls, 1)
        indexed_detections = [
            call["raw_object_detections"]
            for call in indexer.calls[:3]
        ]
        self.assertTrue(all(detections for detections in indexed_detections))
        track_ids = {
            detections[0]["track_id"]
            for detections in indexed_detections
        }
        self.assertEqual(len(track_ids), 1)

    def test_hazard_pipeline_receives_freshness_for_cached_object_detections(self):
        class FakeDfineDetector:
            classes = ("person", "backpack")

            def detect_objects(self, _frame):
                return [
                    {
                        "label": "backpack",
                        "confidence": 0.88,
                        "x1": 20,
                        "y1": 2,
                        "x2": 28,
                        "y2": 10,
                        "model_name": "dfine-s",
                        "model_version": "track-a-v22",
                    }
                ]

        class FakeHazardPipeline:
            def __init__(self):
                self.observations = []

            def process_frame(
                self,
                _frame,
                _timestamp,
                *,
                raw_detections=None,
                raw_detections_fresh=True,
            ):
                self.observations.append(
                    (raw_detections, raw_detections_fresh)
                )
                return []

            def reset(self):
                pass

        detector = FakeDfineDetector()
        pipeline = FakeHazardPipeline()
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={1: "Known Member"},
                object_detector=detector,
            ),
            hazard_pipeline_factory=lambda: pipeline,
            live_qa_analysis_fps=0,
            live_object_detection_fps=2,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        manager.start(self.camera_id)
        self.wait_for(lambda: len(pipeline.observations) >= 3)
        manager.stop()

        self.assertTrue(all(item[0] for item in pipeline.observations[:3]))
        self.assertEqual(
            [item[1] for item in pipeline.observations[:3]],
            [True, False, False],
        )

    def test_degraded_fire_smoke_fallback_ignores_cached_detections(self):
        detections = [{"label": "fire", "confidence": 0.9}]
        common = {
            "fire_pipeline_state": "unavailable",
            "raw_detections": detections,
            "enable_fire_smoke_classes": False,
        }

        self.assertTrue(
            _should_use_fire_smoke_fallback(
                **common,
                object_detection_fresh=True,
            )
        )
        self.assertFalse(
            _should_use_fire_smoke_fallback(
                **common,
                object_detection_fresh=False,
            )
        )

    def test_slow_live_qna_indexing_waits_after_completion_before_next_sample(self):
        class SlowFrameIndexer:
            def __init__(self):
                self.call_times = []

            def index_frame(self, *_args, **_kwargs):
                self.call_times.append(time.perf_counter())
                time.sleep(0.15)

            def flush(self, *_args, **_kwargs):
                pass

            def reset(self):
                pass

        indexer = SlowFrameIndexer()
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={1: "Known Member"},
            ),
            frame_indexer_factory=lambda connection: indexer,
            live_qa_analysis_fps=10,
            live_object_detection_fps=0,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        manager.start(self.camera_id)
        self.wait_for(lambda: len(indexer.call_times) >= 3, timeout=2.0)
        manager.stop()

        intervals = [
            second - first
            for first, second in zip(indexer.call_times, indexer.call_times[1:])
        ]
        self.assertGreaterEqual(len(intervals), 2)
        self.assertTrue(all(interval >= 0.20 for interval in intervals))

    def test_live_performance_profile_is_applied_to_face_and_yolo_pipelines(self):
        class ConfigurablePersonTracker:
            def __init__(self):
                self.live_options = None

            def configure_live_inference(self, **kwargs):
                self.live_options = kwargs

            def get_object_class_names(self):
                return ["person"]

            def detect_objects(self, _frame, *, confidence=0.25):
                return []

        class ConfigurableEngine(FakeAnalysisEngine):
            def __init__(self, person_tracker):
                super().__init__(person_tracker=person_tracker)
                self.face_interval = None

            def configure_face_recognition_interval(self, interval_seconds):
                self.face_interval = interval_seconds

        tracker = ConfigurablePersonTracker()
        engine = ConfigurableEngine(tracker)
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=engine,
                member_names={},
            ),
            live_qa_analysis_fps=0,
            live_object_detection_fps=0,
            live_face_recognition_fps=3,
            live_yolo_image_size=384,
            live_yolo_half=False,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        manager.start(self.camera_id)
        self.wait_for(lambda: manager.status().frames_processed >= 1)
        manager.stop()

        self.assertAlmostEqual(engine.face_interval, 1.0 / 3.0)
        self.assertEqual(
            tracker.live_options,
            {"image_size": 384, "half": False},
        )

    def test_gpu_cpu_fallback_warning_is_emitted_when_profiler_is_disabled(self):
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={},
            ),
            live_qa_analysis_fps=0,
            live_object_detection_fps=0,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)
        diagnostics = {
            "nvidia_gpu_names": ["NVIDIA GeForce GTX 1650"],
            "yolo_actual_device": "cpu",
            "yolo_fallback_actual_device": "not_loaded",
            "insightface_actual_providers": {
                "detection": ["CPUExecutionProvider"],
                "recognition": ["CPUExecutionProvider"],
            },
        }

        with (
            patch.dict("os.environ", {"LIVE_PIPELINE_PROFILE": "0"}),
            patch(
                "backend.services.surveillance_manager."
                "collect_live_runtime_diagnostics",
                return_value=diagnostics,
            ) as collect_diagnostics,
            patch("backend.services.surveillance_manager.logger.warning") as warning,
            patch("backend.services.surveillance_manager.DFINE_ENABLED", False),
            patch(
                "backend.services.surveillance_manager.HAZARD_DETECTION_ENABLED",
                False,
            ),
        ):
            manager.start(self.camera_id)
            self.wait_for(lambda: manager.status().frames_processed >= 2)
            stopped = manager.stop()

        self.assertEqual(stopped.state, LiveSurveillanceState.STOPPED)
        collect_diagnostics.assert_called_once()
        self.assertTrue(
            any(
                call.args and "NVIDIA GPU detected" in " ".join(map(str, call.args))
                for call in warning.call_args_list
            )
        )

    def test_live_pipeline_runtime_diagnostic_failure_does_not_fail_session(self):
        class ProfiledEngine(FakeAnalysisEngine):
            def configure_timing_callback(self, callback):
                self.timing_callback = callback

        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=ProfiledEngine(),
                member_names={},
            ),
            live_qa_analysis_fps=0,
            live_object_detection_fps=0,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        with (
            patch.dict("os.environ", {"LIVE_PIPELINE_PROFILE": "1"}),
            patch(
                "backend.services.surveillance_manager.collect_live_runtime_diagnostics",
                side_effect=Exception("unexpected provider failure"),
            ),
            patch("backend.services.surveillance_manager.DFINE_ENABLED", False),
            patch(
                "backend.services.surveillance_manager.HAZARD_DETECTION_ENABLED",
                False,
            ),
        ):
            manager.start(self.camera_id)
            self.wait_for(lambda: manager.status().frames_processed >= 2)
            stopped = manager.stop()

        self.assertEqual(stopped.state, LiveSurveillanceState.STOPPED)
        self.assertNotIn("unexpected provider failure", stopped.error_message or "")

    def test_object_detector_inference_failure_degrades_without_failing_session(self):
        class FailingObjectDetector:
            def __init__(self):
                self.calls = 0

            def detect_objects(self, _frame):
                self.calls += 1
                raise RuntimeError("D-FINE inference unavailable")

        detector = FailingObjectDetector()
        engine = FakeAnalysisEngine()
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=engine,
                member_names={},
                object_detector=detector,
            ),
            read_failure_limit=2,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        started = manager.start(self.camera_id)
        self.wait_for(lambda: manager.status().frames_processed >= 2)
        running = manager.status()
        stopped = manager.stop()

        self.assertEqual(running.state, LiveSurveillanceState.RUNNING)
        self.assertIn("D-FINE inference unavailable", running.error_message)
        self.assertEqual(detector.calls, 1)
        self.assertEqual(stopped.state, LiveSurveillanceState.STOPPED)
        object_capability = stopped.capabilities["object_detection"]
        self.assertEqual(object_capability["state"], "unavailable")
        self.assertFalse(object_capability["active"])
        self.assertEqual(object_capability["supported_classes"], [])
        self.assertIn("D-FINE inference failed", object_capability["error"])
        self.assertIn("object_detection=unavailable", stopped.error_message)

        connection = self.connection_factory()
        session = connection.execute(
            "SELECT status, error_message FROM surveillance_sessions WHERE id = ?",
            (started.session_id,),
        ).fetchone()
        connection.close()
        self.assertEqual(session["status"], "stopped")
        self.assertIn("D-FINE inference unavailable", session["error_message"])

    def test_disabled_dfine_uses_yolo_tracker_fallback_and_reports_classes(self):
        class FakeYoloFallback:
            def __init__(self):
                self.calls = 0

            def get_object_class_names(self):
                return ["person", "knife", "backpack"]

            def detect_objects(self, _frame, *, confidence=0.25):
                self.calls += 1
                return [{
                    "label": "backpack",
                    "confidence": 0.88,
                    "x1": 20,
                    "y1": 2,
                    "x2": 28,
                    "y2": 10,
                }]

        class EmptyFireSmokeDetector:
            def predict(self, _frame):
                return []

        class EmptyExplosionVerifier:
            def push_frame(self, _frame, _timestamp):
                return None

            def reset(self):
                pass

        fallback = FakeYoloFallback()
        engine = FakeAnalysisEngine(person_tracker=fallback)
        pipeline = HazardDetectionPipeline(
            enabled=False,
            fire_smoke_detector=EmptyFireSmokeDetector(),
            explosion_verifier=EmptyExplosionVerifier(),
        )
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=engine,
                member_names={},
                object_detector=None,
            ),
            hazard_pipeline_factory=lambda: pipeline,
            live_object_detection_fps=0,
            read_failure_limit=2,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        with patch("backend.services.surveillance_manager.DFINE_ENABLED", False), patch(
            "backend.services.surveillance_manager.HAZARD_DETECTION_ENABLED", False
        ):
            manager.start(self.camera_id)
            self.wait_for(
                lambda: manager.status().frames_processed >= 2
                and manager.status().capabilities.get("object_detection", {}).get("state")
                == "degraded_fallback"
            )
            stopped = manager.stop()

        object_capability = stopped.capabilities["object_detection"]
        self.assertGreaterEqual(fallback.calls, 2)
        self.assertTrue(object_capability["active"])
        self.assertEqual(object_capability["state"], "degraded_fallback")
        self.assertTrue(object_capability["degraded_fallback"])
        self.assertEqual(
            object_capability["supported_classes"],
            ["person", "knife", "backpack"],
        )
        self.assertIn("D-FINE is disabled", object_capability["error"])
        self.assertEqual(stopped.capabilities["fire_smoke"]["state"], "degraded_fallback")
        self.assertEqual(stopped.capabilities["fire_smoke"]["supported_classes"], ["fire"])
        self.assertEqual(stopped.capabilities["explosion"]["state"], "disabled")
        self.assertIn("object_detection=degraded_fallback", stopped.error_message)
        self.assertIn("explosion=disabled", stopped.error_message)

    def test_disabled_hazard_pipeline_keeps_dfine_fire_smoke_detections(self):
        class FakeDfineDetector:
            classes = ("person", "fire", "smoke")

            def detect_objects(self, _frame):
                return [
                    {
                        "label": "fire",
                        "confidence": 0.91,
                        "x1": 15,
                        "y1": 2,
                        "x2": 25,
                        "y2": 12,
                        "model_name": "dfine-s",
                        "model_version": "track-a-v22",
                    },
                    {
                        "label": "smoke",
                        "confidence": 0.89,
                        "x1": 15,
                        "y1": 14,
                        "x2": 25,
                        "y2": 19,
                        "model_name": "dfine-s",
                        "model_version": "track-a-v22",
                    },
                ]

        class EmptyFireSmokeDetector:
            def predict(self, _frame):
                raise AssertionError("Disabled pipeline must not run fire/smoke model")

        class EmptyExplosionVerifier:
            def push_frame(self, _frame, _timestamp):
                raise AssertionError("Disabled pipeline must not run explosion model")

            def reset(self):
                pass

        detector = FakeDfineDetector()
        pipeline = HazardDetectionPipeline(
            enabled=False,
            fire_smoke_detector=EmptyFireSmokeDetector(),
            explosion_verifier=EmptyExplosionVerifier(),
        )
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={},
                object_detector=detector,
            ),
            hazard_pipeline_factory=lambda: pipeline,
            read_failure_limit=2,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        with patch("backend.services.surveillance_manager.DFINE_ENABLED", True), patch(
            "backend.services.surveillance_manager.HAZARD_DETECTION_ENABLED", False
        ):
            manager.start(self.camera_id)
            self.wait_for(lambda: manager.status().frames_processed >= 2)
            stopped = manager.stop()

        fire_smoke = stopped.capabilities["fire_smoke"]
        self.assertEqual(fire_smoke["state"], "ready")
        self.assertTrue(fire_smoke["active"])
        self.assertEqual(fire_smoke["source"], "dfine")
        self.assertEqual(fire_smoke["supported_classes"], ["fire", "smoke"])
        self.assertEqual(fire_smoke["pipeline_state"], "disabled")
        self.assertEqual(stopped.capabilities["explosion"]["state"], "disabled")

        connection = self.connection_factory()
        events = connection.execute(
            "SELECT event_type FROM security_events ORDER BY event_type"
        ).fetchall()
        connection.close()
        self.assertEqual({row["event_type"] for row in events}, {"fire", "smoke"})

    def test_hazard_detector_failures_are_exposed_per_capability(self):
        class FailingFireSmokeDetector:
            def predict(self, _frame):
                raise RuntimeError("fire model crashed")

        class FailingExplosionVerifier:
            def push_frame(self, _frame, _timestamp):
                raise RuntimeError("explosion model crashed")

            def reset(self):
                pass

        pipeline = HazardDetectionPipeline(
            enabled=True,
            fire_smoke_detector=FailingFireSmokeDetector(),
            explosion_verifier=FailingExplosionVerifier(),
            fire_smoke_analysis_fps=100,
        )
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(source),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={},
                object_detector=None,
            ),
            hazard_pipeline_factory=lambda: pipeline,
            read_failure_limit=2,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        with patch("backend.services.surveillance_manager.DFINE_ENABLED", False), patch(
            "backend.services.surveillance_manager.HAZARD_DETECTION_ENABLED", True
        ):
            manager.start(self.camera_id)
            self.wait_for(
                lambda: manager.status().capabilities.get("fire_smoke", {}).get("state")
                == "unavailable"
                and manager.status().capabilities.get("explosion", {}).get("state")
                == "unavailable"
            )
            stopped = manager.stop()

        fire_smoke = stopped.capabilities["fire_smoke"]
        explosion = stopped.capabilities["explosion"]
        self.assertEqual(fire_smoke["state"], "unavailable")
        self.assertIn("fire model crashed", fire_smoke["error"])
        self.assertEqual(explosion["state"], "unavailable")
        self.assertIn("explosion model crashed", explosion["error"])
        self.assertIn("fire_smoke=unavailable", stopped.error_message)
        self.assertIn("explosion=unavailable", stopped.error_message)

    def test_start_rejects_missing_and_inactive_camera(self):
        with self.assertRaises(SurveillanceCameraNotFoundError):
            self.manager.start(999)
        with self.assertRaises(SurveillanceCameraInactiveError):
            self.manager.start(self.inactive_camera_id)

    def test_second_start_is_rejected_and_stop_is_not_idempotent(self):
        self.manager.start(self.camera_id)
        self.wait_for(lambda: self.manager.status().frames_processed >= 1)

        with self.assertRaises(SurveillanceAlreadyRunningError):
            self.manager.start(self.camera_id)

        self.manager.stop()
        with self.assertRaises(SurveillanceNotRunningError):
            self.manager.stop()

    def test_open_failure_marks_session_failed(self):
        manager = LiveSurveillanceManager(
            connection_factory=self.connection_factory,
            capture_factory=lambda source: LoopingCapture(
                source,
                opened=False,
            ),
            runtime_factory=lambda connection: AnalysisRuntime(
                engine=FakeAnalysisEngine(),
                member_names={},
            ),
            live_qa_analysis_fps=0,
            stop_timeout_seconds=1,
        )
        self.addCleanup(manager.shutdown)

        started = manager.start(self.camera_id)
        self.wait_for(
            lambda: manager.status().state is LiveSurveillanceState.FAILED
        )
        failed = manager.status()

        self.assertEqual(failed.session_id, started.session_id)
        self.assertFalse(failed.running)
        self.assertIn("Could not open camera source", failed.error_message)

        connection = self.connection_factory()
        session = connection.execute(
            """
            SELECT status, error_message
            FROM surveillance_sessions
            WHERE id = ?
            """,
            (failed.session_id,),
        ).fetchone()
        connection.close()
        self.assertEqual(session["status"], "failed")
        self.assertIn("Could not open camera source", session["error_message"])


if __name__ == "__main__":
    unittest.main()
