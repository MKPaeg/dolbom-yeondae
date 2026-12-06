"""Index reviewed welfare evidence and answer questions with cited passages."""

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import date
from difflib import SequenceMatcher
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import struct
import sys
from tempfile import TemporaryDirectory
import unicodedata
from urllib.parse import urlsplit


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE model (name TEXT PRIMARY KEY);
CREATE TABLE passage (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, agency TEXT NOT NULL,
    kind TEXT NOT NULL, url TEXT NOT NULL, locator TEXT NOT NULL,
    region TEXT NOT NULL, checked_on TEXT NOT NULL,
    valid_from TEXT, valid_to TEXT, body TEXT NOT NULL,
    embedding BLOB
);
CREATE VIRTUAL TABLE keyword USING fts5(
    id UNINDEXED, title, body, tokenize='trigram'
);
CREATE TABLE relation (
    source TEXT REFERENCES passage(id), target TEXT REFERENCES passage(id),
    kind TEXT NOT NULL, evidence TEXT NOT NULL,
    PRIMARY KEY (source, target, kind),
    CHECK (source <> target)
);
CREATE INDEX relation_target_idx ON relation(target);
"""
REGIONS = ("national", "gwangmyeong", "gongju")
LOCAL_REGION_NAMES = {"gwangmyeong": "광명시", "gongju": "공주시"}
KINDS = ("law", "policy", "faq", "interpretation", "facility")
RELATIONS = ("legal_basis", "application", "explains", "local_implementation")
OCCUPATIONAL_PENSION = re.compile(r"(공무원|군인|사학|별정우체국)(?:의)?(?:유족)?연금")
DISEASE_NAMES = json.loads((Path(__file__).parent / "data/disease-aliases.json").read_text(encoding="utf-8"))


def _name_key(text):
    return re.sub(r"[\s\-‐‑–—]+", "", text.casefold()).replace("’", "'")


_ALIASES = {_name_key(name): official for official, aliases in DISEASE_NAMES.items()
            for name in (official, *aliases)}
# Prefer the whole name over a shorter overlapping alias. English abbreviations
# must be complete words, but Korean case particles may immediately follow.
_NAME_SEPARATOR = r"[\s\-‐‑–—]*"
_NAME_PATTERNS = sorted(
    {_NAME_SEPARATOR.join(re.escape(word).replace("’", "['’]") for word in name.split())
     for official, aliases in DISEASE_NAMES.items() for name in (official, *aliases)},
    key=len, reverse=True,
)
_DISEASE_NAME = re.compile(r"(?<![a-zA-Z0-9가-힣])(?:" + "|".join(_NAME_PATTERNS) + r")(?![a-zA-Z0-9])", re.I)
_ELIGIBILITY_FOLLOWUP = re.compile(
    r"(?:(?:그럼|그러면|혹시)\s*)?(?P<name>.+?)(?:은|는|도|이|가)?\s*"
    r"(?:해당(?:하지\s*않|되|하|돼)|포함(?:되|하|돼)|대상(?:이|인|일|인가))[가-힣\s]*[?.!？]*"
)


def normalize_disease_names(text):
    return _DISEASE_NAME.sub(lambda m: _ALIASES[_name_key(m[0])], unicodedata.normalize("NFC", text))


def disease_followup_subject(question):
    """Recognize a named disease in a short 'does this qualify too?' question."""
    text = normalize_disease_names(question).strip()
    bare = re.sub(r"(?:은|는|도)?[?？]?$", "", text)
    if bare in DISEASE_NAMES:
        return bare
    match = _ELIGIBILITY_FOLLOWUP.fullmatch(text)
    if not match:
        return None
    subject = match["name"].strip()
    if subject in DISEASE_NAMES or subject.endswith("증후군"):
        return subject
    return None


def _nearby_syndrome(subject):
    # Compare the distinctive part of each name, not the shared '증후군' suffix.
    stem = _name_key(subject).removesuffix("증후군")
    if len(stem) < 3:
        return None
    candidates = {official for alias, official in _ALIASES.items() if alias.endswith("증후군")
                  and SequenceMatcher(None, stem, alias.removesuffix("증후군")).ratio() >= 0.80}
    return next(iter(candidates)) if len(candidates) == 1 else None
PASSAGE_FIELDS = ("id", "title", "agency", "kind", "url", "locator", "region",
                  "checked_on", "valid_from", "valid_to", "body")


class SemanticModels:
    name = "BAAI/bge-m3"
    reranker_name = "BAAI/bge-reranker-v2-m3"

    def __init__(self):
        try:
            from sentence_transformers import CrossEncoder, SentenceTransformer
            from torch.nn import Sigmoid
        except ImportError as exc:
            raise ValueError("의미 검색에는 requirements-rag.txt 설치가 필요합니다.") from exc
        self.encoder = SentenceTransformer(self.name)
        self.cross_encoder = CrossEncoder
        self.activation = Sigmoid()
        self.ranker = None

    def embed(self, texts):
        return self.encoder.encode(texts, normalize_embeddings=True, show_progress_bar=False)

    def rerank(self, question, texts):
        if self.ranker is None:
            self.ranker = self.cross_encoder(self.reranker_name, max_length=1024)
        return self.ranker.predict(
            [(question, body) for body in texts], activation_fn=self.activation,
            show_progress_bar=False,
        )


def iso_date(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"날짜는 YYYY-MM-DD 형식이어야 합니다: {value}")
    return value


def validate_passage(entry):
    row = {key: entry.get(key) for key in PASSAGE_FIELDS}
    required = set(PASSAGE_FIELDS) - {"valid_from", "valid_to"}
    if any(not isinstance(row[key], str) or not row[key].strip() for key in required):
        raise ValueError("검토 완료 자료에 필수 텍스트 필드가 비어 있습니다.")
    if row["region"] not in REGIONS or row["kind"] not in KINDS:
        raise ValueError("지원하지 않는 지역 또는 자료 유형입니다.")
    url = urlsplit(row["url"])
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("공식 HTTPS 출처 URL을 입력하세요.")
    for key in ("checked_on", "valid_from", "valid_to"):
        if row[key] is not None:
            if not isinstance(row[key], str):
                raise ValueError("날짜는 YYYY-MM-DD 형식이어야 합니다.")
            iso_date(row[key])
    if row["valid_from"] and row["valid_to"] and row["valid_from"] > row["valid_to"]:
        raise ValueError("적용 시작일은 종료일 이후일 수 없습니다.")
    return row


def load_corpus(path):
    corpus = json.loads(path.read_text(encoding="utf-8"))
    passages = [validate_passage(entry) for entry in corpus["passages"] if entry.get("reviewed") is True]
    if not passages:
        raise ValueError("검토 완료 자료가 없습니다.")
    ids = {row["id"] for row in passages}
    relations = []
    for edge in corpus.get("relations", []):
        if edge["source"] not in ids or edge["target"] not in ids:
            raise ValueError("관계 양쪽에 검토 완료 자료 ID가 필요합니다.")
        if edge["kind"] not in RELATIONS or not edge["evidence"].strip():
            raise ValueError("허용된 관계 유형과 원문 근거 위치가 필요합니다.")
        relations.append(tuple(edge[key] for key in ("source", "target", "kind", "evidence")))
    return passages, relations


def passage_text(row):
    return f"{row['title']}\n{row['body']}"


def insert_passages(db, passages, models):
    vectors = {}
    if models:
        for offset in range(0, len(passages), 32):
            batch = passages[offset:offset + 32]
            for row, vector in zip(batch, models.embed([passage_text(p) for p in batch]), strict=True):
                vectors[row["id"]] = struct.pack(f"<{len(vector)}f", *vector)
    db.executemany(
        "INSERT INTO passage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [tuple(row[key] for key in PASSAGE_FIELDS) + (vectors.get(row["id"]),) for row in passages],
    )
    db.executemany("INSERT INTO keyword VALUES (?, ?, ?)",
                   [(row["id"], row["title"], row["body"]) for row in passages])


def build_index(source, destination, models=None):
    if destination.exists():
        raise FileExistsError(f"새 DB 경로를 지정하세요: {destination}")
    passages, relations = load_corpus(source)
    with TemporaryDirectory(dir=destination.parent) as tmp:
        staging = Path(tmp) / "index.sqlite3"
        with closing(sqlite3.connect(staging)) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO model VALUES (?)", (models.name if models else "keyword",))
            insert_passages(db, passages, models)
            db.executemany("INSERT INTO relation VALUES (?, ?, ?, ?)", relations)
        destination.hardlink_to(staging)
    return len(passages)


def append_passages(destination, entries, models=None):
    passages = [validate_passage(entry) for entry in entries]
    with closing(sqlite3.connect(destination.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        stored, = db.execute("SELECT name FROM model").fetchone()
        if stored != (models.name if models else "keyword"):
            raise ValueError("색인과 서버의 의미 검색 설정을 맞추세요.")
        db.row_factory = sqlite3.Row
        new = []
        for row in passages:
            existing = db.execute("SELECT * FROM passage WHERE id = ?", (row["id"],)).fetchone()
            if existing is None:
                new.append(row)
            elif any(row[key] != existing[key] for key in PASSAGE_FIELDS):
                raise ValueError("이미 적용된 단락의 내용이 다릅니다. 새 자료 추가는 기존 단락을 교체하지 않습니다.")
        insert_passages(db, new, models)
    return len(new)


def keyword_query(question):
    tokens = re.findall(r"[^\W_]+", unicodedata.normalize("NFC", question), flags=re.UNICODE)
    # Hangul trigrams handle many attached particles. Keep short Hangul
    # terms as a separate literal match below because FTS5 needs 3 characters.
    grams = dict.fromkeys(token[i:i + 3] for token in tokens for i in range(len(token) - 2))
    return " OR ".join(f'"{gram}"' for gram in list(grams)[:96]), {
        token for token in tokens if len(token) == 2 and re.fullmatch(r"[가-힣]+", token)
    }


def reciprocal_rank(*rankings):
    scores = defaultdict(float)
    for ranking in rankings:
        for position, key in enumerate(ranking, 1):
            scores[key] += 1 / (60 + position)
    return sorted(scores, key=lambda key: (-scores[key], key))


def dense_scores(question, rows, models):
    query, = models.embed([question])
    scores = {}
    for key, row in rows.items():
        vector = struct.unpack(f"<{len(query)}f", row["embedding"])
        scores[key] = sum(a * b for a, b in zip(query, vector, strict=True))
    return scores


def asks_for_facility_overview(question):
    compact = re.sub(r"\s+", "", question)
    return (
        re.search(r"장애인(?:을위한)?보호시설", compact) is not None
        and re.search(r"조사|목록|현황|찾아|어디|알려|있나", compact) is not None
        and not re.search(r"이용료|비용|대기|신청|입소|자격|전화|연락처|공석|빈자리|주간|단기|긴급", compact)
    )


def retrieve(db, question, *, region, as_of, models=None, for_model=False):
    stored, = db.execute("SELECT name FROM model").fetchone()
    # The semantic snapshot also contains the same FTS index and can run
    # the keyword baseline without reopening or rebuilding another dataset.
    if models and stored != models.name:
        raise ValueError(f"DB 검색 모드는 {stored}입니다. 같은 모드로 질의하세요.")
    db.row_factory = sqlite3.Row
    rows = {row["id"]: row for row in db.execute(
        """SELECT * FROM passage WHERE region IN ('national', ?)
        AND checked_on <= ? AND (valid_from IS NULL OR valid_from <= ?)
        AND (valid_to IS NULL OR valid_to >= ?)""", (region, as_of, as_of, as_of)
    )}
    main_question, _, profile_context = question.partition("\n참고 조건:")
    followup_subject = disease_followup_subject(main_question)
    subject = followup_subject
    question = normalize_disease_names(question)
    named_diseases = {_ALIASES[_name_key(m[0])] for m in _DISEASE_NAME.finditer(main_question)}
    registration_query = re.search(r"유전(?:학|자)\s*검사|재등록|신규\s*등록|산정특례\s*(?:대상|등록|요건)", main_question)
    if not subject and len(named_diseases) == 1 and registration_query:
        subject, = named_diseases
    if not subject and not named_diseases and registration_query:
        named_syndrome = re.match(r"^([^?\n]{1,60}?증후군)(?:[은는도이가의]|\s)", main_question.strip())
        if named_syndrome:
            subject = named_syndrome[1]
    linked_rows = rows if subject else None
    if subject:
        # Keep the disease's registration criteria as direct evidence. A synonym
        # reference may explain the name via a graph edge, but cannot prove eligibility.
        if subject in DISEASE_NAMES:
            rows = {key: row for key, row in rows.items() if "산정특례" in passage_text(row)
                    and subject in normalize_disease_names(row["title"])}
        else:
            rows = {key: row for key, row in rows.items() if "산정특례" in passage_text(row)
                    and _name_key(row["title"]).startswith(_name_key(subject))}
        if followup_subject:
            question = f"{subject} 산정특례 등록 대상 및 유전자 검사 기준"
            if profile_context:
                question += f"\n참고 조건:{profile_context}"
    # An explicitly named occupational survivor pension has its own eligibility rules.
    compact = re.sub(r"\s+", "", question)
    if "유족연금" in compact:
        schemes = set(OCCUPATIONAL_PENSION.findall(compact))
        if schemes:
            rows = {key: row for key, row in rows.items() if schemes.issubset(
                OCCUPATIONAL_PENSION.findall(re.sub(r"\s+", "", row["agency"] + " " + passage_text(row)))
            )}
    if not rows:
        return [], []
    overview = region in LOCAL_REGION_NAMES and asks_for_facility_overview(question)
    if overview:
        question = f"{LOCAL_REGION_NAMES[region]} 장애인 주간보호시설 및 중증장애인 거주시설 목록"
        rows = {key: row for key, row in rows.items()
                if row["region"] == region and row["kind"] == "facility"}
        if not rows:
            return [], []
    match, short = keyword_query(question)
    keyword = [r["id"] for r in db.execute(
        "SELECT id FROM keyword WHERE keyword MATCH ? ORDER BY bm25(keyword, 0, 3, 1), id",
        (match,),
    ) if r["id"] in rows][:20] if match else []
    short_matches = [key for key in sorted(rows) if key not in keyword
                     and any(token in passage_text(rows[key]) for token in short)][:20]

    dense = dense_scores(question, rows, models) if models else {}
    semantic = [key for key in sorted(dense, key=lambda key: (-dense[key], key))
                if dense[key] >= 0.45][:20]
    ranked = reciprocal_rank(keyword + short_matches, semantic)[:20]
    if models and ranked:
        scores = dict(zip(ranked, models.rerank(
            question, [passage_text(rows[key]) for key in ranked]
        ), strict=True))
        ranked = [key for key in sorted(ranked, key=scores.get, reverse=True)
                  if math.isfinite(scores[key]) and scores[key] >= 0.5]

    display_limit = 3 if overview else 1
    direct = ranked[:6 if for_model else display_limit]
    related = []
    seen = set(direct)
    neighbors = rows if linked_rows is None else linked_rows
    for anchor in direct[:display_limit]:
        for edge in db.execute(
            """SELECT * FROM relation WHERE source = ? OR target = ?
            ORDER BY kind, source, target""", (anchor, anchor)
        ):
            neighbor = edge["target"] if edge["source"] == anchor else edge["source"]
            if neighbor in neighbors and neighbor not in seen:
                related.append((neighbors[neighbor], dict(edge)))
                seen.add(neighbor)
                if len(related) == 2:
                    return [rows[key] for key in direct], related
    return [rows[key] for key in direct], related


def content_revision(row):
    content = json.dumps([row[key] for key in PASSAGE_FIELDS], ensure_ascii=False)
    return hashlib.sha256(content.encode()).hexdigest()


def public_evidence(row):
    citation = {key: row[key] for key in PASSAGE_FIELDS if key != "body"}
    return {"text": row["body"], "citation": citation | {"revision": content_revision(row)}}


def browse_passages(db_path, query, region=None):
    if region is not None and region not in REGIONS or len(query) > 500:
        raise ValueError("자료를 조회할 지역과 검색어를 확인하세요.")
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT * FROM passage WHERE (? IS NULL OR region = ?)
            AND (instr(lower(title), lower(?)) > 0 OR instr(lower(body), lower(?)) > 0)
            ORDER BY checked_on DESC, title, id LIMIT 31
        """, (region, region, query, query)).fetchall()
    return {"passages": [public_evidence(row) for row in rows[:30]], "has_more": len(rows) > 30}


def answer(db_path, question, *, region="national", as_of=None, models=None, selector=None):
    as_of = iso_date(as_of) if as_of else date.today().isoformat()
    question = question.strip()
    if not question or len(question) > 500 or region not in REGIONS:
        raise ValueError("지원 지역과 1~500자 사이의 질문을 입력하세요.")
    searched_regions = [region]
    if region == "national" and asks_for_facility_overview(question):
        named = [key for key, name in LOCAL_REGION_NAMES.items() if name in question]
        if named:
            searched_regions = named
        elif re.search(r"(?:우리|내|저희)\s*(?:지역|동네)", question):
            searched_regions = list(LOCAL_REGION_NAMES)
    direct, related = [], []
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for searched_region in searched_regions:
            found, neighbors = retrieve(db, question, region=searched_region, as_of=as_of, models=models,
                                        for_model=selector is not None)
            direct.extend(found)
            related.extend(neighbors)
    if selector and direct:
        candidates = direct + [row for row, _ in related]
        passages = {row["id"]: row for row in candidates}
        ids = selector(question, candidates)
        if not isinstance(ids, list) or len(ids) > 2 or any(
            not isinstance(key, str) or key not in passages for key in ids
        ):
            raise ValueError("답변 모델이 검증할 수 없는 근거 ID를 반환했습니다.")
        allowed = set(ids)
        direct = [passages[key] for key in dict.fromkeys(ids)]
        related = [(row, edge) for row, edge in related if row["id"] not in allowed
                   and (edge["source"] in allowed or edge["target"] in allowed)]

    message = ("검토된 기관 자료의 요약입니다. 개별 적용 여부는 담당기관에서 확인하세요."
               if direct else "현재 색인된 자료에서 질문에 답할 근거를 찾지 못했습니다.")
    if not direct:
        subject = disease_followup_subject(question)
        if subject and subject not in DISEASE_NAMES:
            nearby = _nearby_syndrome(subject)
            if nearby:
                message += f" ‘{nearby}’을 찾으셨나요? 진단서의 병명과 일치하는지 확인해 주세요."
    return {
        "status": "answered" if direct else "insufficient_evidence",
        "as_of": as_of, "region": region, "searched_regions": searched_regions,
        "mode": "semantic" if models else "keyword",
        "message": message,
        "answer": [public_evidence(row) for row in direct],
        "related_evidence": [public_evidence(row) | {"relation": edge} for row, edge in related],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    index = commands.add_parser("index", help="검토된 자료로 새 DB 생성")
    index.add_argument("source", type=Path)
    index.add_argument("database", type=Path)
    ask = commands.add_parser("ask", help="질문과 출처가 포함된 JSON 답변")
    ask.add_argument("database", type=Path)
    ask.add_argument("question")
    ask.add_argument("--region", choices=REGIONS, default="national")
    ask.add_argument("--as-of", type=iso_date)
    ask.add_argument("--ollama", metavar="MODEL", help="로컬 LLM으로 답변 근거 확인")
    for command in (index, ask):
        command.add_argument("--semantic", action="store_true", help="BGE 다국어 모델 사용")
    args = parser.parse_args()
    try:
        models = SemanticModels() if args.semantic else None
        if args.command == "index":
            result = {"indexed": build_index(args.source, args.database, models)}
        else:
            selector = None
            if args.ollama:
                from functools import partial
                from answer_models import select_with_ollama

                selector = partial(select_with_ollama, args.ollama, region=args.region,
                                   as_of=args.as_of or date.today().isoformat())
            result = answer(args.database, args.question, region=args.region,
                            as_of=args.as_of, models=models, selector=selector)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        parser.exit(2, f"오류: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
