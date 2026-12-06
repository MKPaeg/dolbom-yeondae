from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from rag import REGIONS, answer, build_index


class RegionalCorpusTests(unittest.TestCase):
    def test_de_lange_names_lead_to_registration_criteria(self):
        source = Path(__file__).resolve().parents[1] / "data" / "regional-care-corpus.json"
        with TemporaryDirectory() as tmp:
            index = Path(tmp) / "criteria.sqlite3"
            build_index(source, index)
            for q in ("드 랑게 증후군은 해당하지 않나?", "코넬리아드랑에증후군도 대상인가요?",
                      "Cornelia de Lange syndrome 산정특례 유전자검사", "CdLS도 해당되나요?",
                      "Brachmann-de Lange syndrome은 해당되나요?", "BDLS 재등록은 어떻게 되나요?"):
                with self.subTest(question=q):
                    result = answer(index, q, region="gongju", as_of="2026-12-07")
                    item, = result["answer"]
                    self.assertEqual(item["citation"]["id"], "nhis-genetic-de-lange")
                    self.assertIn("875행", item["citation"]["locator"])
                    self.assertEqual(result["related_evidence"][0]["citation"]["id"], "snuh-de-lange-names")
                    for fact in ("유전학검사가 필수", "만 3세 미만", "장애정도", "정상일 수", "재등록"):
                        self.assertIn(fact, item["text"])
            for q in ("랑거 기드온 증후군도 해당되나요?", "랑거 기드온 증후군 산정특례 유전자검사"):
                self.assertEqual(answer(index, q)["status"], "insufficient_evidence")
            typo = answer(index, "코넬리야 드랑게 증후군은 해당하지 않나?")
            self.assertEqual(typo["answer"], [])
            self.assertIn("‘드 랑즈 증후군’을 찾으셨나요?", typo["message"])

    def test_rare_disease_genetic_registration_criteria(self):
        source = Path(__file__).resolve().parents[1] / "data" / "regional-care-corpus.json"
        cases = [
            ("산정특례에 유전자 검사가 필수인 병명은?", "overview",
             ("대표", "헌팅톤병", "취약X증후군", "파브리병", "마르팡증후군", "연골무형성증")),
            ("희귀질환 산정특례 신규 등록 시 유전자검사가 꼭 필요한 질환을 알려주세요.", "overview",
             ("신규 등록", "필수검사조합")),
            ("윌슨병은 산정특례 등록에 유전자 검사가 필수인가요?", "wilson",
             ("반드시 필요한 병은 아닙니다", "특수생화학검사와 임상진단")),
            ("폐증상을 동반한 낭성 섬유증은 유전자 검사 대신 발한검사로 등록되나요?", "cystic-fibrosis",
             ("발한검사와 임상진단", "필수는 아닙니다")),
            ("산정특례 재등록 때도 유전자 검사를 다시 받아야 하나요?", "reregistration",
             ("5년", "임상소견만으로", "질환마다")),
        ]
        with TemporaryDirectory() as tmp:
            index = Path(tmp) / "criteria.sqlite3"
            build_index(source, index)
            for question, name, facts in cases:
                for region in REGIONS:
                    with self.subTest(question=question, region=region):
                        item, = answer(index, question, region=region, as_of="2026-12-07")["answer"]
                        citation = item["citation"]
                        self.assertEqual(citation["id"], f"nhis-genetic-{name}")
                        self.assertEqual(citation["region"], "national")
                        self.assertEqual(citation["agency"], "국민건강보험공단")
                        self.assertIn("희귀질환 시트", citation["locator"])
                        for fact in facts:
                            self.assertIn(fact, item["text"])

    def test_health_insurance_special_copayment_start_dates(self):
        source = Path(__file__).resolve().parents[1] / "data" / "regional-care-corpus.json"
        cases = [
            ("의료비 관련 산정특례제도에서 확진받고 얼마나  소급해서 적용받을 수 있나?", "retroactive",
             ("30일 이내", "확진일부터", "신청일부터")),
            ("산정특례 신청 마감 30일째가 공휴일이면 어떻게 계산하나요?", "calendar", ("다음 날", "토요일")),
            ("확진 전에 외래에서 진단을 위해 받은 검사비에도 산정특례가 적용되나요?", "tests", ("적용되지 않습니다",)),
            ("치료를 위해 입원 중 검사하고 퇴원 후 검사 결과가 나와 확진되면 입원비도 산정특례 되나요?",
             "after-discharge", ("30일 이내", "해당 요양기관")),
        ]
        with TemporaryDirectory() as tmp:
            index = Path(tmp) / "health.sqlite3"
            build_index(source, index)
            for question, suffix, facts in cases:
                for region in REGIONS:
                    with self.subTest(question=question, region=region):
                        result = answer(index, question, region=region, as_of="2026-12-07")
                        item, = result["answer"]
                        self.assertEqual(item["citation"]["id"], f"nhis-special-{suffix}")
                        self.assertEqual(item["citation"]["region"], "national")
                        for fact in facts:
                            self.assertIn(fact, item["text"])

    def test_survivor_pension_is_national_in_each_search_region(self):
        source = Path(__file__).resolve().parents[1] / "data" / "regional-care-corpus.json"
        with TemporaryDirectory() as tmp:
            index = Path(tmp) / "pension.sqlite3"
            build_index(source, index)
            for region in REGIONS:
                with self.subTest(region=region):
                    result = answer(index, "국민연금 유족연금은 뭐지?", region=region, as_of="2026-12-07")
                    citation = result["answer"][0]["citation"]
                    self.assertEqual(citation["id"], "nps-survivor-overview")
                    self.assertEqual(citation["region"], "national")
                    self.assertEqual(citation["agency"], "국민연금공단")
                    self.assertTrue(citation["url"].startswith("https://www.nps.or.kr/"))

    def test_survivor_child_age_boundary_with_omitted_unit(self):
        source = Path(__file__).resolve().parents[1] / "data" / "regional-care-corpus.json"
        questions = (
            "유족연금은 24미만의 정상인 또는 24세 이상의 장애인만 받을수 있나?",
            "국민연금 유족연금은 장애가 없는 만 24세 자녀도 받을 수 있나요?",
            "유족연금은 25세 이상이면 장애인 등록만 하면 받을 수 있나요?",
        )
        with TemporaryDirectory() as tmp:
            index = Path(tmp) / "pension.sqlite3"
            build_index(source, index)
            for q in questions:
                for region in REGIONS:
                    with self.subTest(q=q, region=region):
                        item, = answer(index, q, region=region, as_of="2026-12-07")["answer"]
                        self.assertEqual(item["citation"]["id"], "nps-survivor-child-age")
                        self.assertEqual(item["citation"]["region"], "national")
                        for fact in ("만 25세 미만", "만 24세", "장애 유무와 관계없이", "2급 이상",
                                     "장애의 정도가 심한", "2023년 9월 14일", "배우자", "최우선 순위"):
                            self.assertIn(fact, item["text"])
            self.assertEqual(answer(index, "공무원 유족연금 자녀의 나이 기준은?")["status"],
                             "insufficient_evidence")

    def test_official_regional_sources_are_ranked_and_scoped(self):
        source = Path(__file__).resolve().parents[1] / "data" / "regional-care-corpus.json"
        cases = [
            ("gwangmyeong", "광명시 지역사회 통합돌봄은 어디서 신청하나요?", "gm-integrated-apply"),
            ("gwangmyeong", "광명시 장애인활동지원 일반수급자 추가지원은 월 몇 시간인가요?", "gm-activity-extra"),
            ("gongju", "공주시 발달장애인 긴급돌봄센터 야간 전화번호가 뭔가요?", "gj-emergency-contact"),
            ("gongju", "공주시 발달장애인 주말 프로그램은 무엇을 하나요?", "gj-developmental-weekend-2026"),
            ("gwangmyeong", "장애아가족 양육지원 돌봄서비스는 어디서 신청하나요?", "koddi-childcare-faq-apply"),
            ("gongju", "장애아가족 양육지원 돌봄서비스는 어디서 신청하나요?", "koddi-childcare-faq-apply"),
        ]
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "regional.sqlite3"
            build_index(source, path)
            for region, question, expected in cases:
                with self.subTest(region=region, question=question):
                    result = answer(path, question, region=region, as_of="2026-12-06")
                    self.assertEqual([x["citation"]["id"] for x in result["answer"]], [expected])
                    regions = {x["citation"]["region"] for x in result["related_evidence"]}
                    self.assertLessEqual(regions, {region, "national"})
