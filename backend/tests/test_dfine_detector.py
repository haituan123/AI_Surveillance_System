import unittest

import numpy as np

from backend.ai.dfine_detector import (
    CLASSES,
    MAX_DETECTIONS,
    DFINEDetector,
    decode,
    preprocess,
)


class DFINEDetectorTests(unittest.TestCase):
    def test_canonical_class_order_and_invalid_ids_are_filtered(self):
        _, geometry = preprocess(np.zeros((320, 640, 3), dtype=np.uint8))
        predictions = {
            "labels": np.arange(14),
            "scores": np.full(14, 0.9, dtype=np.float32),
            "boxes": np.tile(np.asarray([100, 180, 200, 280], dtype=np.float32), (14, 1)),
        }

        rows = decode(predictions, geometry, 0.25)

        self.assertEqual(tuple(row["label"] for row in rows), CLASSES)
        self.assertEqual(
            CLASSES,
            (
                "person", "fire", "smoke", "gun", "knife", "backpack",
                "handbag", "suitcase", "phone", "laptop", "motorcycle", "bicycle",
            ),
        )
        self.assertEqual(rows[0]["model_name"], "dfine-s")
        self.assertEqual(rows[0]["model_version"], "track-a-v22")
        self.assertEqual(
            tuple(rows[0][key] for key in ("x1", "y1", "x2", "y2")),
            (100, 20, 200, 120),
        )

    def test_preprocess_matches_track_a_rgb_letterbox_without_imagenet_norm(self):
        frame = np.zeros((100, 200, 3), dtype=np.uint8)
        frame[:, :, 2] = 255  # BGR red.

        image, geometry = preprocess(frame)

        self.assertEqual(image.shape, (3, 640, 640))
        self.assertEqual(geometry, (200, 100, 640, 320, 0, 160))
        self.assertAlmostEqual(float(image[0, 320, 320]), 1.0, places=6)
        self.assertAlmostEqual(float(image[1, 320, 320]), 0.0, places=6)
        self.assertAlmostEqual(float(image[0, 0, 0]), 114 / 255, places=6)

    def test_padding_and_low_confidence_predictions_are_removed(self):
        geometry = (200, 100, 640, 320, 0, 160)
        predictions = {
            "labels": np.asarray([0, 1]),
            "scores": np.asarray([0.9, 0.1]),
            "boxes": np.asarray([[0, 0, 100, 100], [100, 180, 200, 280]]),
        }

        self.assertEqual(decode(predictions, geometry, 0.25), [])

    def test_protocol_detection_budget_is_capped_at_one_hundred(self):
        predictions = {
            "labels": np.zeros(MAX_DETECTIONS + 20, dtype=np.int64),
            "scores": np.full(MAX_DETECTIONS + 20, 0.9, dtype=np.float32),
            "boxes": np.tile(
                np.asarray([10, 10, 100, 100], dtype=np.float32),
                (MAX_DETECTIONS + 20, 1),
            ),
        }

        rows = decode(predictions, (640, 640, 640, 640, 0, 0), 0.25)

        self.assertEqual(len(rows), MAX_DETECTIONS)

    def test_class_specific_weapon_threshold_preserves_lower_score_proposals(self):
        predictions = {
            "labels": np.asarray([4, 1, 3]),
            "scores": np.asarray([0.18, 0.18, 0.14], dtype=np.float32),
            "boxes": np.tile(
                np.asarray([10, 10, 100, 100], dtype=np.float32),
                (3, 1),
            ),
        }

        rows = decode(
            predictions,
            (640, 640, 640, 640, 0, 0),
            0.25,
            class_confidences={"knife": 0.15, "gun": 0.15},
        )

        self.assertEqual([row["label"] for row in rows], ["knife"])
        self.assertAlmostEqual(rows[0]["confidence"], 0.18, places=6)

    def test_decode_filters_nonfinite_scores_boxes_and_nonintegral_labels(self):
        predictions = {
            "labels": np.asarray([0, 1.5, 2, 3]),
            "scores": np.asarray([0.9, 0.9, np.inf, 0.9]),
            "boxes": np.asarray(
                [
                    [10, 10, 100, 100],
                    [10, 10, 100, 100],
                    [10, 10, 100, 100],
                    [np.nan, 10, 100, 100],
                ],
                dtype=np.float32,
            ),
        }

        self.assertEqual(
            [
                row["label"]
                for row in decode(
                    predictions,
                    (640, 640, 640, 640, 0, 0),
                    0.25,
                )
            ],
            ["person"],
        )

    def test_decode_rejects_invalid_thresholds_and_geometry(self):
        predictions = {
            "labels": np.asarray([0]),
            "scores": np.asarray([0.9]),
            "boxes": np.asarray([[10, 10, 100, 100]]),
        }
        with self.assertRaises(ValueError):
            decode(predictions, (640, 640, 640, 640, 0, 0), float("nan"))
        with self.assertRaises(ValueError):
            decode(predictions, (640, 640, 640, 640, 1, 0), 0.25)
        with self.assertRaisesRegex(ValueError, "Unknown D-FINE class"):
            decode(
                predictions,
                (640, 640, 640, 640, 0, 0),
                0.25,
                class_confidences={"not-a-class": 0.1},
            )

    def test_empty_frame_does_not_load_checkpoint(self):
        detector = DFINEDetector("missing.pt", source_root="missing-source")

        self.assertEqual(detector.detect_objects(np.empty((0, 0, 3))), [])

    def test_missing_checkpoint_fails_clearly_on_first_real_frame(self):
        detector = DFINEDetector("missing.pt", source_root="missing-source")

        with self.assertRaisesRegex(RuntimeError, "D-FINE checkpoint missing"):
            detector.detect_objects(np.zeros((32, 32, 3), dtype=np.uint8))

    def test_invalid_confidence_is_rejected(self):
        with self.assertRaises(ValueError):
            DFINEDetector("missing.pt", source_root="missing-source", confidence=1.1)
        with self.assertRaises(ValueError):
            DFINEDetector("missing.pt", source_root="missing-source", weapon_confidence=float("nan"))


if __name__ == "__main__":
    unittest.main()
