"""User-controlled settings and local interpretation of questions using saved history."""

from contextlib import closing
from datetime import datetime, timezone
import json
import re

from rag import DISEASE_NAMES, REGIONS, disease_followup_subject


CONSENT_VERSION = "region-preference-v1"
HISTORY_CONTEXT_VERSION = "history-context-v1"

# Restrict topic carry-over to references and questions with an omitted subject.
REFERENCE = re.compile(r"아까|지난번|저번|앞서|이전에|말했던|그때|그럼|그러면|거기|그곳|그거|그\s+(?:시설|제도|지원|연금|서비스)")
FOLLOWUP_DETAIL = re.compile(r"신청|청구|접수|방법|서류|기한|대기|요금|비용|이용료|대상|조건|자격|문의|연락|전화|얼마|어디|언제|받을|가능|맞는|지원받")
GENERIC_TERM = re.compile(
    r"(?:신청|청구|접수|방법|서류|준비|필요|대기|요금|비용|이용료|기한|자격|조건|대상|문의|연락|전화|"
    r"얼마|어디|언제|어떻|어떻게|무엇|어떤|받으|받을|가능|알려|있나|있어|해야|되나|되요|돼요|"
    r"시설|제도|서비스|절차|지원|이용|저도|나도|우리|내가|제가|저한테|맞는|것인가|있나요|할까|하나|하죠|인가|건가|해요|되나요)[가-힣]*"
)
BENEFICIARY = re.compile(r"(?:가족|아이|자녀|배우자|부모|본인|장애|성인)(?:가|이|은|는|도|에게|에게도)?")


def history_topic(question, current_region, history):
    if disease_followup_subject(question) in DISEASE_NAMES:
        # Carry the registration question forward, never the previous disease.
        latest = next(iter(history()), None)
        if latest and latest["scope"] == "national" and not latest["ambiguous"]:
            title = latest["title"] or ""
            if "산정특례" in title and re.search(r"유전(?:자|학)\s*검사", title):
                stage = "재등록" if "재등록" in latest["question"] else "등록"
                return {"topic": f"산정특례 {stage} 유전자 검사 기준", "region": "national"}
        return None
    reference = REFERENCE.search(question)
    if not reference and not FOLLOWUP_DETAIL.search(question):
        return None
    words = re.findall(r"[가-힣A-Za-z0-9]+", REFERENCE.sub(" ", question))
    terms = [re.sub(r"(?:에서는|에서|이랑|에는|에도|으로|은|는|이|가|을|를|도)$", "", word)
             for word in words if len(word) > 1 and not GENERIC_TERM.fullmatch(word) and not BENEFICIARY.fullmatch(word)]
    if terms and not reference:
        return None  # The current question names its own subject.
    records = history()  # Only read this owner's history for a possible follow-up.
    for record in (records if terms else records[:1]):
        title = record["title"]
        compatible_region = current_region == "national" or record["scope"] in (current_region, "national")
        if not title or not compatible_region or record["ambiguous"]:
            continue
        if terms and not all(term in record["question"] or term in title for term in terms):
            continue
        title = title.rsplit(" · ", 1)[-1]
        topic = re.split(r"이란|란 무엇|\s+(?:신청|청구|이용료|이용 요건|야간|목록|온라인 상담)", title, maxsplit=1)[0]
        return {"topic": (topic.strip() or title)[:100], "region": record["scope"]}
    return None


class PersonalMemory:
    def __init__(self, accounts):
        self.accounts = accounts
        with closing(accounts.connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS region_memory (
                    owner TEXT PRIMARY KEY REFERENCES account(name) ON DELETE CASCADE,
                    region TEXT NOT NULL CHECK (region IN ('national', 'gwangmyeong', 'gongju')),
                    consent_version TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS search_preferences (
                    owner TEXT PRIMARY KEY REFERENCES account(name) ON DELETE CASCADE,
                    settings TEXT NOT NULL
                )
            """)

    def search_preferences(self, owner, changes=None, *, admin=False):
        switches = {"allow_external_model", "use_search_memory", "use_care_profile"}
        allowed = {"region", *switches}
        if admin:
            allowed.add("retrieval")
        if changes is not None and (
            not changes or set(changes) - allowed
            or ("region" in changes and changes["region"] not in (None, *REGIONS))
            or any(type(changes[key]) is not bool for key in switches & changes.keys())
            or ("retrieval" in changes and changes["retrieval"] not in ("keyword", "hybrid"))
        ):
            raise ValueError("검색 선택을 확인하세요.")
        with closing(self.accounts.connect()) as db, db:
            if changes is not None:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT settings FROM search_preferences WHERE owner = ?", (owner,)).fetchone()
            settings = json.loads(row[0]) if row else {}
            if changes is not None:
                settings.update(changes)
                if "use_search_memory" in changes:
                    settings["history_context_version"] = HISTORY_CONTEXT_VERSION
                    settings["history_context_changed_at"] = datetime.now(timezone.utc).isoformat()
                db.execute("""
                    INSERT INTO search_preferences (owner, settings) VALUES (?, ?)
                    ON CONFLICT(owner) DO UPDATE SET settings = excluded.settings
                """, (owner, json.dumps(settings)))
        if settings.get("use_search_memory") and settings.get("history_context_version") != HISTORY_CONTEXT_VERSION:
            settings["use_search_memory"] = False
        return {key: value for key, value in settings.items() if key in allowed and value is not None}

    def get(self, owner):
        with closing(self.accounts.connect()) as db:
            row = db.execute("""
                SELECT region, updated_at FROM region_memory
                WHERE owner = ? AND consent_version = ?
            """, (owner, CONSENT_VERSION)).fetchone()
        return {"region": row[0], "updated_at": row[1]} if row else {"region": None}

    def save(self, owner, payload):
        region = payload.get("region")
        if (set(payload) != {"region", "consent_version"}
                or payload.get("consent_version") != CONSENT_VERSION or region not in REGIONS):
            raise ValueError("기본 검색 지역과 저장 동의를 확인하세요.")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self.accounts.connect()) as db, db:
            db.execute("""
                INSERT INTO region_memory (owner, region, consent_version, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(owner) DO UPDATE SET region = excluded.region,
                    consent_version = excluded.consent_version, updated_at = excluded.updated_at
            """, (owner, region, CONSENT_VERSION, now))
        return {"region": region, "updated_at": now}

    def forget(self, owner):
        with closing(self.accounts.connect()) as db, db:
            db.execute("DELETE FROM region_memory WHERE owner = ?", (owner,))
        return {"region": None}
