import unittest
from unittest.mock import patch

import numpy as np

from backend.ai.person_tracker import YoloByteTracker


class _FakeModel:
    def __init__(self, names):
        self.names = names
        self.kwargs = None
        self.predictions = []

    def track(self, **kwargs):
        self.kwargs = kwargs
        return []

    def predict(self, **kwargs):
        self.kwargs = kwargs
        return self.predictions


class _FakeTensor:
    def __init__(self, value):
        self.value = np.asarray(value)

    def item(self):
        return float(self.value)

    def cpu(self):
        return self

    def numpy(self):
        return self.value

    def __getitem__(self, index):
        return _FakeTensor(self.value[index])


class _FakeBox:
    def __init__(self, class_id, confidence, coordinates):
        self.cls = _FakeTensor(class_id)
        self.conf = _FakeTensor(confidence)
        self.xyxy = _FakeTensor([coordinates])


class _FakeResult:
    def __init__(self, names, boxes):
        self.names = names
        self.boxes = boxes


class PersonTrackerClassMappingTests(unittest.TestCase):
    def test_person_class_is_resolved_by_name_not_assumed_zero(self):
        model = _FakeModel({0: "car", 2: "person", 3: "knife"})
        tracker = YoloByteTracker()
        with patch.object(tracker, "_get_model", return_value=model):
            self.assertEqual(tracker.track_frame(np.zeros((8, 8, 3), dtype=np.uint8)), [])
        self.assertEqual(model.kwargs["classes"], [2])

    def test_missing_person_class_fails_closed(self):
        model = _FakeModel({0: "car", 1: "truck"})
        tracker = YoloByteTracker()
        with (
            patch.object(tracker, "_get_model", return_value=model),
            self.assertRaisesRegex(RuntimeError, "exactly one 'person'"),
        ):
            tracker.track_frame(np.zeros((8, 8, 3), dtype=np.uint8))
        self.assertIsNone(model.kwargs)

    def test_live_inference_profile_passes_image_size_and_half_precision(self):
        model = _FakeModel({0: "person"})
        tracker = YoloByteTracker()
        tracker.configure_live_inference(image_size=416, half=False)

        with patch.object(tracker, "_get_model", return_value=model):
            tracker.track_frame(np.zeros((8, 8, 3), dtype=np.uint8))

        self.assertEqual(model.kwargs["imgsz"], 416)
        self.assertIn(model.kwargs.get("quantize", model.kwargs.get("half")), (32, False))

    def test_live_profile_disables_half_precision_when_cuda_is_unavailable(self):
        model = _FakeModel({0: "person"})
        tracker = YoloByteTracker()
        with patch("torch.cuda.is_available", return_value=False):
            tracker.configure_live_inference(image_size=416, half=True)

        with patch.object(tracker, "_get_model", return_value=model):
            tracker.track_frame(np.zeros((8, 8, 3), dtype=np.uint8))

        self.assertIn(model.kwargs.get("quantize", model.kwargs.get("half")), (32, False))

    def test_live_profile_disables_half_precision_for_an_explicit_cpu_device(self):
        model = _FakeModel({0: "person"})
        tracker = YoloByteTracker(device="cpu")
        with patch("torch.cuda.is_available", return_value=True):
            tracker.configure_live_inference(image_size=416, half=True)

        with patch.object(tracker, "_get_model", return_value=model):
            tracker.track_frame(np.zeros((8, 8, 3), dtype=np.uint8))

        self.assertIn(model.kwargs.get("quantize", model.kwargs.get("half")), (32, False))

    def test_live_profile_requests_fp16_when_cuda_is_available(self):
        model = _FakeModel({0: "person"})
        tracker = YoloByteTracker()
        with patch("torch.cuda.is_available", return_value=True):
            tracker.configure_live_inference(image_size=416, half=True)

        with patch.object(tracker, "_get_model", return_value=model):
            tracker.track_frame(np.zeros((8, 8, 3), dtype=np.uint8))

        precision = model.kwargs.get("quantize")
        if precision is not None:
            self.assertEqual(precision, 16)
        else:
            self.assertTrue(model.kwargs["half"])

    def test_yolo_object_fallback_uses_live_inference_options(self):
        model = _FakeModel({0: "person"})
        tracker = YoloByteTracker()
        tracker.configure_live_inference(image_size=416, half=False)

        with patch.object(tracker, "_get_object_model", return_value=model):
            self.assertEqual(
                tracker.detect_objects(np.zeros((8, 8, 3), dtype=np.uint8)),
                [],
            )

        self.assertEqual(model.kwargs["imgsz"], 416)
        self.assertIn(model.kwargs.get("quantize", model.kwargs.get("half")), (32, False))

    def test_yolo_object_fallback_uses_the_same_runtime_precision_adapter(self):
        model = _FakeModel({0: "person"})
        tracker = YoloByteTracker()
        with patch("torch.cuda.is_available", return_value=True), patch.object(
            YoloByteTracker,
            "_resolve_live_precision_options",
            return_value={"quantize": 16},
        ):
            tracker.configure_live_inference(image_size=416, half=True)

        with patch.object(tracker, "_get_object_model", return_value=model):
            tracker.detect_objects(np.zeros((8, 8, 3), dtype=np.uint8))

        self.assertEqual(model.kwargs["imgsz"], 416)
        self.assertEqual(model.kwargs["quantize"], 16)
        self.assertNotIn("half", model.kwargs)

    def test_raw_person_detections_do_not_require_or_return_track_ids(self):
        model = _FakeModel({0: "car", 2: "person"})
        model.predictions = [
            _FakeResult(
                model.names,
                [_FakeBox(2, 0.83, [1.2, 2.4, 7.1, 9.0])],
            )
        ]
        tracker = YoloByteTracker(device="cpu")

        with patch.object(tracker, "_get_object_model", return_value=model):
            detections = tracker.detect_persons(
                np.zeros((8, 8, 3), dtype=np.uint8),
                confidence=0.2,
            )

        self.assertEqual(model.kwargs["classes"], [2])
        self.assertEqual(model.kwargs["conf"], 0.2)
        self.assertEqual(model.kwargs["device"], "cpu")
        self.assertEqual(
            detections,
            [{
                "label": "person",
                "confidence": 0.83,
                "x1": 1,
                "y1": 2,
                "x2": 8,
                "y2": 8,
            }],
        )
        self.assertNotIn("track_id", detections[0])

    def test_weapon_threshold_does_not_lower_other_object_threshold(self):
        names = {0: "person", 1: "knife", 2: "backpack"}
        model = _FakeModel(names)
        model.predictions = [
            _FakeResult(
                names,
                [
                    _FakeBox(1, 0.18, [1, 1, 5, 5]),
                    _FakeBox(2, 0.18, [2, 2, 6, 6]),
                    _FakeBox(2, 0.28, [3, 3, 7, 7]),
                ],
            )
        ]
        tracker = YoloByteTracker(device="cpu")

        with patch.object(tracker, "_get_object_model", return_value=model):
            detections = tracker.detect_objects(
                np.zeros((8, 8, 3), dtype=np.uint8),
                confidence=0.25,
                weapon_confidence=0.15,
            )

        self.assertEqual(model.kwargs["conf"], 0.15)
        self.assertEqual(model.kwargs["device"], "cpu")
        self.assertEqual([item["label"] for item in detections], ["knife", "backpack"])
        self.assertEqual([item["confidence"] for item in detections], [0.18, 0.28])

    def test_raw_person_detection_rejects_invalid_confidence(self):
        tracker = YoloByteTracker()
        with self.assertRaisesRegex(ValueError, r"in \[0,1\]"):
            tracker.detect_persons(
                np.zeros((8, 8, 3), dtype=np.uint8),
                confidence=float("nan"),
            )

    def test_tracker_inference_can_be_forced_to_cpu(self):
        model = _FakeModel({0: "person"})
        tracker = YoloByteTracker(device="cpu")

        with patch.object(tracker, "_get_model", return_value=model):
            self.assertEqual(tracker.track_frame(np.zeros((8, 8, 3), dtype=np.uint8)), [])

        self.assertEqual(model.kwargs["device"], "cpu")


if __name__ == "__main__":
    unittest.main()
