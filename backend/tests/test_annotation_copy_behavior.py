import unittest

import numpy as np

from backend.ai.dfine_detector import annotate_detections
from backend.ai.threat_detector import annotate_threat_events


class AnnotationCopyBehaviorTests(unittest.TestCase):
    def test_detection_annotation_can_mutate_the_existing_live_frame(self):
        frame = np.zeros((8, 8, 3), dtype=np.uint8)

        result = annotate_detections(frame, [], copy_frame=False)

        self.assertIs(result, frame)

    def test_threat_annotation_can_mutate_the_existing_live_frame(self):
        frame = np.zeros((8, 8, 3), dtype=np.uint8)

        result = annotate_threat_events(frame, [], copy_frame=False)

        self.assertIs(result, frame)

    def test_annotation_helpers_keep_copying_by_default(self):
        frame = np.zeros((8, 8, 3), dtype=np.uint8)

        detections_result = annotate_detections(frame, [])
        threats_result = annotate_threat_events(frame, [])

        self.assertIsNot(detections_result, frame)
        self.assertIsNot(threats_result, frame)


if __name__ == "__main__":
    unittest.main()
