"""Account-owned search results saved by automatic consent or individual action."""

from contextlib import closing
from datetime import date, datetime, time, timezone
import hmac
import json
from secrets import token_bytes, token_hex
import sqlite3
import unicodedata
from zoneinfo import ZoneInfo


CONSENT_VERSION = "search-history-v1"
PAGE_SIZE = 20
HISTORY_ZONE = ZoneInfo("Asia/Seoul")


def history_date(value):
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("검색 날짜는 YYYY-MM-DD 형식으로 입력하세요.") from exc
    if parsed.isoformat() != value:
        raise ValueError("검색 날짜는 YYYY-MM-DD 형식으로 입력하세요.")
    return parsed


def fold_text(value):
    return unicodedata.normalize("NFC", value).casefold()


class SearchHistory:
    def __init__(self, accounts):
        self.accounts = accounts
        self.snapshot_key = token_bytes(32)
        with closing(accounts.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS search_history_consent (
                    owner TEXT PRIMARY KEY REFERENCES account(name) ON DELETE CASCADE,
                    version TEXT NOT NULL,
                    grant_id TEXT NOT NULL,
                    granted_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS search_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner TEXT NOT NULL REFERENCES account(name) ON DELETE CASCADE,
                    question TEXT NOT NULL,
                    region TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result TEXT NOT NULL,
                    searched_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS search_history_owner_id ON search_history(owner, id DESC);
            """)

    def grant(self, owner):
        with closing(self.accounts.connect()) as db:
            row = db.execute("""
                SELECT grant_id FROM search_history_consent WHERE owner = ? AND version = ?
            """, (owner, CONSENT_VERSION)).fetchone()
        return row[0] if row else None

    def set_enabled(self, owner, payload):
        enabled = payload.get("enabled")
        if (set(payload) != {"enabled", "consent_version"} or type(enabled) is not bool
                or payload["consent_version"] != CONSENT_VERSION):
            raise ValueError("검색 기록 저장 설정을 확인하세요.")
        with closing(self.accounts.connect()) as db, db:
            if enabled:
                db.execute("""
                    INSERT INTO search_history_consent VALUES (?, ?, ?, ?)
                    ON CONFLICT(owner) DO UPDATE SET version = excluded.version,
                        grant_id = excluded.grant_id, granted_at = excluded.granted_at
                    WHERE search_history_consent.version != excluded.version
                """, (owner, CONSENT_VERSION, token_hex(16), datetime.now(timezone.utc).isoformat()))
            else:
                db.execute("DELETE FROM search_history_consent WHERE owner = ?", (owner,))
                db.execute("DELETE FROM search_history WHERE owner = ?", (owner,))
        return {"enabled": enabled}

    def record(self, owner, grant, question, result):
        with closing(self.accounts.connect()) as db, db:
            cursor = db.execute("""
                INSERT INTO search_history (owner, question, region, status, result, searched_at)
                SELECT owner, ?, ?, ?, ?, ? FROM search_history_consent
                WHERE owner = ? AND version = ? AND grant_id = ?
            """, (question, result["region"], result["status"], json.dumps(result, ensure_ascii=False),
                  datetime.now(timezone.utc).isoformat(), owner, CONSENT_VERSION, grant))
            return cursor.rowcount == 1

    def snapshot(self, owner, question, result):
        body = json.dumps({
            "question": question,
            "result": result,
            "searched_at": datetime.now(timezone.utc).isoformat(),
        }, ensure_ascii=False)
        return {"body": body, "proof": self._proof(owner, body)}

    def _proof(self, owner, body):
        return hmac.digest(self.snapshot_key, owner.encode() + b"\0" + body.encode(), "sha256").hex()

    def save_snapshot(self, owner, payload):
        body, proof = payload.get("body"), payload.get("proof")
        if (payload.get("consent_version") != CONSENT_VERSION or not isinstance(body, str)
                or not isinstance(proof, str) or len(proof) != 64 or not proof.isascii()
                or not hmac.compare_digest(self._proof(owner, body), proof)):
            return False
        snapshot = json.loads(body)
        searched_at = snapshot["searched_at"]
        age = datetime.now(timezone.utc) - datetime.fromisoformat(searched_at)
        if not 0 <= age.total_seconds() <= 1800:
            return False
        result = snapshot["result"]
        with closing(self.accounts.connect()) as db, db:
            db.execute("""
                INSERT INTO search_history (owner, question, region, status, result, searched_at)
                SELECT ?, ?, ?, ?, ?, ?
                WHERE NOT EXISTS (SELECT 1 FROM search_history WHERE owner = ? AND searched_at = ?)
            """, (owner, snapshot["question"], result["region"], result["status"],
                  json.dumps(result, ensure_ascii=False), searched_at, owner, searched_at))
        return True

    def list(self, owner, before=None, *, query="", start_date=None, end_date=None):
        query = fold_text(query.strip())
        if len(query) > 500:
            raise ValueError("검색어는 500자 이내로 입력하세요.")
        start = history_date(start_date) if start_date else None
        end = history_date(end_date) if end_date else None
        if start and end and start > end:
            raise ValueError("시작일은 종료일 이전이거나 같아야 합니다.")
        try:
            lower = datetime.combine(start, time.min, HISTORY_ZONE).astimezone(timezone.utc).isoformat() if start else None
            upper = datetime.combine(end, time.max, HISTORY_ZONE).astimezone(timezone.utc).isoformat() if end else None
        except OverflowError as exc:
            raise ValueError("검색 날짜가 지원 범위를 벗어났습니다.") from exc
        with closing(self.accounts.connect()) as db:
            db.row_factory = sqlite3.Row
            db.create_function("fold_text", 1, fold_text, deterministic=True)
            items = db.execute("""
                SELECT id, question, region, status, searched_at FROM search_history
                WHERE owner = ? AND (? IS NULL OR id < ?)
                    AND (? IS NULL OR searched_at >= ?)
                    AND (? IS NULL OR searched_at <= ?)
                    AND (? = '' OR instr(fold_text(question), ?) > 0)
                ORDER BY id DESC LIMIT ?
            """, (owner, before, before, lower, lower, upper, upper, query, query, PAGE_SIZE + 1)).fetchall()
        return {"items": [dict(row) for row in items[:PAGE_SIZE]],
                "next_before": items[PAGE_SIZE - 1]["id"] if len(items) > PAGE_SIZE else None}

    def get(self, owner, entry_id):
        with closing(self.accounts.connect()) as db:
            row = db.execute("""
                SELECT question, result, searched_at FROM search_history WHERE owner = ? AND id = ?
            """, (owner, entry_id)).fetchone()
        return {"id": entry_id, "question": row[0], "result": json.loads(row[1]), "searched_at": row[2]} if row else None

    def recent_topics(self, owner):
        with closing(self.accounts.connect()) as db:
            db.row_factory = sqlite3.Row
            return db.execute("""
                SELECT question, json_extract(result, '$.answer[0].citation.title') AS title,
                       json_extract(result, '$.answer[0].citation.region') AS scope,
                       json_array_length(result, '$.answer') > 1 AS ambiguous
                FROM search_history WHERE owner = ?
                ORDER BY searched_at DESC, id DESC LIMIT 20
            """, (owner,)).fetchall()

    def delete(self, owner, entry_id):
        with closing(self.accounts.connect()) as db, db:
            cursor = db.execute("DELETE FROM search_history WHERE owner = ? AND id = ?", (owner, entry_id))
            return cursor.rowcount == 1
