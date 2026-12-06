import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from rag import answer, build_index


SEED = Path(__file__).resolve().parents[1] / "data" / "seed-corpus.json"
REGIONAL = SEED.with_name("regional-care-corpus.json")
CHECKED_ON = "2026-12-06"


class FixtureModels:
    name = "test-model"

    def embed(self, texts):
        return [(1.0, 0.0) if "통합돌봄" in text or "돌봄이 필요해요" in text
                 else (0.0, 1.0) for text in texts]

    def rerank(self, question, texts):
        return [0.94 if "통합돌봄" in text else 0.2 for text in texts]


class RagTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.database = self.root / "test.sqlite3"

    def test_cited_answer_and_graph_neighbor(self):
        build_index(SEED, self.database)
        result = answer(self.database, "반환일시금", as_of=CHECKED_ON)
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["answer"][0]["citation"]["id"], "nps-survivors-faq")
        related = result["related_evidence"][0]
        self.assertEqual(related["citation"]["id"], "nps-survivors-claim")
        self.assertEqual(related["relation"]["kind"], "application")
        self.assertTrue(related["citation"]["url"].startswith("https://"))

    def test_unknown_question_abstains(self):
        build_index(SEED, self.database)
        result = answer(self.database, "공주 시설 빈자리가 있나요?",
                        region="gongju", as_of=CHECKED_ON)
        self.assertEqual(result["status"], "insufficient_evidence")
        self.assertEqual(result["answer"], [])

    def test_regional_facility_overview_matches_official_categories(self):
        build_index(REGIONAL, self.database)
        question = "우리 지역에 있는 중증장애인 보호시설에 대해서 조사해줘."
        result = answer(self.database, question, region="gwangmyeong", as_of=CHECKED_ON)
        sources = [item["citation"] for item in result["answer"]]
        self.assertTrue({"gm-daycare-directory", "gm-sarang-residential"} <= {c["id"] for c in sources})
        self.assertTrue(all(c["region"] == "gwangmyeong" and c["kind"] == "facility" for c in sources))
        both = answer(self.database, question, as_of=CHECKED_ON)
        self.assertEqual(both["searched_regions"], ["gwangmyeong", "gongju"])
        self.assertEqual({item["citation"]["region"] for item in both["answer"]}, {"gwangmyeong", "gongju"})
        named = answer(self.database, "공주시 장애인 보호시설 목록을 알려주세요.", as_of=CHECKED_ON)
        self.assertEqual(named["searched_regions"], ["gongju"])
        self.assertTrue(all(item["citation"]["region"] == "gongju" for item in named["answer"]))
        specific = answer(self.database, "우리 지역 장애인 보호시설 비용은 얼마인가요?", as_of=CHECKED_ON)
        self.assertEqual(specific["searched_regions"], ["national"])

    def test_answer_selector_can_abstain_and_cannot_invent_citations(self):
        build_index(SEED, self.database)
        result = answer(self.database, "반환일시금", as_of=CHECKED_ON,
                        selector=lambda _question, _passages: [])
        self.assertEqual(result["status"], "insufficient_evidence")
        self.assertEqual(result["related_evidence"], [])
        with self.assertRaises(ValueError):
            answer(self.database, "반환일시금", as_of=CHECKED_ON,
                   selector=lambda _question, _passages: ["invented-source"])

    def test_semantic_candidates_and_reranking(self):
        models = FixtureModels()
        build_index(SEED, self.database, models)
        # The query adds a lexical pension candidate as well. The reranker
        # suppresses it while retaining the care passage.
        result = answer(self.database, "돌봄이 필요해요 유족연금", as_of=CHECKED_ON,
                        models=models)
        self.assertEqual([x["citation"]["id"] for x in result["answer"]],
                         ["mohw-integrated-care-apply"])
        baseline = answer(self.database, "통합돌봄", as_of=CHECKED_ON)
        self.assertEqual(baseline["mode"], "keyword")
        self.assertEqual(baseline["answer"][0]["citation"]["id"], "mohw-integrated-care-apply")

    def test_region_and_expiry_filter_lexical_and_graph_evidence(self):
        corpus = json.loads(SEED.read_text(encoding="utf-8"))
        local = corpus["passages"][1]
        local["region"] = "gongju"
        local["valid_to"] = CHECKED_ON
        unreviewed = local | {"id": "draft", "body": "미검토전용",
                              "reviewed": False, "region": "national"}
        corpus["passages"].append(unreviewed)
        source = self.root / "test.json"
        source.write_text(json.dumps(corpus), encoding="utf-8")
        build_index(source, self.database)
        for region, as_of, expected_count in [
            ("gwangmyeong", CHECKED_ON, 0),
            ("gongju", CHECKED_ON, 1),
            ("gongju", "2026-12-07", 0),
        ]:
            with self.subTest(region=region, as_of=as_of):
                result = answer(self.database, "반환일시금", region=region, as_of=as_of)
                self.assertEqual(len(result["related_evidence"]), expected_count)
        self.assertEqual(answer(self.database, "미검토전용", as_of=CHECKED_ON)["status"],
                         "insufficient_evidence")


if __name__ == "__main__":
    unittest.main()
