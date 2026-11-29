import unittest

import numpy as np

from backend.ai.contracts import BoundingBox
from backend.ai.explosion_verifier import ExplosionVerifier
from backend.ai.hazard_pipeline import HazardDetectionPipeline
from backend.ai.threat_detector import ThreatAndObjectDetector, ThreatEvent
from backend.app.models import ThreatType


class _FakeFireSmokeDetector:
    def __init__(self, predictions):
        self.predictions = predictions
        self.calls = 0

    def predict(self, _frame):
        self.calls += 1
        return list(self.predictions)


class _FakeExplosionVerifier:
    def __init__(self, event=None):
        self.event = event
        self.calls = 0
        self.reset_calls = 0

    def push_frame(self, _frame, _timestamp):
        self.calls += 1
        return self.event

    def reset(self):
        self.reset_calls += 1


class _FailingFireSmokeDetector:
    def predict(self, _frame):
        raise RuntimeError("missing fire model")


class _FailingExplosionVerifier:
    def __init__(self):
        self.calls = 0

    def push_frame(self, _frame, _timestamp):
        self.calls += 1
        raise RuntimeError("missing explosion model")

    def reset(self):
        pass


class _UnexpectedFireSmokeDetector:
    def predict(self, _frame):
        raise ValueError("invalid model output")


class _UnexpectedExplosionVerifier(_FailingExplosionVerifier):
    def push_frame(self, _frame, _timestamp):
        self.calls += 1
        raise ValueError("invalid temporal model output")


class _ScoredExplosionVerifier(ExplosionVerifier):
    def __init__(self, score: float):
        super().__init__(
            model_path="unused.torchscript",
            confidence=0.70,
            analysis_fps=2,
            clip_frames=2,
            window_seconds=1,
            stride_seconds=0.1,
        )
        self.score = score

    def _predict_probability(self, frames):
        return self.score


class HazardPipelineTestCase(unittest.TestCase):
    def setUp(self):
        self.frame = np.zeros((32, 32, 3), dtype=np.uint8)

    def test_dfine_detections_reuse_confirmation_without_fire_smoke_yolo(self):
        fire = _FakeFireSmokeDetector([])
        explosion = _FakeExplosionVerifier()
        pipeline = HazardDetectionPipeline(enabled=True, fire_smoke_detector=fire,
                                           explosion_verifier=explosion, fire_smoke_analysis_fps=10)
        raw = [{"label": "fire", "confidence": .9, "x1": 1, "y1": 1, "x2": 20, "y2": 20}]
        self.assertEqual(pipeline.process_frame(self.frame, 0, raw_detections=raw), [])
        events = pipeline.process_frame(self.frame, .11, raw_detections=raw)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].model_name, "dfine-s")
        self.assertEqual(fire.calls, 0)
        self.assertEqual(explosion.calls, 2)

    def test_cached_dfine_detections_do_not_advance_fire_smoke_confirmation(self):
        fire = _FakeFireSmokeDetector([])
        explosion = _FakeExplosionVerifier()
        pipeline = HazardDetectionPipeline(
            enabled=True,
            fire_smoke_detector=fire,
            explosion_verifier=explosion,
            fire_smoke_analysis_fps=4,
            fire_smoke_min_confirmations=2,
        )
        raw = [{"label": "fire", "confidence": .9, "x1": 1, "y1": 1, "x2": 20, "y2": 20}]

        self.assertEqual(
            pipeline.process_frame(
                self.frame,
                0.0,
                raw_detections=raw,
                raw_detections_fresh=True,
            ),
            [],
        )
        self.assertEqual(
            pipeline.process_frame(
                self.frame,
                0.25,
                raw_detections=raw,
                raw_detections_fresh=False,
            ),
            [],
        )
        events = pipeline.process_frame(
            self.frame,
            0.5,
            raw_detections=raw,
            raw_detections_fresh=True,
        )

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].threat_type, ThreatType.FIRE)
        self.assertEqual(fire.calls, 0)
        self.assertEqual(explosion.calls, 3)

    def test_dfine_fire_smoke_are_indexable_without_duplicate_threat_events(self):
        detector = ThreatAndObjectDetector(
            enable_flame_fallback=False,
            enable_fire_smoke_classes=False,
        )

        objects, threats = detector.evaluate_detections(
            [
                {
                    "label": "fire",
                    "confidence": 0.91,
                    "x1": 1,
                    "y1": 2,
                    "x2": 20,
                    "y2": 24,
                    "model_name": "dfine-s",
                    "model_version": "track-a-v22",
                }
            ]
        )

        self.assertEqual([item.label for item in objects], ["fire"])
        self.assertEqual(threats, [])

    def test_disabled_pipeline_never_initializes_or_emits(self):
        fire = _FakeFireSmokeDetector([])
        explosion = _FakeExplosionVerifier()
        pipeline = HazardDetectionPipeline(
            enabled=False,
            fire_smoke_detector=fire,
            explosion_verifier=explosion,
        )

        self.assertEqual(pipeline.process_frame(self.frame, 0.0), [])
        self.assertEqual(fire.calls, 0)
        self.assertEqual(explosion.calls, 0)

    def test_fire_requires_confirmation_and_keeps_model_score(self):
        prediction = ThreatEvent(
            threat_type=ThreatType.FIRE,
            confidence=0.83,
            description_en="fire",
            detected_label="fire",
            model_name="test-yolo",
            model_version="fire-v1",
        )
        pipeline = HazardDetectionPipeline(
            enabled=True,
            fire_smoke_detector=_FakeFireSmokeDetector([prediction]),
            explosion_verifier=_FakeExplosionVerifier(),
            fire_smoke_analysis_fps=10,
            fire_smoke_min_confirmations=2,
            confirmation_window_seconds=1.0,
            event_cooldown_seconds=3.0,
        )

        self.assertEqual(pipeline.process_frame(self.frame, 0.0), [])
        emitted = pipeline.process_frame(self.frame, 0.11)

        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].threat_type, ThreatType.FIRE)
        self.assertAlmostEqual(emitted[0].confidence, 0.83)
        self.assertEqual(emitted[0].model_version, "fire-v1")
        self.assertEqual(emitted[0].metadata["confirmations"], 2)

    def test_confirmation_uses_current_frame_evidence_not_earlier_peak(self):
        detector = _FakeFireSmokeDetector([])
        pipeline = HazardDetectionPipeline(
            enabled=True,
            fire_smoke_detector=detector,
            explosion_verifier=_FakeExplosionVerifier(),
            fire_smoke_analysis_fps=10,
            fire_smoke_min_confirmations=2,
            event_cooldown_seconds=3,
        )
        detector.predictions = [
            ThreatEvent(
                threat_type=ThreatType.FIRE,
                confidence=0.95,
                description_en="early candidate",
                bounding_box=BoundingBox(10, 10, 70, 80),
                detected_label="fire",
            )
        ]
        self.assertEqual(pipeline.process_frame(self.frame, 0.0), [])
        detector.predictions = [
            ThreatEvent(
                threat_type=ThreatType.FIRE,
                confidence=0.60,
                description_en="confirming frame",
                bounding_box=BoundingBox(12, 12, 72, 82),
                detected_label="fire",
            )
        ]
        emitted = pipeline.process_frame(self.frame, 0.11)

        self.assertEqual(len(emitted), 1)
        self.assertAlmostEqual(emitted[0].confidence, 0.60)
        self.assertEqual(
            emitted[0].bounding_box,
            BoundingBox(12, 12, 72, 82),
        )
        self.assertAlmostEqual(
            emitted[0].metadata["confirmation_peak_confidence"],
            0.95,
        )

    def test_temporal_verifier_emits_only_above_threshold(self):
        positive = _ScoredExplosionVerifier(0.91)
        self.assertIsNone(positive.push_frame(self.frame, 0.0))
        event = positive.push_frame(self.frame, 0.5)
        self.assertIsNotNone(event)
        self.assertEqual(event.threat_type, ThreatType.EXPLOSION)
        self.assertAlmostEqual(event.confidence, 0.91)

        negative = _ScoredExplosionVerifier(0.40)
        self.assertIsNone(negative.push_frame(self.frame, 0.0))
        self.assertIsNone(negative.push_frame(self.frame, 0.5))

    def test_temporal_verifier_accepts_real_25fps_to_8fps_cadence(self):
        verifier = _ScoredExplosionVerifier(0.91)
        verifier.analysis_fps = 8.0
        verifier.clip_frames = 16
        verifier.window_seconds = 2.0
        emitted = None
        for index in range(16):
            emitted = verifier.push_frame(self.frame, index * 0.12)
        self.assertIsNotNone(emitted)
        self.assertEqual(emitted.threat_type, ThreatType.EXPLOSION)

    def test_missing_models_degrade_without_killing_stream(self):
        explosion = _FailingExplosionVerifier()
        pipeline = HazardDetectionPipeline(
            enabled=True,
            fire_smoke_detector=_FailingFireSmokeDetector(),
            explosion_verifier=explosion,
            fire_smoke_analysis_fps=4,
        )

        self.assertEqual(pipeline.process_frame(self.frame, 0.0), [])
        self.assertEqual(pipeline.process_frame(self.frame, 1.0), [])
        self.assertEqual(explosion.calls, 1)

    def test_non_runtime_inference_errors_degrade_capabilities_without_escaping(self):
        pipeline = HazardDetectionPipeline(
            enabled=True,
            fire_smoke_detector=_UnexpectedFireSmokeDetector(),
            explosion_verifier=_UnexpectedExplosionVerifier(),
            fire_smoke_analysis_fps=10,
        )

        self.assertEqual(pipeline.process_frame(self.frame, 0.0), [])
        self.assertFalse(pipeline.fire_smoke_available)
        self.assertFalse(pipeline.explosion_available)
        self.assertIn("ValueError", pipeline._fire_smoke_error)
        self.assertIn("ValueError", pipeline._explosion_error)

    def test_spatially_separate_fires_are_confirmed_independently(self):
        predictions = [
            ThreatEvent(
                threat_type=ThreatType.FIRE,
                confidence=0.81,
                description_en="fire one",
                bounding_box=BoundingBox(10, 10, 80, 80),
                detected_label="fire",
            ),
            ThreatEvent(
                threat_type=ThreatType.FIRE,
                confidence=0.86,
                description_en="fire two",
                bounding_box=BoundingBox(400, 20, 480, 100),
                detected_label="fire",
            ),
        ]
        pipeline = HazardDetectionPipeline(
            enabled=True,
            fire_smoke_detector=_FakeFireSmokeDetector(predictions),
            explosion_verifier=_FakeExplosionVerifier(),
            fire_smoke_analysis_fps=10,
            fire_smoke_min_confirmations=2,
            event_cooldown_seconds=3,
        )
        self.assertEqual(pipeline.process_frame(self.frame, 0.0), [])
        emitted = pipeline.process_frame(self.frame, 0.11)
        self.assertEqual(len(emitted), 2)
        self.assertEqual(
            sorted(round(event.confidence, 2) for event in emitted),
            [0.81, 0.86],
        )

    def test_small_bbox_jitter_does_not_split_same_fire_region(self):
        detector = _FakeFireSmokeDetector([])
        pipeline = HazardDetectionPipeline(
            enabled=True,
            fire_smoke_detector=detector,
            explosion_verifier=_FakeExplosionVerifier(),
            fire_smoke_analysis_fps=10,
            fire_smoke_min_confirmations=2,
            event_cooldown_seconds=3,
        )
        detector.predictions = [
            ThreatEvent(
                threat_type=ThreatType.FIRE,
                confidence=0.80,
                description_en="fire",
                bounding_box=BoundingBox(120, 20, 198, 110),
                detected_label="fire",
            )
        ]
        self.assertEqual(pipeline.process_frame(self.frame, 0.0), [])
        detector.predictions = [
            ThreatEvent(
                threat_type=ThreatType.FIRE,
                confidence=0.88,
                description_en="fire",
                bounding_box=BoundingBox(124, 22, 202, 112),
                detected_label="fire",
            )
        ]
        emitted = pipeline.process_frame(self.frame, 0.11)

        self.assertEqual(len(emitted), 1)
        self.assertAlmostEqual(emitted[0].confidence, 0.88)


if __name__ == "__main__":
    unittest.main()
