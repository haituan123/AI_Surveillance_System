import unittest
from types import SimpleNamespace

import numpy as np

from backend.ai.action_detector import ActionResult
from backend.app.models import ThreatType
from backend.services.uploaded_video_analyzer import UploadedVideoAnalyzer
from backend.tests.test_video_analysis_manager import FakeVideoEngine


class UploadedVideoAnalyzerTests(unittest.TestCase):
    def make_analyzer(self, analysis_fps=5, heavy_fps=2):
        engine = FakeVideoEngine()
        engine.calls = []
        original = engine.analyze_frame

        def analyze(frame, **kwargs):
            engine.calls.append(kwargs["frame_index"])
            return original(frame, **kwargs)

        engine.analyze_frame = analyze
        object_calls = []

        def detect(frame):
            object_calls.append(1)
            return [{"label": label, "confidence": 0.9, "x1": 2, "y1": 2,
                     "x2": 8, "y2": 12} for label in ("knife", "backpack")]

        engine.person_tracker = SimpleNamespace(detect_objects=detect)
        action_lengths = []

        def verify(frames, **kwargs):
            action_lengths.append(len(frames))
            return ActionResult(ThreatType.FIGHTING, 0.8, True, "Test action")

        verifier = SimpleNamespace(verify_clip=verify, provenance="heuristic")
        analyzer = UploadedVideoAnalyzer(engine, {}, analysis_fps, heavy_fps, verifier)
        return analyzer, engine, object_calls, action_lengths

    def test_deterministic_sampling_bounded_frames_and_heavy_cadence(self):
        analyzer, engine, objects, actions = self.make_analyzer()
        frame = np.zeros((20, 30, 3), dtype=np.uint8)
        for index in range(250):
            timestamp = index / 25
            if analyzer.due(timestamp):
                analyzer.analyze(frame, index, timestamp)
        self.assertEqual(engine.calls, list(range(0, 250, 5)))
        self.assertEqual(len(objects), 20)
        self.assertEqual(len(analyzer.frames), 16)
        self.assertTrue(all(count <= 16 for count in actions))
        self.assertEqual(analyzer.frames[0].shape, (180, 320, 3))
        self.assertLessEqual(len(analyzer.attributes.movement_tracker.tracks_history[1]), 15)
        analyzer.reset()
        self.assertEqual(len(analyzer.frames), 0)
        self.assertEqual(analyzer.attributes.movement_tracker.tracks_history, {})

    def test_metadata_propagation_and_no_stale_heavy_detections(self):
        analyzer, _, _, _ = self.make_analyzer()
        frame = np.zeros((20, 30, 3), dtype=np.uint8)
        _, first, _ = analyzer.analyze(frame, 0, 0)
        self.assertEqual(first.objects[0].label, "knife")
        self.assertEqual(first.tracks[0].attributes.top_color, "black")
        self.assertIn("backpack", first.tracks[0].attributes.accessories)
        _, light, _ = analyzer.analyze(frame, 5, 0.2)
        self.assertFalse(light.heavy_analysis_performed)
        self.assertEqual(light.objects, [])
        _, heavy, threats = analyzer.analyze(frame, 15, 0.6)
        self.assertIn("fighting", heavy.action_labels)
        self.assertEqual(heavy.actions[0].provenance, "heuristic")
        self.assertIn(ThreatType.FIGHTING, [t.threat_type for t in threats])
        self.assertIn("knife_threat", [t.threat_type for t in heavy.threats])

    def test_invalid_rates_rejected(self):
        for rate in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.make_analyzer(analysis_fps=rate)
