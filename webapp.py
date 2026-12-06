"""Local web application and versioned API for the welfare RAG service."""

import argparse
from contextlib import ExitStack, closing
from datetime import date
from functools import partial
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import smtplib
import sqlite3
from tempfile import TemporaryDirectory
from threading import Lock, RLock, Thread
from time import perf_counter
from urllib.parse import parse_qs, quote, urlsplit

from answer_models import (
    DEFAULT_GUIDANCE, PROMPT_VERSION, SUPPLEMENT_PROMPT, TEST_MODEL, grounded_summary,
    guidance_version, ollama_structured_answer, select_with_ollama, supplement_from_cloud,
)
import rag
from email_auth import (
    AccountStore, CODE_TTL, CodeRateLimit, RESEND_DELAY, SESSION_TTL,
    configured_mailer, normalize_email, read_trading_settings,
)
from personal_memory import CONSENT_VERSION, PersonalMemory, history_topic
from search_history import CONSENT_VERSION as HISTORY_CONSENT_VERSION, SearchHistory
from source_ingest import MAX_CHUNKS, MAX_UPLOAD_BYTES, SourceDrafts
from user_settings import CARE_CONSENT, UserSettings


ROOT = Path(__file__).resolve().parent
TOKEN_COOKIE = "dolbom_session"
CHALLENGE_COOKIE = "dolbom_challenge"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/favicon.ico": ("brand/favicon.ico", "image/x-icon"),
    "/brand/dolbom.svg": ("brand/dolbom.svg", "image/svg+xml"),
    "/brand/navigation.svg": ("brand/navigation.svg", "image/svg+xml"),
    "/brand/neighborhood.webp": ("brand/neighborhood.webp", "image/webp"),
    "/brand/apple-touch-icon.png": ("brand/apple-touch-icon.png", "image/png"),
    "/brand/icon-192.png": ("brand/icon-192.png", "image/png"),
    "/brand/icon-512.png": ("brand/icon-512.png", "image/png"),
}


class Application:
    def __init__(self, accounts, index, origin, models=None, selector=None, mailer=None,
                 answer_profile="evidence", supplementer=None, sources=None):
        self.accounts = accounts
        self.index = index
        self.origin = origin
        self.models = models
        self.selector = selector
        self.supplementer = supplementer
        self.mailer = mailer
        self.answer_profile = answer_profile
        self.memory = PersonalMemory(accounts)
        self.history = SearchHistory(accounts)
        self.user_settings = UserSettings(accounts)
        self.source_drafts = SourceDrafts((sources or index.parent / "sources") / "uploads")
        self.index_lock = Lock()
        self.config_lock = RLock()
        self.cloud_supplementer = supplementer
        self.ollama_model = ""
        with closing(accounts.connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS answer_configuration (
                    id INTEGER PRIMARY KEY CHECK (id = 1), profile TEXT NOT NULL, ollama TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS answer_guidance (
                    id INTEGER PRIMARY KEY CHECK (id = 1), guidance TEXT NOT NULL
                )
            """)

    def prompt_settings(self, payload=None):
        with closing(self.accounts.connect()) as db, db:
            if payload is not None:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT guidance FROM answer_guidance WHERE id = 1").fetchone()
            current = row[0] if row else DEFAULT_GUIDANCE
            if payload is not None:
                if payload.get("version") != guidance_version(current):
                    raise RequestError(409, "다른 관리자가 지침을 수정했습니다. 화면을 새로고침해 현재 지침을 확인하세요.")
                new = payload.get("guidance")
                if not isinstance(new, str) or not 1 <= len(new.strip()) <= 4000 or re.search(
                    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", new
                ):
                    raise ValueError("답변 작성 지침을 1~4,000자의 텍스트로 입력하세요.")
                current = new.strip()
                if current == DEFAULT_GUIDANCE:
                    db.execute("DELETE FROM answer_guidance WHERE id = 1")
                else:
                    db.execute("INSERT INTO answer_guidance VALUES (1, ?) ON CONFLICT(id) DO UPDATE "
                               "SET guidance = excluded.guidance", (current,))
        return {"guidance": current, "version": guidance_version(current), "default_guidance": DEFAULT_GUIDANCE,
                "evidence_rules": SUPPLEMENT_PROMPT}

    def model_settings(self, payload=None):
        with self.config_lock:
            if payload is not None:
                profile, ollama = payload.get("profile"), payload.get("ollama", "")
                if (profile not in ("evidence", "test", "implementation", "local")
                        or not isinstance(ollama, str) or len(ollama) > 120
                        or (profile == "local" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:./_-]*", ollama))):
                    raise ValueError("답변 방식과 Ollama 모델명을 확인하세요.")
                if profile in {"test", "implementation"} and not self.cloud_supplementer:
                    raise ValueError("클라우드 AI를 사용하려면 서버에 인증 설정이 필요합니다.")
                self.selector = partial(select_with_ollama, ollama) if profile == "local" else None
                self.supplementer = self.cloud_supplementer if profile in {"test", "implementation"} else None
                self.answer_profile, self.ollama_model = profile, ollama
            return {"profile": self.answer_profile, "ollama": self.ollama_model,
                    "cloud_available": bool(self.cloud_supplementer), "cloud_model": TEST_MODEL}

    def save_model_settings(self, payload):
        with self.config_lock:
            previous = self.model_settings()
            config = self.model_settings(payload)
            try:
                with closing(self.accounts.connect()) as db, db:
                    db.execute("""
                        INSERT INTO answer_configuration VALUES (1, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET profile = excluded.profile, ollama = excluded.ollama
                    """, (config["profile"], config["ollama"]))
            except sqlite3.Error:
                self.model_settings(previous)
                raise
            return config

    @property
    def can_use_external_model(self):
        return self.answer_profile in {"test", "implementation"}

    def ask(self, payload, owner, *, can_compare=False):
        started_at = perf_counter()
        question = payload.get("question")
        region = payload.get("region")
        if region is None:
            region = self.memory.get(owner)["region"] or "national"
        as_of = payload.get("as_of")
        allow_external = payload.get("allow_external_model", False)
        retrieval = payload.get("retrieval", "hybrid" if self.models else "keyword")
        if ("retrieval" in payload and not can_compare) or retrieval not in ("keyword", "hybrid"):
            raise ValueError("관리자 검색 비교에서만 검색 방식을 지정할 수 있습니다.")
        if retrieval == "hybrid" and self.models is None:
            raise ValueError("하이브리드 검색이 준비되지 않았습니다.")
        models = self.models if retrieval == "hybrid" else None
        if not isinstance(question, str) or not isinstance(region, str) or (
            as_of is not None and not isinstance(as_of, str)
        ) or not isinstance(allow_external, bool):
            raise ValueError("질문·지역·기준일 형식을 확인하세요.")
        if not 1 <= len(question.strip()) <= 500 or region not in rag.REGIONS:
            raise ValueError("지원 지역과 1~500자 사이의 질문을 입력하세요.")
        grant = self.history.grant(owner)
        preferences = self.memory.search_preferences(owner)
        local_question = question.strip()
        disease_subject = rag.disease_followup_subject(local_question)
        profile_key = payload.get("care_profile")
        if profile_key is not None:
            if not isinstance(profile_key, str) or not re.fullmatch(r"[0-9a-f]{32}", profile_key):
                raise ValueError("돌봄 프로필을 확인하세요.")
        use_profile = preferences.get("use_care_profile", True)
        profile = self.user_settings.profile(owner, profile_key) if use_profile else None
        if profile_key is not None and profile is None:
            raise ValueError("돌봄 프로필을 찾을 수 없습니다.")
        profile_used = False
        named_regions = [key for key, city in rag.LOCAL_REGION_NAMES.items() if city[:-1] in question]
        if len(named_regions) == 1:
            region = named_regions[0]
        memory = None
        if preferences.get("use_search_memory") and len(named_regions) < 2:
            memory = history_topic(question, region, lambda: self.history.recent_topics(owner))
            if memory and len(local_question) + len(memory["topic"]) + 1 <= 500:
                local_question = (f"{disease_subject} {memory['topic']}" if disease_subject
                                  else f"{memory['topic']} {local_question}")
                if region == "national":
                    region = memory["region"]
            else:
                memory = None
        if use_profile and not named_regions and region == "national" and (
            profile or re.search(r"(?:우리|내|저희)\s*(?:지역|동네)", question)
        ):
            residence = (profile or {}).get("residence") or self.user_settings.preferences(owner)["residence"]
            region = next((key for key, city in rag.LOCAL_REGION_NAMES.items() if city[:-1] in residence), region)
            profile_used = region != "national"
        question_without_profile = local_question
        profile_region_used = profile_used
        if profile and re.search(r"대상|자격|조건|신청|이용할|받을|해당|맞는|우리 아이|우리 가족|나에게|저에게", question):
            clues = [] if disease_subject else [profile["diagnosis"]]
            if profile["age"] is not None:
                clues.append(f"만 {profile['age']}세")
            sex = {"female": "여성", "male": "남성"}.get(profile["sex"])
            if sex:
                clues.append(sex)
            context = " ".join(clue for clue in clues if clue)
            if context and len(local_question) + len(context) < 485:
                local_question = f"{local_question}\n참고 조건: {context}"
                profile_used = True
        with self.config_lock:
            configured_profile, local_selector, supplementer = self.answer_profile, self.selector, self.supplementer
            ollama_model = self.ollama_model
        effective_profile = "evidence"
        selector = None
        if local_selector:
            def selector(question, passages):
                nonlocal effective_profile
                try:
                    selected = local_selector(question, passages, region=region, as_of=as_of or date.today().isoformat())
                except OSError:
                    return [passages[0]["id"]]
                effective_profile = configured_profile
                return selected
        local_started_at = perf_counter()
        general_criteria = False
        with self.index_lock:
            result = rag.answer(self.index, local_question, region=region, as_of=as_of,
                                models=models, selector=selector)
            if not result["answer"] and local_question != question_without_profile:
                # A profile clue can push the general policy below the reranking cutoff.
                # Keep the resolved topic, region, date and evidence checks for the retry.
                effective_profile = "evidence"
                result = rag.answer(self.index, question_without_profile, region=region, as_of=as_of,
                                    models=models, selector=selector)
                profile_used = profile_region_used
                general_criteria = bool(result["answer"])
        prompt_version = PROMPT_VERSION if effective_profile != "evidence" else None
        cloud_status = "not_requested"
        cloud_ms = None
        summary, highlights = [], []
        evidence = result["answer"] + result["related_evidence"]
        if effective_profile == "local" and result["answer"]:
            settings = self.prompt_settings()
            try:
                local = grounded_summary(evidence, settings["guidance"], partial(ollama_structured_answer, ollama_model))
                summary, highlights = local["summary"], local["highlights"]
                prompt_version = settings["version"]
            except OSError:
                pass  # Keep the selected local evidence available.
        local_ms = round((perf_counter() - local_started_at) * 1000, 1)
        if configured_profile in {"test", "implementation"} and allow_external:
            cloud_status = "insufficient_local_evidence"
            if supplementer and result["answer"]:
                cloud_started_at = perf_counter()
                try:
                    settings = self.prompt_settings()
                    supplement = supplementer(evidence, guidance=settings["guidance"])
                    if supplement is None:
                        cloud_status = "no_approved_evidence"
                    else:
                        effective_profile = configured_profile
                        prompt_version = settings["version"]
                        summary, highlights = supplement["summary"], supplement["highlights"]
                        cloud_status = "summarized" if summary else "no_additional_guidance"
                except OSError:
                    cloud_status = "unavailable"
                finally:
                    cloud_ms = round((perf_counter() - cloud_started_at) * 1000, 1)
        result |= {"answer_profile": effective_profile, "prompt_version": prompt_version,
                   "retrieval": retrieval, "cloud_status": cloud_status, "summary": summary, "highlights": highlights,
                   "general_criteria": general_criteria,
                   "care_profile_used": profile_used, "history_topic": memory["topic"] if memory else None}
        result["search_info"] = {
            "index_engine": "SQLite",
            "embedding_model": models.name if models else None,
            "reranking_model": getattr(models, "reranker_name", None),
            "timing_ms": {
                "local": local_ms,
                "cloud": cloud_ms,
                "total": round((perf_counter() - started_at) * 1000, 1),
            },
        }
        saved = False
        if grant:
            try:
                saved = self.history.record(owner, grant, question.strip(), result)
            except sqlite3.Error:
                pass
        response = result | {"history_saved": saved, "history_enabled": bool(grant)}
        if not saved:
            response["history_snapshot"] = self.history.snapshot(owner, question.strip(), result)
        return response

    def browse(self, query, region=None):
        with self.index_lock:
            return rag.browse_passages(self.index, query, region)

    def review_draft(self, draft):
        prefix = f"upload-{draft['id']}-"
        with self.index_lock, closing(sqlite3.connect(self.index.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            indexed = {row["id"]: row for row in db.execute(
                "SELECT * FROM passage WHERE id >= ? AND id < ?", (prefix, prefix[:-1] + ".")
            )}
        chunks = []
        for chunk in draft["chunks"]:
            row = indexed.get(prefix + str(chunk["number"]))
            chunks.append(chunk | ({"body": row["body"], "locator": row["locator"], "indexed": True}
                                   if row else {"indexed": False}))
        metadata_keys = ("title", "agency", "url", "region", "kind", "checked_on", "valid_from", "valid_to")
        existing = next(iter(indexed.values()), None)
        metadata = {key: existing[key] for key in metadata_keys} if existing else {}
        return draft | {"chunks": chunks, "metadata": metadata}

    def apply_draft(self, draft, payload):
        selection, metadata = payload.get("chunks"), payload.get("metadata")
        if not isinstance(selection, list) or not 1 <= len(selection) <= MAX_CHUNKS or not isinstance(metadata, dict):
            raise ValueError("검토한 단락과 출처 정보를 입력하세요.")
        metadata = {key: metadata.get(key) for key in (
            "title", "agency", "url", "region", "kind", "checked_on", "valid_from", "valid_to"
        )}
        if any(value is not None and (not isinstance(value, str) or len(value) > 2000)
               for value in metadata.values()):
            raise ValueError("출처 정보의 길이와 형식을 확인하세요.")
        allowed = {chunk["number"] for chunk in draft["chunks"]}
        entries, seen = [], set()
        for chunk in selection:
            if not isinstance(chunk, dict):
                raise ValueError("검토한 단락의 형식을 확인하세요.")
            number, body, locator = chunk.get("number"), chunk.get("body"), chunk.get("locator")
            if (type(number) is not int or number not in allowed or number in seen
                    or not isinstance(body, str) or not 1 <= len(body.strip()) <= 6000
                    or not isinstance(locator, str) or not 1 <= len(locator.strip()) <= 500):
                raise ValueError("검토한 단락 번호, 본문과 원문 위치를 확인하세요.")
            seen.add(number)
            entries.append(metadata | {"id": f"upload-{draft['id']}-{number}",
                                       "body": body.strip(), "locator": locator.strip()})
        with self.index_lock:
            count = rag.append_passages(self.index, entries, self.models)
        return {"indexed": count, "draft": self.review_draft(draft)}

    def publish(self, corpus):
        if not isinstance(corpus.get("passages"), list) or len(corpus["passages"]) > 2000:
            raise ValueError("passages 배열에 자료를 최대 2,000건까지 넣을 수 있습니다.")
        with self.index_lock, TemporaryDirectory(dir=self.index.parent) as tmp:
            source = Path(tmp) / "corpus.json"
            next_index = Path(tmp) / "next.sqlite3"
            source.write_text(json.dumps(corpus, ensure_ascii=False), encoding="utf-8")
            count = rag.build_index(source, next_index, models=self.models)
            os.replace(next_index, self.index)
        return {"indexed": count}


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Handler(BaseHTTPRequestHandler):
    server_version = "Dolbom"
    sys_version = ""

    @property
    def app(self):
        return self.server.app

    @property
    def origin(self):
        return self.server.listener_origin or self.app.origin

    def reply(self, code, body, content_type="application/json; charset=utf-8", cookies=(), *, attachment=None):
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if attachment:
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(attachment, safe=""))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def cookie_header(self, name, token, max_age):
        secure = "; Secure" if self.origin.startswith("https://") else ""
        return f"{name}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"

    def cookie_value(self, name):
        try:
            value = SimpleCookie(self.headers.get("Cookie", "")).get(name)
            return value.value if value else ""
        except CookieError:
            return ""

    def credentials(self):
        authorization = self.headers.get("Authorization")
        if authorization is not None:
            scheme, _, token = authorization.partition(" ")
            return (token if scheme.lower() == "bearer" else ""), "mobile"
        return self.cookie_value(TOKEN_COOKIE), "web"

    def read_body(self, limit, content_type):
        if self.headers.get_content_type() != content_type:
            raise RequestError(415, f"{content_type} 본문이 필요합니다.")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise RequestError(400, "요청 본문 길이가 올바르지 않습니다.") from exc
        if length <= 0:
            raise RequestError(400, "요청 본문을 입력하세요.")
        if length > limit:
            raise RequestError(413, "요청 본문이 너무 큽니다.")
        return self.rfile.read(length)

    def payload(self, limit):
        payload = json.loads(self.read_body(limit, "application/json"))
        if not isinstance(payload, dict):
            raise RequestError(400, "JSON 객체를 입력하세요.")
        return payload

    def request_code(self, channel):
        payload = self.payload(8192)
        email = normalize_email(payload.get("email"))
        if self.app.mailer is None:
            raise RequestError(503, "인증 메일 발송이 아직 설정되지 않았습니다.")
        try:
            challenge, code = self.app.accounts.new_challenge(email, channel, self.client_address[0])
        except CodeRateLimit as exc:
            raise RequestError(429, "인증코드 요청이 많습니다. 잠시 후 다시 시도하세요.") from exc
        if code:
            try:
                self.app.mailer(email, code)
            except (OSError, ValueError, smtplib.SMTPException):
                self.app.accounts.discard_challenge(challenge)
                raise RequestError(503, "인증 메일을 보내지 못했습니다. 잠시 후 다시 시도하세요.") from None
        result = {"message": "등록된 이메일이면 인증코드가 전송됩니다.",
                  "expires_in": CODE_TTL, "resend_after": RESEND_DELAY}
        if channel == "web":
            return self.reply(202, result, cookies=(self.cookie_header(CHALLENGE_COOKIE, challenge, CODE_TTL),))
        return self.reply(202, result | {"challenge": challenge})

    def login(self, channel):
        payload = self.payload(8192)
        email = normalize_email(payload.get("email"))
        code = payload.get("code")
        challenge = self.cookie_value(CHALLENGE_COOKIE) if channel == "web" else payload.get("challenge", "")
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code) or not isinstance(challenge, str):
            raise RequestError(400, "이메일과 6자리 인증코드를 확인하세요.")
        verified = self.app.accounts.verify(
            challenge, email, code, channel, self.cookie_value(TOKEN_COOKIE) if channel == "web" else "",
        )
        if not verified:
            raise RequestError(401, "인증코드가 올바르지 않거나 만료되었습니다.")
        user, token = verified
        if channel == "web":
            return self.reply(200, {"user": user}, cookies=(
                self.cookie_header(TOKEN_COOKIE, token, SESSION_TTL),
                self.cookie_header(CHALLENGE_COOKIE, "", 0),
            ))
        return self.reply(200, {"user": user, "access_token": token, "token_type": "Bearer",
                                "expires_in": SESSION_TTL})

    def route(self):
        target = urlsplit(self.path)
        path = target.path
        configured = urlsplit(self.origin)
        host = self.headers.get("Host", "").lower()
        allowed_hosts = {configured.netloc.lower()}
        if configured.hostname in {"localhost", "127.0.0.1"}:
            suffix = f":{configured.port}" if configured.port is not None else ""
            allowed_hosts = {f"localhost{suffix}", f"127.0.0.1{suffix}"}
        if host not in allowed_hosts:
            raise RequestError(400, "접속 주소를 확인하세요.")
        expected_origin = f"{configured.scheme}://{host}"
        origin = self.headers.get("Origin")
        if origin is not None and origin != expected_origin:
            raise RequestError(403, "허용되지 않은 요청 출처입니다.")
        if self.command == "GET" and path in STATIC:
            filename, content_type = STATIC[path]
            return self.reply(200, (ROOT / "web" / filename).read_bytes(), content_type)
        if self.command == "GET" and path in ("/admin", "/settings", "/history"):
            token, channel = self.credentials()
            user = self.app.accounts.identify(token, channel)
            if channel != "web" or not user or (path == "/admin" and user["role"] != "admin"):
                raise RequestError(403, "이 화면을 열 수 있는 계정으로 로그인해 주세요.")
            return self.reply(200, (ROOT / "web" / "index.html").read_bytes(), "text/html; charset=utf-8")
        if self.command == "GET" and path == "/health":
            return self.reply(200, {"status": "ok"})
        auth_routes = {
            "/api/v1/session/request-code": (self.request_code, "web"),
            "/api/v1/token/request-code": (self.request_code, "mobile"),
            "/api/v1/session": (self.login, "web"),
            "/api/v1/token": (self.login, "mobile"),
        }
        if self.command == "POST" and path in auth_routes:
            action, channel = auth_routes[path]
            if channel == "web" and origin != expected_origin:
                raise RequestError(403, "웹 요청 출처를 확인하세요.")
            return action(channel)
        routes = {("GET", "/api/v1/me"), ("POST", "/api/v1/ask"),
                  ("GET", "/api/v1/search-preferences"), ("POST", "/api/v1/search-preferences"),
                  ("GET", "/api/v1/history"), ("POST", "/api/v1/history"),
                  ("GET", "/api/v1/history/settings"),
                  ("POST", "/api/v1/history/save-result"),
                  ("POST", "/api/v1/logout"), ("POST", "/api/v1/admin/corpus"),
                  ("GET", "/api/v1/admin/source-drafts"), ("POST", "/api/v1/admin/source-drafts"),
                  ("GET", "/api/v1/admin/model-settings"), ("POST", "/api/v1/admin/model-settings"),
                  ("GET", "/api/v1/admin/answer-prompt"), ("POST", "/api/v1/admin/answer-prompt"),
                  ("GET", "/api/v1/user-settings"), ("POST", "/api/v1/user-settings"),
                  ("GET", "/api/v1/care-profiles"), ("POST", "/api/v1/care-profiles"),
                  ("POST", "/api/v1/care-profiles/default"),
                  ("GET", "/api/v1/admin/passages"), ("GET", "/api/v1/memory"),
                  ("POST", "/api/v1/memory"), ("DELETE", "/api/v1/memory")}
        history_entry = re.fullmatch(r"/api/v1/history/([1-9][0-9]{0,17})", path)
        draft_item = re.fullmatch(r"/api/v1/admin/source-drafts/([0-9a-f]{64})(/original)?", path)
        care_item = re.fullmatch(r"/api/v1/care-profiles/([0-9a-f]{32})", path)
        if ((self.command, path) not in routes and not (history_entry and self.command in {"GET", "DELETE"})
                and not (draft_item and self.command in {"GET", "POST"})
                and not (care_item and self.command in {"POST", "DELETE"})):
            raise RequestError(404, "요청 경로를 찾을 수 없습니다.")
        token, channel = self.credentials()
        user = self.app.accounts.identify(token, channel)
        if not user:
            raise RequestError(401, "로그인이 필요합니다.")
        if self.command in {"POST", "DELETE"} and channel == "web" and origin != expected_origin:
            raise RequestError(403, "웹 요청 출처를 확인하세요.")
        if path.endswith("/me"):
            return self.reply(200, {"user": user, "features": {
                "external_model_test": self.app.can_use_external_model,
                "retrieval_comparison": self.app.models is not None and user["role"] == "admin"
                                        and channel == "web",
                "region_consent_version": CONSENT_VERSION,
                "history_consent_version": HISTORY_CONSENT_VERSION,
                "care_consent_version": CARE_CONSENT,
            }})
        if path == "/api/v1/user-settings":
            payload = self.payload(16384) if self.command == "POST" else None
            return self.reply(200, self.app.user_settings.preferences(user["name"], payload))
        if path == "/api/v1/care-profiles/default":
            key = self.payload(4096).get("id")
            if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key):
                raise RequestError(400, "기본 돌봄 대상자를 확인하세요.")
            if not self.app.user_settings.set_default_profile(user["name"], key):
                raise RequestError(404, "돌봄 프로필을 찾을 수 없습니다.")
            return self.reply(200, {"default_id": key})
        if path == "/api/v1/care-profiles":
            if self.command == "POST":
                return self.reply(200, self.app.user_settings.save_profile(user["name"], self.payload(8192)))
            brief = parse_qs(target.query, max_num_fields=1).get("brief") == ["1"]
            owner = user["name"]
            profiles = self.app.user_settings.profiles(owner, brief=brief)
            if not brief:
                return self.reply(200, {"profiles": profiles, "default_id": profiles[0]["id"] if profiles else None})
            residence = self.app.user_settings.preferences(owner)["residence"]
            hint = next((key for key, label in rag.LOCAL_REGION_NAMES.items() if label[:-1] in residence), None)
            return self.reply(200, {"profiles": profiles, "region_hint": hint})
        if care_item:
            if self.command == "DELETE":
                if self.app.user_settings.delete_profile(user["name"], care_item[1]):
                    return self.reply(200, {"deleted": True})
            else:
                profile = self.app.user_settings.save_profile(user["name"], self.payload(8192), care_item[1])
                if profile:
                    return self.reply(200, profile)
            raise RequestError(404, "돌봄 프로필을 찾을 수 없습니다.")
        if path == "/api/v1/history":
            owner = user["name"]
            if self.command == "POST":
                return self.reply(200, self.app.history.set_enabled(owner, self.payload(4096)))
            filters = parse_qs(target.query, max_num_fields=4)
            before = filters.get("before", [None])[0]
            if before is not None and not re.fullmatch(r"[1-9][0-9]{0,17}", before):
                raise RequestError(400, "검색 기록 목록 위치를 확인하세요.")
            listing = self.app.history.list(owner, int(before) if before else None,
                                            query=filters.get("q", [""])[0],
                                            start_date=filters.get("from", [None])[0],
                                            end_date=filters.get("to", [None])[0])
            return self.reply(200, listing | {"enabled": bool(self.app.history.grant(owner))})
        if path == "/api/v1/history/settings":
            return self.reply(200, {"enabled": bool(self.app.history.grant(user["name"]))})
        if path == "/api/v1/history/save-result":
            if not self.app.history.save_snapshot(user["name"], self.payload(12 * 1024 * 1024)):
                raise RequestError(400, "이 결과의 저장 요청이 만료되었거나 유효하지 않습니다.")
            return self.reply(200, {"saved": True})
        if history_entry:
            entry_id = int(history_entry[1])
            if self.command == "DELETE":
                if self.app.history.delete(user["name"], entry_id):
                    return self.reply(200, {"deleted": True})
            else:
                entry = self.app.history.get(user["name"], entry_id)
                if entry:
                    return self.reply(200, entry)
            raise RequestError(404, "검색 기록을 찾을 수 없습니다.")
        if path.endswith("/memory"):
            owner = user["name"]
            if self.command == "POST":
                memory = self.app.memory.save(owner, self.payload(4096))
            elif self.command == "DELETE":
                memory = self.app.memory.forget(owner)
            else:
                memory = self.app.memory.get(owner)
            return self.reply(200, memory)
        if path.endswith("/search-preferences"):
            changes = self.payload(4096) if self.command == "POST" else None
            can_compare = self.app.models is not None and user["role"] == "admin" and channel == "web"
            return self.reply(200, self.app.memory.search_preferences(user["name"], changes, admin=can_compare))
        if path.endswith("/logout"):
            self.app.accounts.revoke(token, channel)
            return self.reply(200, {"status": "ok"},
                              cookies=(self.cookie_header(TOKEN_COOKIE, "", 0),) if channel == "web" else ())
        if path.endswith("/ask"):
            return self.reply(200, self.app.ask(self.payload(16384), user["name"],
                                               can_compare=user["role"] == "admin" and channel == "web"))
        if user["role"] != "admin" or channel != "web":
            raise RequestError(403, "웹 관리자 계정으로 로그인하세요.")
        if path == "/api/v1/admin/model-settings":
            config = self.app.save_model_settings(self.payload(4096)) if self.command == "POST" else self.app.model_settings()
            return self.reply(200, config)
        if path == "/api/v1/admin/answer-prompt":
            return self.reply(200, self.app.prompt_settings(self.payload(65536) if self.command == "POST" else None))
        if path == "/api/v1/admin/source-drafts":
            if self.command == "GET":
                return self.reply(200, {"drafts": self.app.source_drafts.list()})
            filename = parse_qs(target.query, max_num_fields=1).get("filename", [""])[0]
            draft = self.app.source_drafts.upload(filename, self.read_body(MAX_UPLOAD_BYTES, "application/octet-stream"))
            return self.reply(200, self.app.review_draft(draft))
        if draft_item:
            draft = self.app.source_drafts.get(draft_item[1])
            if not draft:
                raise RequestError(404, "검토 자료를 찾을 수 없습니다.")
            if draft_item[2]:
                if self.command != "GET":
                    raise RequestError(405, "원문은 내려받을 수 있습니다.")
                original = self.app.source_drafts.root / draft["id"] / ("original" + draft["extension"])
                return self.reply(200, original.read_bytes(), "application/octet-stream", attachment=draft["filename"])
            if self.command == "GET":
                return self.reply(200, self.app.review_draft(draft))
            return self.reply(200, self.app.apply_draft(draft, self.payload(12 * 1024 * 1024)))
        if path.endswith("/passages"):
            params = parse_qs(target.query, max_num_fields=6)
            return self.reply(200, self.app.browse(params.get("q", [""])[0],
                                                   params.get("region", [None])[0]))
        try:
            return self.reply(200, self.app.publish(self.payload(4 * 1024 * 1024)))
        except (AttributeError, KeyError, TypeError, sqlite3.IntegrityError) as exc:
            raise RequestError(400, "자료 구조, ID와 근거 관계를 확인하세요.") from exc

    def dispatch(self):
        try:
            self.route()
        except RequestError as exc:
            self.reply(exc.status, {"error": str(exc)})
        except (UnicodeError, ValueError) as exc:
            self.reply(400, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except (OSError, sqlite3.Error):
            self.reply(503, {"error": "서비스가 일시적으로 자료를 읽을 수 없습니다."})

    do_GET = dispatch
    do_POST = dispatch
    do_DELETE = dispatch

    def log_request(self, code="-", size="-"):
        # Never log query strings, request bodies, email codes or tokens.
        self.log_message("%s %s", self.command, code)


class Server(ThreadingHTTPServer):
    def __init__(self, address, app, *, listener_origin=None):
        self.app = app
        self.listener_origin = listener_origin
        super().__init__(address, Handler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", type=Path, default=ROOT / "data" / "accounts.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)
    user = commands.add_parser("add-user")
    user.add_argument("email")
    user.add_argument("--admin", action="store_true")
    bind = commands.add_parser("bind-email")
    bind.add_argument("username")
    bind_source = bind.add_mutually_exclusive_group(required=True)
    bind_source.add_argument("--email")
    bind_source.add_argument("--from-trading-env", type=Path)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8010)
    serve.add_argument("--wifi-ip", type=IPv4Address, metavar="IPv4",
                       help="같은 Wi-Fi에서 접속할 수 있도록 이 컴퓨터의 Wi-Fi IPv4 주소에서도 수신")
    serve.add_argument("--index", type=Path, default=ROOT / "data" / "service.sqlite3")
    serve.add_argument("--semantic", action="store_true")
    serve.add_argument("--ollama")
    serve.add_argument("--answer-profile", choices=("evidence", "test", "implementation", "local"))
    serve.add_argument("--openai-key-env", type=Path)
    serve.add_argument("--trading-smtp-env", type=Path)
    args = parser.parse_args()
    try:
        accounts = AccountStore(args.accounts)
        if args.command == "add-user":
            accounts.create(args.email, "admin" if args.admin else "user")
            print("이메일 계정 등록 완료")
            return
        if args.command == "bind-email":
            email = args.email
            if args.from_trading_env:
                email = read_trading_settings(args.from_trading_env, {"TRADING_ADMIN_EMAIL"}).get(
                    "TRADING_ADMIN_EMAIL"
                )
            accounts.bind_email(args.username, email)
            print(f"이메일 연결 완료: {args.username}")
            return
        if args.wifi_ip and (args.wifi_ip.is_unspecified or args.wifi_ip.is_loopback or args.wifi_ip.is_multicast):
            raise ValueError("Wi-Fi 인터페이스에 할당된 IPv4 주소를 지정하세요.")
        mailer = configured_mailer(trading_env=args.trading_smtp_env)
        models = rag.SemanticModels() if args.semantic else None
        if not args.index.exists():
            rag.build_index(ROOT / "data" / "regional-care-corpus.json", args.index, models)
        with closing(sqlite3.connect(args.index.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            model, = db.execute("SELECT name FROM model").fetchone()
        if model != (models.name if models else "keyword"):
            raise ValueError("색인과 서버의 의미 검색 설정을 맞추세요.")
        profile = args.answer_profile or ("local" if args.ollama else "evidence")
        key = os.environ.get("DOLBOM_OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if not key and args.openai_key_env:
            config = read_trading_settings(args.openai_key_env, {"TRADING_OPENAI_API_KEY", "OPENAI_API_KEY"})
            key = config.get("TRADING_OPENAI_API_KEY") or config.get("OPENAI_API_KEY")
        origin = f"http://localhost:{args.port}"
        app = Application(accounts, args.index, origin, models, mailer=mailer,
                          supplementer=partial(supplement_from_cloud, key) if key else None)
        with closing(accounts.connect()) as db:
            saved_config = db.execute("SELECT profile, ollama FROM answer_configuration WHERE id = 1").fetchone()
        if saved_config:
            profile, ollama = saved_config
        else:
            ollama = args.ollama or ""
        app.model_settings({"profile": profile, "ollama": ollama})
        with ExitStack() as listeners:
            server = listeners.enter_context(Server(("127.0.0.1", args.port), app))
            app.origin = f"http://localhost:{server.server_port}"
            if args.wifi_ip:
                wifi_origin = f"http://{args.wifi_ip}:{server.server_port}"
                wifi = listeners.enter_context(Server((str(args.wifi_ip), server.server_port), app,
                                                      listener_origin=wifi_origin))
                Thread(target=wifi.serve_forever, daemon=True).start()
                listeners.callback(wifi.shutdown)
                print(f"휴대폰 Wi-Fi 접속 주소 {wifi_origin}", flush=True)
            print(f"돌봄연대 웹 서버 실행 중: {app.origin}", flush=True)
            server.serve_forever()
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(2, f"오류: {exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
