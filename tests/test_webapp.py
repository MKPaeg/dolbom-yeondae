from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
from contextlib import closing
from functools import partial
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from zipfile import ZipFile

from answer_models import DEFAULT_GUIDANCE, SUPPLEMENT_PROMPT, SUPPLEMENT_VERSION, supplement_from_cloud
from rag import answer, build_index
from personal_memory import CONSENT_VERSION
from webapp import AccountStore, Application, Server


SEED = Path(__file__).resolve().parents[1] / "data" / "seed-corpus.json"
MEMBER = "member@example.test"
ADMIN = "editor@example.test"
QUESTION = {"question": "반환일시금", "as_of": "2026-12-06"}


class WebAppTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.index = root / "index.sqlite3"
        build_index(SEED, self.index)
        accounts = AccountStore(root / "accounts.sqlite3")
        accounts.create(MEMBER, "user")
        # Simulate a legacy administrator and verify that binding preserves their role.
        with closing(accounts.connect()) as db, db:
            db.execute("INSERT INTO account VALUES (?, ?, ?, ?)", ("editor", b"salt", b"hash", "admin"))
        accounts.bind_email("editor", ADMIN)
        self.mail = {}
        app = Application(accounts, self.index, "", mailer=self.mail.__setitem__)
        self.app = app
        server = Server(("127.0.0.1", 0), app)
        self.server = server
        self.addCleanup(server.server_close)
        self.port = server.server_port
        self.origin = app.origin = f"http://127.0.0.1:{self.port}"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def request(self, method, path, payload=None, **headers):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        if isinstance(payload, bytes):
            headers["Content-Type"] = "application/octet-stream"
            body = payload
        else:
            body = json.dumps(payload) if payload is not None else None
            if payload is not None:
                headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body, headers=headers)
            response = connection.getresponse()
            contents = response.read()
            if response.getheader("Content-Type", "").startswith("application/json"):
                contents = json.loads(contents)
            return response.status, contents, response.getheader("Set-Cookie")
        finally:
            connection.close()

    def login_web(self, email, *, host=None):
        headers = {"Host": host, "Origin": f"http://{host}"} if host else {"Origin": self.origin}
        code, body, challenge = self.request("POST", "/api/v1/session/request-code",
                                             {"email": email}, **headers)
        self.assertEqual(code, 202)
        self.assertNotIn(self.mail[email], json.dumps(body))
        self.assertIn("dolbom_challenge=", challenge)
        code, _, cookie = self.request("POST", "/api/v1/session",
                                       {"email": email, "code": self.mail[email]},
                                       Cookie=challenge.split(";", 1)[0], **headers)
        self.assertEqual(code, 200)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        return headers | {"Cookie": cookie.split(";", 1)[0]}

    def test_web_and_mobile_share_search_and_logout_revokes(self):
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION)[0], 401)
        web = self.login_web(MEMBER)
        code, browser, _ = self.request("POST", "/api/v1/ask", QUESTION, **web)
        self.assertEqual(code, 200)
        self.assertEqual(browser["answer"][0]["citation"]["id"], "nps-survivors-faq")
        info = browser["search_info"]
        self.assertEqual(info["index_engine"], "SQLite")
        self.assertIsNone(info["embedding_model"])
        timing = info.pop("timing_ms")
        self.assertIsNone(timing["cloud"])
        self.assertGreaterEqual(timing["local"], 0)
        self.assertGreaterEqual(timing["total"], timing["local"])
        code, challenge, _ = self.request("POST", "/api/v1/token/request-code", {"email": ADMIN})
        self.assertEqual(code, 202)
        code, token, _ = self.request("POST", "/api/v1/token",
                                      {"email": ADMIN, "code": self.mail[ADMIN],
                                       "challenge": challenge["challenge"]})
        self.assertEqual(code, 200)
        mobile = {"Authorization": "Bearer " + token["access_token"]}
        mobile_answer = self.request("POST", "/api/v1/ask", QUESTION, **mobile)[1]
        mobile_answer["search_info"].pop("timing_ms")
        mobile_answer.pop("history_snapshot")
        browser.pop("history_snapshot")
        self.assertEqual(mobile_answer, browser)
        self.assertEqual(self.request("POST", "/api/v1/logout", **mobile)[0], 200)
        self.assertEqual(self.request("GET", "/api/v1/me", **mobile)[0], 401)
        self.assertEqual(self.request("POST", "/api/v1/logout", **web)[0], 200)
        self.assertEqual(self.request("GET", "/api/v1/me", **web)[0], 401)

    def test_admin_publish_enforces_role_and_preserves_index_on_error(self):
        corpus = json.loads(SEED.read_text(encoding="utf-8"))
        user = self.login_web(MEMBER)
        self.assertEqual(self.request("POST", "/api/v1/admin/corpus", corpus, **user)[0], 403)
        admin = self.login_web(ADMIN)
        saved = self.index.read_bytes()
        self.assertEqual(self.request("POST", "/api/v1/admin/corpus", {"passages": []}, **admin)[0],
                         400)
        self.assertEqual(self.index.read_bytes(), saved)
        corpus["passages"] = corpus["passages"][:1]
        corpus["relations"] = []
        code, result, _ = self.request("POST", "/api/v1/admin/corpus", corpus, **admin)
        self.assertEqual((code, result), (200, {"indexed": 1}))
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION, **user)[1]["status"],
                         "insufficient_evidence")

    def test_web_cookie_requests_require_same_origin(self):
        self.assertEqual(self.request("POST", "/api/v1/session/request-code", {"email": MEMBER})[0], 403)
        web = self.login_web(MEMBER)
        web["Origin"] = "http://wrong.example"
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION, **web)[0], 403)

    def test_localhost_web_session(self):
        host = f"localhost:{self.port}"
        self.assertEqual(self.request("GET", "/", Host=host)[0], 200)
        web = self.login_web(MEMBER, host=host)
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION, **web)[0], 200)
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION,
                                      **(web | {"Origin": self.origin}))[0], 403)
        self.assertEqual(self.request("GET", "/health", Host=f"other.test:{self.port}")[0], 400)
        self.assertEqual(self.request("GET", "/health", Host="localhost:1")[0], 400)

    def test_wifi_listener_has_its_own_web_origin(self):
        host = f"192.168.1.10:{self.port}"
        self.assertEqual(self.request("GET", "/", Host=host)[0], 400)
        self.server.listener_origin = f"http://{host}"
        web = self.login_web(MEMBER, host=host)
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION, **web)[0], 200)
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION,
                                      **(web | {"Origin": self.origin}))[0], 403)
        self.assertEqual(self.request("GET", "/health", Host=f"localhost:{self.port}")[0], 400)

    def test_code_is_bound_to_browser_and_consumed_once(self):
        _, _, cookie = self.request("POST", "/api/v1/session/request-code",
                                    {"email": ADMIN}, Origin=self.origin)
        payload = {"email": ADMIN, "code": self.mail[ADMIN]}
        self.assertEqual(self.request("POST", "/api/v1/session", payload, Origin=self.origin)[0], 401)
        headers = {"Origin": self.origin, "Cookie": cookie.split(";", 1)[0]}
        self.assertEqual(self.request("POST", "/api/v1/session", payload, **headers)[0], 200)
        self.assertEqual(self.request("POST", "/api/v1/session", payload, **headers)[0], 401)
        self.assertEqual(self.request("POST", "/api/v1/session",
                                      {"username": "editor", "password": "legacy"},
                                      **headers)[0], 400)

    def test_resend_expiration_wrong_attempts_and_unknown_email(self):
        code, _, cookie = self.request("POST", "/api/v1/session/request-code",
                                       {"email": MEMBER}, Origin=self.origin)
        self.assertEqual(code, 202)
        self.assertEqual(self.request("POST", "/api/v1/token/request-code", {"email": MEMBER})[0], 429)
        code, _, _ = self.request("POST", "/api/v1/token/request-code", {"email": "unknown@example.test"})
        self.assertEqual(code, 202)
        self.assertNotIn("unknown@example.test", self.mail)
        actual = self.mail[MEMBER]
        wrong = f"{(int(actual) + 1) % 1000000:06d}"
        headers = {"Origin": self.origin, "Cookie": cookie.split(";", 1)[0]}
        for code in [wrong] * 5 + [actual]:
            self.assertEqual(self.request("POST", "/api/v1/session",
                                          {"email": MEMBER, "code": code}, **headers)[0], 401)
        _, challenge, _ = self.request("POST", "/api/v1/token/request-code", {"email": ADMIN})
        with self.app.accounts.connect() as db:
            db.execute("UPDATE login_code SET expires = 0")
        self.assertEqual(self.request("POST", "/api/v1/token", {
            "email": ADMIN, "code": self.mail[ADMIN], "challenge": challenge["challenge"],
        })[0], 401)

    def test_mail_failure_does_not_leave_a_valid_challenge(self):
        def fail(_email, _code):
            raise OSError("sensitive transmission detail")

        self.app.mailer = fail
        code, body, cookie = self.request("POST", "/api/v1/session/request-code",
                                          {"email": MEMBER}, Origin=self.origin)
        self.assertEqual(code, 503)
        self.assertNotIn("sensitive", str(body))
        self.assertIsNone(cookie)
        with closing(self.app.accounts.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM login_code").fetchone()[0], 0)

    def test_memory_requires_consent_and_is_isolated_from_admin_and_public_index(self):
        member = self.login_web(MEMBER)
        admin = self.login_web(ADMIN)
        self.assertEqual(self.request("POST", "/api/v1/memory", {"region": "gongju"}, **member)[0], 400)
        data = {"region": "gongju", "consent_version": CONSENT_VERSION}
        self.assertEqual(self.request("POST", "/api/v1/memory", data | {"owner": "editor"}, **member)[0], 400)
        self.assertEqual(self.request("POST", "/api/v1/memory", data, **member)[1]["region"], "gongju")
        self.assertIsNone(self.request("GET", "/api/v1/memory", **admin)[1]["region"])
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION, **member)[1]["region"], "gongju")
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION | {"region": "national"},
                                      **member)[1]["region"], "national")
        query = urlencode({"q": "반환일시금"})
        self.assertEqual(self.request("GET", f"/api/v1/admin/passages?{query}", **member)[0], 403)
        result = self.request("GET", "/api/v1/admin/passages?q=xyz-nonexistent", **admin)[1]
        self.assertEqual(result["passages"], [])
        result = self.request("GET", "/api/v1/admin/passages?region=national", **admin)[1]
        self.assertEqual(len(result["passages"]), 3)
        self.assertTrue(all(len(item["citation"]["revision"]) == 64 for item in result["passages"]))
        self.assertEqual(self.request("DELETE", "/api/v1/memory", **member)[1], {"region": None})
        self.assertEqual(self.request("GET", "/api/v1/memory", **member)[1], {"region": None})

    def test_external_test_model_requires_per_question_opt_in(self):
        web = self.login_web(MEMBER)
        calls = []

        def supplement(evidence, *, guidance):
            self.assertEqual(guidance, DEFAULT_GUIDANCE)
            calls.append([item["citation"]["id"] for item in evidence])
            return {"summary": [{"text": "시험 요약", "source_id": evidence[0]["citation"]["id"]}],
                    "highlights": [{"topic": "적용 조건", **evidence[0]}]}

        self.app.answer_profile = "test"
        self.app.supplementer = supplement
        baseline = self.request("POST", "/api/v1/ask", QUESTION, **web)[1]
        self.assertEqual(baseline["answer_profile"], "evidence")
        self.assertEqual(calls, [])
        self.assertEqual(baseline["summary"], [])
        features = self.request("GET", "/api/v1/me", **web)[1]["features"]
        self.request("POST", "/api/v1/history", {"enabled": True, "consent_version": features["history_consent_version"]}, **web)
        response = self.request("POST", "/api/v1/ask", QUESTION | {"allow_external_model": True}, **web)
        self.assertEqual(response[0], 200)
        self.assertEqual(response[1]["prompt_version"], SUPPLEMENT_VERSION)
        self.assertEqual(response[1]["answer"], baseline["answer"])
        self.assertEqual(response[1]["cloud_status"], "summarized")
        entry = self.request("GET", "/api/v1/history", **web)[1]["items"][0]
        saved = self.request("GET", f"/api/v1/history/{entry['id']}", **web)[1]["result"]
        self.assertEqual(saved["summary"], response[1]["summary"])
        self.assertEqual(response[1]["highlights"][0]["citation"], baseline["answer"][0]["citation"])

    def test_cloud_payload_excludes_question_and_private_context(self):
        web = self.login_web(MEMBER)
        _, baseline, _ = self.request("POST", "/api/v1/ask", QUESTION, **web)
        citation = baseline["answer"][0]["citation"]
        self.app.answer_profile = "test"
        self.app.supplementer = partial(supplement_from_cloud, "test-key")
        markers = ["가상사용자개인표식", "가상진단개인표식", "010-0000-0000", MEMBER]
        question = {"question": "반환일시금 " + " ".join(markers), "region": "gongju",
                    "as_of": "2026-12-07", "allow_external_model": True}
        cloud_result = {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": '{"summary":[]}'}]}
        ]}
        with patch("answer_models.APPROVED_CLOUD_REVISIONS", {citation["id"]: citation["revision"]}), \
                patch("answer_models.post_json", return_value=cloud_result) as transport:
            self.assertEqual(self.request("POST", "/api/v1/ask", question, **web)[0], 200)
        transport.assert_called_once()
        context = json.loads(transport.call_args.args[1]["input"])
        self.assertEqual(set(context), {"evidence"})
        self.assertEqual(set(context["evidence"]), {citation["id"]})
        for marker in markers + ["gongju", "2026-12-07"]:
            self.assertNotIn(marker, json.dumps(context, ensure_ascii=False))

    def test_cloud_failure_preserves_local_evidence(self):
        web = self.login_web(MEMBER)

        def fail(_evidence, *, guidance):
            raise OSError("cloud is unavailable")

        self.app.answer_profile = "test"
        self.app.supplementer = fail
        code, result, _ = self.request("POST", "/api/v1/ask", QUESTION | {"allow_external_model": True}, **web)
        self.assertEqual(code, 200)
        self.assertEqual(result["cloud_status"], "unavailable")
        self.assertGreaterEqual(result["search_info"]["timing_ms"]["cloud"], 0)
        self.assertEqual(result["answer"][0]["citation"]["id"], "nps-survivors-faq")

    def test_saved_memory_in_followups_is_optional_local_and_owner_scoped(self):
        member, other = self.login_web(MEMBER), self.login_web(ADMIN)
        index = self.index.with_name("regional.sqlite3")
        build_index(SEED.with_name("regional-care-corpus.json"), index)
        self.app.index = index
        feature = self.request("GET", "/api/v1/me", **member)[1]["features"]
        history = "/api/v1/history"
        self.request("POST", history, {"enabled": True, "consent_version": feature["history_consent_version"]}, **member)
        previous = {"question": "국민연금 유족연금은 뭐지? 비공개이력표식", "region": "national"}
        self.request("POST", "/api/v1/ask", previous, **member)
        followup = {"question": "그럼 어디서 신청해?", "region": "national"}
        with patch.object(self.app.history, "recent_topics") as read:
            self.assertIsNone(self.app.ask(followup, MEMBER)["history_topic"])
            read.assert_not_called()
        # Remove the deliberately context-free test query, keeping the pension question.
        latest = self.request("GET", history, **member)[1]["items"][0]["id"]
        self.request("DELETE", f"{history}/{latest}", **member)
        for session in (member, other):
            self.assertEqual(self.request("POST", "/api/v1/search-preferences", {"use_search_memory": True}, **session)[0], 200)
        self.app.answer_profile = "test"
        self.app.supplementer = partial(supplement_from_cloud, "stub")
        with patch("answer_models.cloud_structured_answer", return_value='{"summary":[]}') as send:
            result = self.request("POST", "/api/v1/ask", followup | {"allow_external_model": True}, **member)[1]
        self.assertIn("유족연금", result["history_topic"])
        self.assertNotIn("비공개이력표식", send.call_args.args[3])
        self.assertNotIn("그럼 어디서 신청해?", send.call_args.args[3])
        self.assertIsNone(self.request("POST", "/api/v1/ask", followup, **other)[1]["history_topic"])
        new_topic = {"question": "그럼 장애인활동지원은 어디서 신청해요?", "region": "national"}
        self.assertIsNone(self.request("POST", "/api/v1/ask", new_topic, **member)[1]["history_topic"])
        self.request("POST", history, {"enabled": False, "consent_version": feature["history_consent_version"]}, **member)
        self.assertIsNone(self.request("POST", "/api/v1/ask", followup, **member)[1]["history_topic"])

    def test_disease_followup_carries_the_registration_topic_with_consent(self):
        member = self.login_web(MEMBER)
        self.app.index = self.index.with_name("diseases.sqlite3")
        build_index(SEED.with_name("regional-care-corpus.json"), self.app.index)
        features = self.request("GET", "/api/v1/me", **member)[1]["features"]
        self.request("POST", "/api/v1/history",
                     {"enabled": True, "consent_version": features["history_consent_version"]}, **member)
        previous = {"question": "산정특례에 유전자 검사가 필수인 병명은?"}
        current = {"question": "드 랑게 증후군은 해당하지 않나?"}
        self.request("POST", "/api/v1/ask", previous, **member)
        self.request("POST", "/api/v1/search-preferences", {"use_search_memory": True}, **member)
        code, result, _ = self.request("POST", "/api/v1/ask", current, **member)
        self.assertEqual(code, 200)
        self.assertIn("유전자 검사", result["history_topic"])
        self.assertEqual(result["answer"][0]["citation"]["id"], "nhis-genetic-de-lange")
        self.request("POST", "/api/v1/search-preferences", {"use_search_memory": False}, **member)
        with patch.object(self.app.history, "recent_topics") as read:
            result = self.app.ask(current, MEMBER)
            read.assert_not_called()
        self.assertIsNone(result["history_topic"])
        self.assertEqual(result["answer"][0]["citation"]["id"], "nhis-genetic-de-lange")

    def test_admin_prompt_is_persistent_and_used_for_new_answers(self):
        member, admin = self.login_web(MEMBER), self.login_web(ADMIN)
        path = "/api/v1/admin/answer-prompt"
        self.assertEqual(self.request("GET", path)[0], 401)
        for verb in ("GET", "POST"):
            self.assertEqual(self.request(verb, path, {} if verb == "POST" else None, **member)[0], 403)
        initial = self.request("GET", path, **admin)[1]
        self.assertEqual(initial["guidance"], DEFAULT_GUIDANCE)
        for bad in ("   ", "가" * 4001, 3):
            self.assertEqual(self.request("POST", path, {"guidance": bad, "version": initial["version"]}, **admin)[0], 400)
        custom = {"guidance": "먼저 적용 조건을 설명하고 마지막에 확인 방법을 안내하세요.", "version": initial["version"]}
        code, saved, _ = self.request("POST", path, custom, **admin)
        self.assertEqual(code, 200)
        self.assertEqual(self.request("POST", path, custom, **admin)[0], 409)
        restarted = Application(self.app.accounts, self.index, "")
        self.assertEqual(restarted.prompt_settings()["guidance"], custom["guidance"])
        web = QUESTION | {"allow_external_model": True}
        self.app.answer_profile = "test"
        self.app.supplementer = partial(supplement_from_cloud, "test-key")
        citation = self.app.ask(QUESTION, MEMBER)["answer"][0]["citation"]
        with patch("answer_models.APPROVED_CLOUD_REVISIONS", {citation["id"]: citation["revision"]}), \
                patch("answer_models.cloud_structured_answer", return_value='{"summary":[]}') as cloud:
            result = self.request("POST", "/api/v1/ask", web, **member)[1]
        self.assertIn(custom["guidance"], cloud.call_args.args[2])
        self.assertIn(SUPPLEMENT_PROMPT, cloud.call_args.args[2])
        self.assertEqual(result["prompt_version"], saved["version"])

        self.app.model_settings({"profile": "local", "ollama": "test-model"})
        local_paragraph = {"id": citation["id"], "text": "시험 답변입니다.", "sentences": [0], "topic": "overview"}
        replies = [json.dumps({"ids": [citation["id"]]}), json.dumps({"summary": [local_paragraph]})]
        with patch("answer_models.post_json", side_effect=[{"message": {"content": reply}} for reply in replies]) as local:
            result = self.request("POST", "/api/v1/ask", QUESTION, **member)[1]
        self.assertEqual(result["summary"][0]["source_id"], citation["id"])
        self.assertEqual(result["prompt_version"], saved["version"])
        self.assertIn(custom["guidance"], local.call_args.args[1]["messages"][0]["content"])
        self.assertEqual(result["cloud_status"], "not_requested")
        reset = {"version": saved["version"], "guidance": saved["default_guidance"]}
        self.assertEqual(self.request("POST", path, reset, **admin)[1], initial)

    def test_optional_profile_cannot_hide_a_supported_general_answer(self):
        question = "유족연금은 24미만의 정상인 또는 24세 이상의 장애인만 받을수 있나?"
        scope = {"region": "gongju", "as_of": "2026-12-07"}
        regional_index = self.index.with_name("pension.sqlite3")
        build_index(SEED.with_name("regional-care-corpus.json"), regional_index)
        self.app.index = regional_index
        profile = {"residence": "", "diagnosis": "가상진단표식", "age": 57, "sex": ""}
        def search(index, q, **options):
            return answer(index, "xyzmissing" if "가상진단표식" in q else q, **options)

        with patch.object(self.app.user_settings, "profile", return_value=profile), \
                patch("webapp.rag.answer", side_effect=search) as lookup:
            result = self.app.ask({"question": question, **scope}, MEMBER)
        self.assertEqual(lookup.call_count, 2)
        first, retry = lookup.call_args_list
        self.assertIn("가상진단표식", first.args[1])
        self.assertEqual(retry.args[1], question)
        self.assertEqual(first.kwargs, retry.kwargs)
        self.assertTrue(result["general_criteria"])
        self.assertFalse(result["care_profile_used"])
        self.assertEqual(result["answer"][0]["citation"]["id"], "nps-survivor-child-age")

    def test_only_admin_can_override_retrieval_mode(self):
        member = self.login_web(MEMBER)
        admin = self.login_web(ADMIN)
        payload = QUESTION | {"retrieval": "keyword"}
        self.assertEqual(self.request("POST", "/api/v1/ask", payload, **member)[0], 400)
        self.assertEqual(self.request("POST", "/api/v1/ask", payload, **admin)[1]["retrieval"], "keyword")

    def test_search_preferences_survive_login_and_are_account_scoped(self):
        member = self.login_web(MEMBER)
        admin = self.login_web(ADMIN)
        self.app.models = object()
        path = "/api/v1/search-preferences"
        prefs = {"region": "gwangmyeong", "retrieval": "keyword", "allow_external_model": True}
        self.assertEqual(self.request("POST", path, prefs, **admin)[1], prefs)
        self.assertEqual(self.request("GET", path, **member)[1], {})
        self.assertEqual(self.request("POST", path, {"retrieval": "hybrid"}, **member)[0], 400)
        self.assertEqual(self.request("POST", path, {"question": "private"}, **admin)[0], 400)
        self.assertEqual(self.request("POST", "/api/v1/logout", **admin)[0], 200)
        with closing(self.app.accounts.connect()) as db, db:
            db.execute("DELETE FROM code_request_limit")
        _, challenge, _ = self.request("POST", "/api/v1/token/request-code", {"email": ADMIN})
        _, token, _ = self.request("POST", "/api/v1/token", {
            "email": ADMIN, "code": self.mail[ADMIN], "challenge": challenge["challenge"],
        })
        mobile = {"Authorization": "Bearer " + token["access_token"]}
        self.assertEqual(self.request("GET", path, **mobile)[1],
                         {"region": "gwangmyeong", "allow_external_model": True})

    def test_history_opt_in_saved_snapshots_and_admin_isolation(self):
        member = self.login_web(MEMBER)
        admin = self.login_web(ADMIN)
        base = "/api/v1/history"
        self.assertEqual(self.request("GET", "/admin", **member)[0], 403)
        self.assertEqual(self.request("GET", "/admin", **admin)[0], 200)
        self.assertFalse(self.request("POST", "/api/v1/ask", QUESTION, **member)[1]["history_saved"])
        self.assertEqual(self.request("GET", base, **member)[1]["items"], [])
        features = self.request("GET", "/api/v1/me", **member)[1]["features"]
        consent = {"enabled": True, "consent_version": features["history_consent_version"]}
        self.assertEqual(self.request("POST", base, consent, **member)[0], 200)
        _, original, _ = self.request("POST", "/api/v1/ask", QUESTION, **member)
        self.assertTrue(original.pop("history_saved"))
        self.assertTrue(original.pop("history_enabled"))
        entry_id = self.request("GET", base, **member)[1]["items"][0]["id"]
        detail = f"{base}/{entry_id}"
        self.assertEqual(self.request("GET", base, **admin)[1]["items"], [])
        self.assertEqual(self.request("GET", detail, **admin)[0], 404)
        self.assertEqual(self.request("DELETE", detail, **admin)[0], 404)
        with closing(self.app.accounts.connect()) as db, db:
            db.execute("DELETE FROM code_request_limit")
        self.assertEqual(self.request("POST", "/api/v1/logout", **member)[0], 200)
        member = self.login_web(MEMBER)
        self.assertEqual(self.request("GET", detail, **member)[1]["result"], original)
        self.assertEqual(self.request("DELETE", detail, **member)[0], 200)
        self.assertEqual(self.request("GET", detail, **member)[0], 404)
        grant = self.app.history.grant(MEMBER)
        self.assertTrue(self.request("POST", "/api/v1/ask", QUESTION, **member)[1]["history_saved"])
        self.assertEqual(self.request("POST", base, consent | {"enabled": False}, **member)[0], 200)
        self.assertEqual(self.request("GET", base, **member)[1]["items"], [])
        self.assertEqual(self.request("POST", base, consent, **member)[0], 200)
        self.assertFalse(self.app.history.record(MEMBER, grant, "old request", original))

    def test_save_current_result_without_automatic_history(self):
        member = self.login_web(MEMBER)
        admin = self.login_web(ADMIN)
        _, answer, _ = self.request("POST", "/api/v1/ask", QUESTION, **member)
        self.assertFalse(answer["history_saved"])
        consent_version = self.request("GET", "/api/v1/me", **member)[1]["features"]["history_consent_version"]
        signed = answer["history_snapshot"] | {"consent_version": consent_version}
        path = "/api/v1/history/save-result"
        self.assertEqual(self.request("POST", path, signed, **admin)[0], 400)
        self.assertEqual(self.request("POST", path, signed | {"body": signed["body"] + " "}, **member)[0], 400)
        for _ in range(2):
            self.assertEqual(self.request("POST", path, signed, **member)[0], 200)
        history = self.request("GET", "/api/v1/history", **member)[1]
        self.assertFalse(history["enabled"])
        self.assertEqual(len(history["items"]), 1)
        entry = history["items"][0]
        saved = self.request("GET", f"/api/v1/history/{entry['id']}", **member)[1]
        self.assertEqual(saved["result"]["search_info"], answer["search_info"])
        self.assertEqual(saved["question"], QUESTION["question"])

    def test_history_filters_respect_seoul_dates_owner_and_cursor(self):
        member = self.login_web(MEMBER)
        path = "/api/v1/history"
        midnight = "2026-12-06T15:00:00+00:00"
        rows = [
            (MEMBER, "서울 날짜 이전", "2026-12-06T14:59:59.999999+00:00"),
            (MEMBER, "시설 이용료 안내", midnight),
            (MEMBER, "시설 비용 FAQ", "2026-12-07T14:59:59.999999+00:00"),
            (MEMBER, "시설 다음날", "2026-12-07T15:00:00+00:00"),
            ("editor", "시설 관리자 비공개", midnight),
        ]
        rows.extend((MEMBER, f"시설 페이지 {number}", midnight) for number in range(21))
        with closing(self.app.accounts.connect()) as db, db:
            db.executemany("""
                INSERT INTO search_history (owner, question, searched_at, region, status, result)
                VALUES (?, ?, ?, 'national', 'answered', '{}')
            """, rows)
        self.assertEqual(self.request("GET", "/history")[0], 403)
        self.assertEqual(self.request("GET", "/history", **member)[0], 200)
        filters = {"q": "시설", "from": "2026-12-07", "to": "2026-12-07"}
        first = self.request("GET", f"{path}?{urlencode(filters)}", **member)[1]
        self.assertEqual(len(first["items"]), 20)
        last_query = urlencode(filters | {"before": first["next_before"]})
        last = self.request("GET", f"{path}?{last_query}", **member)[1]
        items = [row["question"] for row in first["items"] + last["items"]]
        self.assertEqual(set(items), {"시설 이용료 안내", "시설 비용 FAQ"} | {f"시설 페이지 {i}" for i in range(21)})
        self.assertIsNone(last["next_before"])
        keyword = self.request("GET", f"{path}?q=faq", **member)[1]["items"]
        self.assertEqual([row["question"] for row in keyword], ["시설 비용 FAQ"])
        self.assertEqual(self.request("GET", f"{path}?from=2026-12-08&to=2026-12-07", **member)[0], 400)

    def test_upload_review_and_incremental_publish(self):
        admin = self.login_web(ADMIN)
        member = self.login_web(MEMBER)
        raw = BytesIO()
        with ZipFile(raw, "w") as archive:
            archive.writestr("Contents/section0.xml",
                             '<sec xmlns:p="urn:test"><p:p><p:t>증분색인검증</p:t></p:p></sec>')
            archive.writestr("Contents/section1.xml", "<sec><p><t>미승인본문검증</t></p></sec>")
        file = raw.getvalue()
        path = "/api/v1/admin/source-drafts?filename=review.hwpx"
        self.assertEqual(self.request("POST", path, file, **member)[0], 403)
        code, draft, _ = self.request("POST", path, file, **admin)
        self.assertEqual(code, 200)
        review = "/api/v1/admin/source-drafts/" + draft["id"]
        self.assertEqual(draft["chunks"][0]["body"], "증분색인검증")
        self.assertEqual(self.request("GET", review + "/original", **admin)[1], file)
        self.assertEqual(self.request("GET", "/api/v1/admin/passages", **admin)[1]["passages"].__len__(), 3)
        approved = {"metadata": {"title": "공식 시험 자료", "agency": "기관", "url": "https://example.test/doc",
                                 "region": "national", "kind": "policy", "checked_on": "2026-12-06"},
                    "chunks": [draft["chunks"][0] | {"body": "수정한 증분색인검증"}]}
        self.assertEqual(self.request("POST", review, approved, **admin)[1]["indexed"], 1)
        self.assertEqual(self.request("POST", review, approved, **admin)[1]["indexed"], 0)
        chunks = self.request("GET", review, **admin)[1]["chunks"]
        self.assertTrue(chunks[0]["indexed"])
        self.assertFalse(chunks[1]["indexed"])
        self.assertEqual(chunks[0]["body"], "수정한 증분색인검증")
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION, **member)[1]["status"], "answered")
        self.assertEqual(len(self.request("GET", "/api/v1/admin/passages", **admin)[1]["passages"]), 4)

    def test_private_settings_are_owner_scoped_and_model_settings_are_admin_only(self):
        member = self.login_web(MEMBER)
        admin = self.login_web(ADMIN)
        self.assertEqual(self.request("GET", "/settings", **member)[0], 200)
        self.assertEqual(self.request("GET", "/admin", **member)[0], 403)
        path = "/api/v1/admin/model-settings"
        self.assertEqual(self.request("POST", path, {"profile": "evidence"}, **member)[0], 403)
        self.assertEqual(self.request("POST", path, {"profile": "evidence"}, **admin)[1]["profile"], "evidence")
        contact = {"residence": "경기도 광명시", "emails": ["notify@example.test"], "telegram": ["-100123"]}
        self.assertEqual(self.request("POST", "/api/v1/user-settings", contact, **member)[1], contact)
        self.assertEqual(self.request("GET", "/api/v1/user-settings", **admin)[1]["emails"], [])
        consent = self.request("GET", "/api/v1/me", **member)[1]["features"]["care_consent_version"]
        data = {"name": "검증대상", "diagnosis": "가상병명표식", "age": 25, "sex": "female", "residence": "광명시"}
        self.assertEqual(self.request("POST", "/api/v1/care-profiles", data, **member)[0], 400)
        _, profile, _ = self.request("POST", "/api/v1/care-profiles", data | {"consent_version": consent}, **member)
        key = profile["id"]
        self.assertEqual(self.request("GET", "/api/v1/care-profiles", **admin)[1]["profiles"], [])
        self.assertEqual(self.request("DELETE", f"/api/v1/care-profiles/{key}", **admin)[0], 404)
        self.assertEqual(self.request("GET", "/api/v1/care-profiles?brief=1", **member)[1]["profiles"],
                         [{"id": key, "name": "검증대상"}])
        with closing(self.app.accounts.connect()) as db:
            ciphertext, = db.execute("SELECT data FROM care_profile").fetchone()
        self.assertNotIn(data["diagnosis"].encode(), ciphertext)
        result = self.request("POST", "/api/v1/ask", QUESTION, **member)[1]
        self.assertEqual(result["region"], "gwangmyeong")
        self.assertTrue(result["care_profile_used"])
        self.request("POST", "/api/v1/search-preferences", {"use_care_profile": False}, **member)
        without_profile = self.request("POST", "/api/v1/ask", QUESTION, **member)[1]
        self.assertFalse(without_profile["care_profile_used"])
        self.assertEqual(without_profile["region"], "national")
        self.request("POST", "/api/v1/search-preferences", {"use_care_profile": True}, **member)
        self.assertNotIn(data["diagnosis"], json.dumps(result, ensure_ascii=False))
        other = self.request("POST", "/api/v1/care-profiles",
                             data | {"name": "두 번째 대상", "residence": "공주시", "consent_version": consent},
                             **member)[1]["id"]
        path = "/api/v1/care-profiles/default"
        self.assertEqual(self.request("POST", path, {"id": other}, **admin)[0], 404)
        self.assertEqual(self.request("POST", path, {"id": other}, **member)[1]["default_id"], other)
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION, **member)[1]["region"], "gongju")
        specified = self.request("POST", "/api/v1/ask", QUESTION | {"region": "gwangmyeong"}, **member)[1]
        self.assertEqual(specified["region"], "gwangmyeong")
        self.assertEqual(self.request("DELETE", f"/api/v1/care-profiles/{other}", **member)[0], 200)
        self.assertEqual(self.request("POST", "/api/v1/ask", QUESTION, **member)[1]["region"], "gwangmyeong")


if __name__ == "__main__":
    unittest.main()
