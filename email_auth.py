"""Email challenge storage and SMTP delivery for the local service."""

from contextlib import closing
from email.message import EmailMessage
import hashlib
import hmac
import os
import re
import secrets
import shlex
import smtplib
import sqlite3
import ssl
import time


CODE_TTL = 600
RESEND_DELAY = 60
MAX_CODE_ATTEMPTS = 5
SESSION_TTL = 12 * 60 * 60
TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")


class CodeRateLimit(Exception):
    pass


def normalize_email(value):
    if not isinstance(value, str):
        raise ValueError("이메일 주소를 확인하세요.")
    email = value.strip().lower()
    if len(email) > 254 or not re.fullmatch(
        r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[a-z0-9-]+(?:\.[a-z0-9-]+)+", email
    ):
        raise ValueError("이메일 주소를 확인하세요.")
    return email


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def proof(token, code):
    # The database holds only a hash of the high-entropy challenge token.
    return hmac.digest(token.encode("ascii"), code.encode("ascii"), "sha256")


class AccountStore:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS account (
                    name TEXT PRIMARY KEY, salt BLOB NOT NULL, password BLOB NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'admin'))
                );
                CREATE TABLE IF NOT EXISTS account_email (
                    email TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE REFERENCES account(name)
                );
                CREATE TABLE IF NOT EXISTS email_session (
                    digest TEXT PRIMARY KEY, name TEXT NOT NULL REFERENCES account(name),
                    channel TEXT NOT NULL CHECK (channel IN ('web', 'mobile')),
                    expires INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS email_session_expiry ON email_session(expires);
                CREATE TABLE IF NOT EXISTS login_code (
                    digest TEXT PRIMARY KEY, email TEXT NOT NULL REFERENCES account_email(email),
                    channel TEXT NOT NULL CHECK (channel IN ('web', 'mobile')),
                    proof BLOB NOT NULL, expires INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (email, channel)
                );
                CREATE TABLE IF NOT EXISTS code_request_limit (
                    key TEXT PRIMARY KEY, count INTEGER NOT NULL, started INTEGER NOT NULL
                );
            """)

    def connect(self):
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def create(self, email, role):
        email = normalize_email(email)
        with closing(self.connect()) as db, db:
            # Preserve the old account table for existing role assignments.
            # No password is supplied or accepted for newly created accounts.
            db.execute("INSERT INTO account VALUES (?, ?, ?, ?)",
                       (email, secrets.token_bytes(16), secrets.token_bytes(64), role))
            db.execute("INSERT INTO account_email VALUES (?, ?)", (email, email))

    def bind_email(self, name, email):
        email = normalize_email(email)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM account WHERE name = ?", (name,)).fetchone():
                raise ValueError("연결할 계정을 찾을 수 없습니다.")
            previous = db.execute("SELECT email FROM account_email WHERE name = ?", (name,)).fetchone()
            if previous and previous[0] == email:
                return
            if previous:
                raise ValueError("이미 이메일이 연결된 계정입니다. 기존 연결을 먼저 확인하세요.")
            db.execute("INSERT INTO account_email VALUES (?, ?)", (email, name))

    def new_challenge(self, email, channel, address):
        token = secrets.token_urlsafe(32)
        code = f"{secrets.randbelow(1_000_000):06d}"
        now = int(time.time())
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM code_request_limit WHERE started <= ?", (now - CODE_TTL,))
            db.execute("DELETE FROM login_code WHERE expires <= ?", (now,))
            email_key = "email:" + digest(email)
            address_key = "ip:" + address
            last_email = db.execute("SELECT started FROM code_request_limit WHERE key = ?",
                                    (email_key,)).fetchone()
            from_address = db.execute("SELECT count FROM code_request_limit WHERE key = ?",
                                      (address_key,)).fetchone()
            if (last_email and last_email[0] > now - RESEND_DELAY) or (
                from_address and from_address[0] >= 15
            ):
                raise CodeRateLimit
            db.execute("INSERT OR REPLACE INTO code_request_limit VALUES (?, 1, ?)", (email_key, now))
            db.execute("""
                INSERT INTO code_request_limit VALUES (?, 1, ?)
                ON CONFLICT(key) DO UPDATE SET count = count + 1
            """, (address_key, now))
            known = bool(db.execute("SELECT 1 FROM account_email WHERE email = ?", (email,)).fetchone())
            if known:
                db.execute("DELETE FROM login_code WHERE email = ? AND channel = ?", (email, channel))
                db.execute("""
                    INSERT INTO login_code (digest, email, channel, proof, expires)
                    VALUES (?, ?, ?, ?, ?)
                """, (digest(token), email, channel, proof(token, code), now + CODE_TTL))
        return token, code if known else None

    def discard_challenge(self, token):
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM login_code WHERE digest = ?", (digest(token),))

    def verify(self, challenge, email, code, channel, previous_session=""):
        if not TOKEN_FORMAT.fullmatch(challenge):
            return None
        now = int(time.time())
        key = digest(challenge)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT proof, attempts, name, role FROM login_code
                JOIN account_email USING(email) JOIN account USING(name)
                WHERE digest = ? AND email = ? AND channel = ? AND expires > ?
            """, (key, email, channel, now)).fetchone()
            if not row:
                return None
            expected, attempts, name, role = row
            if not hmac.compare_digest(expected, proof(challenge, code)):
                if attempts + 1 >= MAX_CODE_ATTEMPTS:
                    db.execute("DELETE FROM login_code WHERE digest = ?", (key,))
                else:
                    db.execute("UPDATE login_code SET attempts = attempts + 1 WHERE digest = ?", (key,))
                return None
            db.execute("DELETE FROM login_code WHERE digest = ?", (key,))
            db.execute("DELETE FROM email_session WHERE expires <= ?", (now,))
            if TOKEN_FORMAT.fullmatch(previous_session):
                db.execute("DELETE FROM email_session WHERE digest = ? AND channel = ?",
                           (digest(previous_session), channel))
            session = secrets.token_urlsafe(32)
            db.execute("INSERT INTO email_session VALUES (?, ?, ?, ?)",
                       (digest(session), name, channel, now + SESSION_TTL))
        return {"name": name, "email": email, "role": role}, session

    def identify(self, token, channel):
        if not TOKEN_FORMAT.fullmatch(token):
            return None
        with closing(self.connect()) as db:
            row = db.execute("""
                SELECT account.name, account_email.email, account.role FROM email_session
                JOIN account USING(name) JOIN account_email USING(name)
                WHERE digest = ? AND channel = ? AND expires > ?
            """, (digest(token), channel, int(time.time()))).fetchone()
        return dict(zip(("name", "email", "role"), row)) if row else None

    def revoke(self, token, channel):
        if TOKEN_FORMAT.fullmatch(token):
            with closing(self.connect()) as db, db:
                db.execute("DELETE FROM email_session WHERE digest = ? AND channel = ?",
                           (digest(token), channel))


def read_trading_settings(path, names):
    """Read selected dotenv assignments without executing or importing that file."""
    result = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        key = key.strip()
        if not sep or key not in names:
            continue
        value = value.strip()
        if value.startswith(('"', "'")):
            try:
                parts = shlex.split(value, comments=True)
            except ValueError as exc:
                raise ValueError(f"참조 설정 {key}의 인용부호를 확인하세요.") from exc
            if len(parts) != 1:
                raise ValueError(f"참조 설정 {key}의 형식을 확인하세요.")
            value = parts[0]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        result[key] = value
    return result


def configured_mailer(environ=None, trading_env=None):
    environ = os.environ if environ is None else environ
    names = ("HOST", "FROM_EMAIL", "PORT", "SECURITY", "USE_SSL", "USE_TLS", "USERNAME", "PASSWORD")
    inherited = read_trading_settings(
        trading_env, {prefix + name for prefix in ("TRADING_SMTP_", "SMTP_") for name in names}
    ) if trading_env else {}

    def setting(name, default=""):
        return environ.get("DOLBOM_SMTP_" + name, environ.get("SMTP_" + name,
                           inherited.get("TRADING_SMTP_" + name, inherited.get("SMTP_" + name, default))))

    host = setting("HOST")
    sender = setting("FROM_EMAIL")
    if not host and not sender:
        return None
    if not host or not sender:
        raise ValueError("SMTP 호스트와 발신 이메일을 함께 설정하세요.")
    sender = normalize_email(sender)
    security = setting("SECURITY").lower()
    if not security:
        enabled = {"1", "true", "yes", "on"}
        if setting("USE_SSL", "false").lower() in enabled:
            security = "tls"
        elif setting("USE_TLS", "true").lower() in enabled:
            security = "starttls"
        else:
            security = "local"
    if security not in {"starttls", "tls", "local"}:
        raise ValueError("SMTP 보안 방식은 starttls, tls, local 중 하나여야 합니다.")
    port = int(setting("PORT", "465" if security == "tls" else "587"))
    user = setting("USERNAME")
    password = setting("PASSWORD")
    if not 1 <= port <= 65535 or bool(user) != bool(password):
        raise ValueError("SMTP 포트 또는 로그인 설정을 확인하세요.")
    if security == "local" and (host not in {"127.0.0.1", "localhost", "::1"} or user):
        raise ValueError("평문 SMTP는 로그인 정보가 없는 로컬 테스트 서버에서만 허용됩니다.")

    def send(recipient, code):
        message = EmailMessage()
        message["From"] = sender
        message["To"] = recipient
        message["Subject"] = "돌봄연대 로그인 인증코드"
        message.set_content(f"로그인 인증코드: {code}\n10분 안에 입력하세요. 본인이 요청하지 않았다면 무시하세요.")
        if security == "tls":
            client = smtplib.SMTP_SSL(host, port, timeout=10, context=ssl.create_default_context())
        else:
            client = smtplib.SMTP(host, port, timeout=10)
        with client:
            if security == "starttls":
                client.starttls(context=ssl.create_default_context())
            if user:
                client.login(user, password)
            if client.send_message(message):
                raise smtplib.SMTPException("Recipient rejected")

    return send
