import unittest

from backend.services.gemini_video_incidents import parse_incidents


class GeminiVideoIncidentsTests(unittest.TestCase):
    def test_incident_requires_valid_clip_bounds(self):
        def candidate(kind, start, end, observation="Visible evidence"):
            return {
                "event_type": kind, "start_seconds": start, "end_seconds": end,
                "observation": observation,
            }

        incidents = parse_incidents({"incidents": [
            candidate("shooting", -1, 2),
            candidate("fighting", 5, 3),
            candidate("theft", 6, 7),
            candidate("fighting", 1, 2, ""),
            candidate("theft", 2, 3),
        ]}, 6)
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["timestamp_seconds"], 2)
        self.assertEqual(incidents[0]["verification_status"], "needs_review")
