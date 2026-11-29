import unittest

from backend.ai.object_tracker import OBJECT_TRACK_ID_START, MultiObjectTracker


def _detection(label="backpack", x1=10, y1=10, x2=30, y2=30, confidence=0.9):
    return {
        "label": label,
        "confidence": confidence,
        "x1": x1,
        "y1": y1,
        "x2": x2,
        "y2": y2,
    }


class MultiObjectTrackerTests(unittest.TestCase):
    def test_keeps_track_id_across_motion_and_short_occlusion(self):
        tracker = MultiObjectTracker()

        first = tracker.update([_detection()], timestamp_seconds=0.0)[0]
        second = tracker.update(
            [_detection(x1=12, x2=32)],
            timestamp_seconds=0.1,
        )[0]
        missing = tracker.update([], timestamp_seconds=0.2)
        third = tracker.update(
            [_detection(x1=16, x2=36)],
            timestamp_seconds=0.3,
        )[0]

        self.assertEqual(first["track_id"], OBJECT_TRACK_ID_START + 1)
        self.assertEqual(second["track_id"], first["track_id"])
        self.assertEqual(missing, [])
        self.assertEqual(third["track_id"], first["track_id"])
        self.assertEqual(third["track_hits"], 3)
        self.assertTrue(third["track_confirmed"])

    def test_assigns_different_ids_to_different_instances_of_same_class(self):
        tracker = MultiObjectTracker()
        first = tracker.update(
            [
                _detection(x1=10, x2=30),
                _detection(x1=80, x2=100),
            ],
            timestamp_seconds=0.0,
        )
        second = tracker.update(
            [
                _detection(x1=82, x2=102),
                _detection(x1=12, x2=32),
            ],
            timestamp_seconds=0.1,
        )

        first_left_id = first[0]["track_id"]
        first_right_id = first[1]["track_id"]
        self.assertNotEqual(first_left_id, first_right_id)
        self.assertEqual(second[0]["track_id"], first_right_id)
        self.assertEqual(second[1]["track_id"], first_left_id)

    def test_class_change_does_not_reuse_an_existing_track(self):
        tracker = MultiObjectTracker()
        backpack = tracker.update(
            [_detection("backpack")],
            timestamp_seconds=0.0,
        )[0]
        handbag = tracker.update(
            [_detection("handbag")],
            timestamp_seconds=0.1,
        )[0]

        self.assertNotEqual(backpack["track_id"], handbag["track_id"])

    def test_person_is_left_to_the_existing_person_tracker(self):
        tracker = MultiObjectTracker()
        detections = tracker.update(
            [_detection("person"), _detection("knife")],
            timestamp_seconds=0.0,
        )

        self.assertNotIn("track_id", detections[0])
        self.assertGreater(detections[1]["track_id"], OBJECT_TRACK_ID_START)

    def test_track_expires_after_configured_missed_frames(self):
        tracker = MultiObjectTracker(max_age_frames=1, max_age_seconds=10.0)
        first = tracker.update([_detection()], timestamp_seconds=0.0)[0]
        tracker.update([], timestamp_seconds=0.1)
        tracker.update([], timestamp_seconds=0.2)
        replacement = tracker.update(
            [_detection()],
            timestamp_seconds=0.3,
        )[0]

        self.assertNotEqual(first["track_id"], replacement["track_id"])

    def test_track_expires_after_configured_time_gap(self):
        tracker = MultiObjectTracker(max_age_frames=100, max_age_seconds=0.5)
        first = tracker.update([_detection()], timestamp_seconds=0.0)[0]
        replacement = tracker.update(
            [_detection()],
            timestamp_seconds=0.6,
        )[0]

        self.assertNotEqual(first["track_id"], replacement["track_id"])

    def test_invalid_boxes_are_not_assigned_track_ids(self):
        tracker = MultiObjectTracker()
        invalid = _detection(x1=30, x2=10)
        result = tracker.update([invalid], timestamp_seconds=0.0)[0]

        self.assertNotIn("track_id", result)

    def test_reset_clears_tracks_and_restarts_the_source_namespace(self):
        tracker = MultiObjectTracker()
        first = tracker.update([_detection()], timestamp_seconds=0.0)[0]
        tracker.reset()
        after_reset = tracker.update([_detection()], timestamp_seconds=0.0)[0]

        self.assertEqual(first["track_id"], after_reset["track_id"])


if __name__ == "__main__":
    unittest.main()
