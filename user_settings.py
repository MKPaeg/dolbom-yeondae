"""Owner-scoped encrypted settings and optional care profiles."""

from contextlib import closing
import json
from pathlib import Path
import re
from secrets import token_hex
from tempfile import NamedTemporaryFile

from email_auth import normalize_email


CARE_CONSENT = "care-profile-v1"


class UserSettings:
    def __init__(self, accounts):
        self.accounts = accounts
        self.key_path = accounts.path.with_suffix(".care-profile.key")
        with closing(accounts.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS user_settings (
                    owner TEXT PRIMARY KEY REFERENCES account(name) ON DELETE CASCADE,
                    data BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS care_profile (
                    owner TEXT NOT NULL REFERENCES account(name) ON DELETE CASCADE,
                    id TEXT NOT NULL,
                    data BLOB NOT NULL,
                    PRIMARY KEY (owner, id)
                );
                CREATE TABLE IF NOT EXISTS care_profile_default (
                    owner TEXT PRIMARY KEY,
                    id TEXT NOT NULL,
                    FOREIGN KEY (owner, id) REFERENCES care_profile(owner, id) ON DELETE CASCADE
                );
            """)

    def cipher(self, create=False):
        try:
            from cryptography.fernet import Fernet
        except ImportError as exc:
            raise ValueError("개인 설정 암호화 모듈이 설치되어 있지 않습니다.") from exc
        if create and not self.key_path.exists():
            with closing(self.accounts.connect()) as db:
                existing, = db.execute(
                    "SELECT EXISTS(SELECT 1 FROM user_settings) OR EXISTS(SELECT 1 FROM care_profile)"
                ).fetchone()
            if existing and not self.key_path.exists():
                raise OSError("기존 개인 설정을 열려면 암호화 키를 복구해야 합니다.")
            with NamedTemporaryFile(dir=self.key_path.parent) as staging:
                staging.write(Fernet.generate_key())
                staging.flush()
                try:
                    self.key_path.hardlink_to(Path(staging.name))
                except FileExistsError:
                    pass
        return Fernet(self.key_path.read_bytes())

    def encrypt(self, data):
        return self.cipher(create=True).encrypt(json.dumps(data, ensure_ascii=False).encode())

    def decrypt(self, token):
        from cryptography.fernet import InvalidToken
        try:
            return json.loads(self.cipher().decrypt(token))
        except (InvalidToken, ValueError) as exc:
            raise OSError("개인 설정을 복호화할 수 없습니다.") from exc

    def preferences(self, owner, payload=None):
        if payload is not None:
            residence = payload.get("residence")
            emails, telegram = payload.get("emails"), payload.get("telegram")
            if (not isinstance(residence, str) or len(residence.strip()) > 100
                    or any(not isinstance(items, list) or len(items) > 10 for items in (emails, telegram))
                    or any(not isinstance(item, str) or not re.fullmatch(r"@\w{5,32}|-?\d{1,20}", item, re.ASCII)
                           for item in telegram)):
                raise ValueError("거주지역과 이메일·텔레그램 수신처를 확인하세요.")
            settings = {"residence": residence.strip(), "emails": list(dict.fromkeys(map(normalize_email, emails))),
                        "telegram": list(dict.fromkeys(telegram))}
            with closing(self.accounts.connect()) as db, db:
                db.execute("""
                    INSERT INTO user_settings VALUES (?, ?)
                    ON CONFLICT(owner) DO UPDATE SET data = excluded.data
                """, (owner, self.encrypt(settings)))
            return settings
        with closing(self.accounts.connect()) as db:
            row = db.execute("SELECT data FROM user_settings WHERE owner = ?", (owner,)).fetchone()
        return self.decrypt(row[0]) if row else {"residence": "", "emails": [], "telegram": []}

    def profiles(self, owner, *, brief=False):
        with closing(self.accounts.connect()) as db:
            rows = db.execute("""
                SELECT p.id, p.data FROM care_profile p
                LEFT JOIN care_profile_default d ON p.owner = d.owner AND p.id = d.id
                WHERE p.owner = ? ORDER BY d.id IS NULL, p.rowid
            """, (owner,)).fetchall()
        profiles = [{"id": key, **self.decrypt(data)} for key, data in rows]
        return [{"id": item["id"], "name": item["name"]} for item in profiles] if brief else profiles

    def profile(self, owner, key=None):
        with closing(self.accounts.connect()) as db:
            row = db.execute("""
                SELECT p.data FROM care_profile p
                LEFT JOIN care_profile_default d ON p.owner = d.owner AND p.id = d.id
                WHERE p.owner = ? AND (? IS NULL OR p.id = ?)
                ORDER BY d.id IS NULL, p.rowid LIMIT 1
            """, (owner, key, key)).fetchone()
        return self.decrypt(row[0]) if row else None

    def set_default_profile(self, owner, key):
        with closing(self.accounts.connect()) as db, db:
            return db.execute("""
                INSERT INTO care_profile_default (owner, id)
                SELECT owner, id FROM care_profile WHERE owner = ? AND id = ?
                ON CONFLICT(owner) DO UPDATE SET id = excluded.id
            """, (owner, key)).rowcount == 1

    def save_profile(self, owner, payload, key=None):
        fields = {"name": 60, "diagnosis": 150, "residence": 100}
        profile = {field: payload.get(field, "") for field in fields}
        age, sex = payload.get("age"), payload.get("sex", "")
        if (payload.get("consent_version") != CARE_CONSENT
                or any(not isinstance(profile[field], str) or len(profile[field].strip()) > limit
                       for field, limit in fields.items())
                or not profile["name"].strip()
                or (age is not None and (type(age) is not int or not 0 <= age <= 130))
                or sex not in ("", "female", "male", "other")):
            raise ValueError("돌봄 대상자의 별칭, 나이, 성별과 건강정보 저장 동의를 확인하세요.")
        profile = {field: value.strip() for field, value in profile.items()} | {"age": age, "sex": sex}
        with closing(self.accounts.connect()) as db, db:
            encrypted = self.encrypt(profile)
            if key is None:
                key = token_hex(16)
                db.execute("INSERT INTO care_profile VALUES (?, ?, ?)", (owner, key, encrypted))
            elif not db.execute("UPDATE care_profile SET data = ? WHERE owner = ? AND id = ?",
                                (encrypted, owner, key)).rowcount:
                return None
        return {"id": key, **profile}

    def delete_profile(self, owner, key):
        with closing(self.accounts.connect()) as db, db:
            return db.execute("DELETE FROM care_profile WHERE owner = ? AND id = ?", (owner, key)).rowcount == 1
