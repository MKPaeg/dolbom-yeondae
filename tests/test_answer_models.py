import json
import unittest
from unittest.mock import patch

from answer_models import supplement_from_cloud
from rag import public_evidence, validate_passage


class CloudSupplementTests(unittest.TestCase):
    def setUp(self):
        source = validate_passage({
            "id": "facility", "title": "시설 안내", "agency": "공개 시험기관", "kind": "facility",
            "url": "https://example.org/facility", "region": "national", "checked_on": "2026-12-07",
            "locator": "시설 이용", "body": "실제 이용료는 확인되지 않습니다. 센터에 문의하세요.",
        })
        self.evidence = [public_evidence(source)]
        approved = patch("answer_models.APPROVED_CLOUD_REVISIONS", {"facility": self.evidence[0]["citation"]["revision"]})
        approved.start()
        self.addCleanup(approved.stop)
        self.paragraph = {"text": "이용료는 센터에 문의해 확인할 수 있습니다.", "id": "facility",
                          "sentences": [0, 1], "topic": "contact"}

    def test_summary_is_cited_and_excerpts_are_read_locally(self):
        response = {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps({"summary": [self.paragraph]})}]}
        ]}
        with patch("answer_models.post_json", return_value=response) as send:
            result = supplement_from_cloud("stub-key", self.evidence)
        self.assertEqual(result["summary"], [{"text": self.paragraph["text"], "source_id": "facility"}])
        self.assertEqual(result["highlights"], [{"topic": "문의", **self.evidence[0]}])
        request = send.call_args.args[1]
        self.assertIn("실제 이용료는 확인되지 않습니다.", request["input"])
        self.assertEqual(request["temperature"], 0)
        self.assertFalse(request["store"])
        self.assertEqual(set(json.loads(request["input"])), {"evidence"})

    def test_invalid_summary_rejected(self):
        cases = [{"id": "unindexed"}, {"sentences": []}, {"sentences": [-1]}, {"sentences": [2]},
                 {"sentences": [True]}, {"text": ""}, {"text": "한 달에 50000원입니다."}]
        for change in cases:
            with self.subTest(change=change):
                payload = {"summary": [self.paragraph | change]}
                with patch("answer_models.cloud_structured_answer", return_value=json.dumps(payload)):
                    with self.assertRaises(OSError):
                        supplement_from_cloud("stub-key", self.evidence)

    def test_changed_text_stale_revision_or_related_only_stays_local(self):
        original = self.evidence[0]
        cases = [original | {"citation": original["citation"] | {"revision": "changed"}},
                 original | {"text": "비공개 시험정보"}, original | {"relation": {}}]
        with patch("answer_models.post_json") as send:
            for evidence in cases:
                with self.subTest(evidence=evidence):
                    self.assertIsNone(supplement_from_cloud("stub-key", [evidence]))
        send.assert_not_called()
