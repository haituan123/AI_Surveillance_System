"""Regression coverage for unrelated questions receiving the first danger alert."""
import copy
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from backend.services.qa_service import QAService


class QAFallbackRoutingTests(unittest.TestCase):
    def setUp(self):
        self.service = QAService.__new__(QAService)
        self.service.api_key = ""
        self.context = {
            "security_events": [{"event_type": "fighting", "start_timestamp": 2.13,
                "end_timestamp": 4.0, "confidence": 0.92, "primary_frame_id": 1}],
            "entities": [self.person(1, 1), self.person(2, 1),
                         self.person(1, 2), self.person(2, 2)],
        }

    @staticmethod
    def person(track_id, frame_id):
        return {"entity_type": "person", "label": "person", "track_id": track_id,
            "frame_id": frame_id, "timestamp_seconds": float(frame_id),
            "session_or_video_id": "video-1", "clothing_top_color": "blue",
            "clothing_bottom_color": "black", "confidence": 0.85, "person_count": 2}

    def ask(self, question, context=None):
        return self.service._reason_with_gemini(question,
            self.context if context is None else context, response_language="en")

    def test_clothing_questions_do_not_return_unrelated_fighting(self):
        for question, expected_color in (("What color clothes are people wearing?", "blue"),
                                         ("người đang mặc đồ màu gì?", "xanh dương")):
            with self.subTest(question=question):
                result = self.ask(question)
                self.assertEqual(result["question_type"], "attribute")
                self.assertIn(expected_color, result["response_vi"])
                self.assertNotIn("fighting", result["response_vi"])
                self.assertTrue(result["evidences"])
                self.assertTrue(all(e["event_type"] == "clothing_attribute"
                                    for e in result["evidences"]))

    def test_vehicle_subject_is_not_guessed(self):
        for question, expected in (("What is the person in the car wearing?", "cannot determine"),
                                   ("người trong xe đang mặc đồ màu gì?", "mốc thời gian")):
            result = self.ask(question)
            self.assertEqual(result["question_type"], "attribute")
            self.assertIn(expected, result["response_vi"])
            self.assertEqual(result["evidences"], [])

    def test_top_and_bottom_queries_are_distinct(self):
        self.assertNotIn("black", self.ask("What color shirt is visible?")["response_vi"])
        self.assertNotIn("blue", self.ask("What color pants are visible?")["response_vi"])

    def test_unknown_clothing_is_not_invented(self):
        context = copy.deepcopy(self.context)
        for person in context["entities"]:
            person["clothing_top_color"] = "unknown"
            person["clothing_bottom_color"] = None
        result = self.ask("What clothes are people wearing?", context)
        self.assertIn("cannot determine", result["response_vi"])
        self.assertEqual(result["evidences"], [])

    def test_counting_does_not_count_repeated_frame_rows(self):
        for question, count, caveat in (
            ("How many people are there in the video?", "was 2", "not a verified count"),
            ("có bao nhiêu người?", "2 người cùng lúc", "chưa xác định"),
        ):
            result = self.ask(question)
            self.assertEqual(result["question_type"], "count")
            self.assertIn(count, result["response_vi"])
            self.assertIn(caveat, result["response_vi"])
            self.assertNotIn("fighting", result["response_vi"])

    def test_white_shirt_count_uses_only_matching_tracks_in_the_same_frame(self):
        self.context["entities"][0]["clothing_top_color"] = "white"
        self.context["entities"][3]["clothing_top_color"] = "white"
        result = self.ask("how many folks wearing white shirt in the video?")
        self.assertEqual(result["question_type"], "count")
        self.assertIn("wearing white tops was 1", result["response_vi"])
        self.assertEqual(result["evidences"], [])

    def test_activity_follow_up_reports_indexed_movement(self):
        self.context["entities"][0]["action_label"] = "walking"
        for question in ("what do they doing?", "what is happening in the videos?"):
            with self.subTest(question=question):
                result = self.ask(question)
                self.assertEqual(result["question_type"], "temporal")
                self.assertIn("walking near 1.0s", result["response_vi"])
                self.assertNotIn("fighting", result["response_vi"])

    def test_activity_without_labels_explains_the_gap(self):
        result = self.ask("What are they doing?")
        self.assertIn("no movement labels", result["response_vi"])

    def test_vietnamese_summary_does_not_clear_unreviewed_footage(self):
        self.context["entities"][0]["action_label"] = "walking"
        result = self.ask("phân tích toàn bộ video")
        self.assertIn("đi bộ", result["response_vi"])
        self.assertIn("lấy mẫu", result["response_vi"])
        self.assertNotIn("không ghi nhận hành vi nguy hiểm", result["response_vi"])

    def test_counting_deduplicates_track_ids_per_frame_without_person_count(self):
        context = copy.deepcopy(self.context)
        for row in context["entities"]:
            row.pop("person_count")
        context["entities"].extend(copy.deepcopy(context["entities"]))
        self.assertIn("was 2", self.ask("How many people?", context)["response_vi"])

    def test_tracks_are_not_asserted_to_be_distinct_people(self):
        context = {"video_people_summary": {"total_tracked_people": 5,
                    "max_concurrent_people": 2}}
        result = self.ask("How many people?", context)
        self.assertIn("5 person tracks", result["response_vi"])
        self.assertIn("was 2", result["response_vi"])

    def test_missing_count_evidence_is_not_zero_people(self):
        result = self.ask("How many people?", {"security_events": self.context["security_events"]})
        self.assertEqual(result["question_type"], "count")
        self.assertIn("cannot determine", result["response_vi"])

    def test_specific_threat_matches_question_not_first_event(self):
        context = copy.deepcopy(self.context)
        context["security_events"].append({"event_type": "knife_threat", "start_timestamp": 8})
        result = self.ask("Was there a knife?", context)
        self.assertEqual(result["evidences"][0]["event_type"], "knife_threat")
        self.assertIn("8.00s", result["response_vi"])
        self.assertIn("not independently verified", result["response_vi"])

    def test_absent_matching_threat_does_not_return_different_event(self):
        result = self.ask("Was there fire?")
        self.assertEqual(result["question_type"], "threat")
        self.assertEqual(result["evidences"], [])
        self.assertNotIn("fighting", result["response_vi"])

    def test_general_danger_question_can_return_indexed_event(self):
        result = self.ask("Any danger in the footage?")
        self.assertIn("possible fighting", result["response_vi"])
        self.assertEqual(result["evidences"][0]["event_type"], "fighting")

    def test_unrecognized_question_abstains(self):
        result = self.ask("What is the car registration number?")
        self.assertEqual(result["question_type"], "general")
        self.assertIn("cannot answer", result["response_vi"])
        self.assertEqual(result["evidences"], [])

    def test_identity_answer_does_not_deny_existing_threats(self):
        result = self.ask("Who appears in the video?")
        self.assertEqual(result["question_type"], "identity")
        self.assertNotIn("No matching danger", result["response_vi"])

    def test_gemini_503_uses_question_aware_fallback(self):
        self.service.api_key = "test-key"
        self.service.model_name = "primary"
        self.service.fallback_model_name = "backup"
        self.service.request_timeout_seconds = 1
        with patch("backend.services.qa_service.urllib.request.urlopen",
                   side_effect=HTTPError("test", 503, "Unavailable", {}, None)) as request:
            result = self.ask("How many people are there in the video?")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(result["question_type"], "count")
        self.assertNotIn("fighting", result["response_vi"])


if __name__ == "__main__":
    unittest.main()
