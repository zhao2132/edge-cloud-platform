"""Local browser accounts and revocable server-side sessions / 网页账号与会话。"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets

from app.access import Grant, Principal, Role, token_digest, utc_now
from app.database import connect


SESSION_SECONDS = 8 * 60 * 60
_USERNAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
_TOKEN = re.compile(r"[a-zA-Z0-9_-]{43}")
_DUMMY_SALT = secrets.token_bytes(16)


@dataclass(frozen=True)
class BrowserSession:
    username: str
    principal: Principal
    expires_at: datetime
    token: str = field(repr=False)
    csrf_token: str = field(repr=False)


def initialize_accounts(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS browser_accounts (
            username TEXT PRIMARY KEY,
            role TEXT NOT NULL CHECK(role IN ('admin', 'operator', 'viewer')),
            grants_json TEXT NOT NULL,
            password_salt BLOB NOT NULL,
            password_hash BLOB NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS browser_sessions (
            token_hash TEXT PRIMARY KEY,
            username TEXT NOT NULL REFERENCES browser_accounts(username) ON DELETE CASCADE,
            expires_at TEXT NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS browser_sessions_username ON browser_sessions(username)")
        db.execute("CREATE INDEX IF NOT EXISTS browser_sessions_expiry ON browser_sessions(expires_at)")


def _password_bytes(password: str) -> bytes:
    if not isinstance(password, str) or not 12 <= len(password) <= 256:
        raise ValueError("Password must contain 12 to 256 characters.")
    try:
        return password.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Password must contain valid Unicode characters.") from None


def _password_hash(password: bytes, salt: bytes) -> bytes:
    return hashlib.scrypt(password, salt=salt, n=2**15, r=8, p=3, dklen=32, maxmem=64 * 1024**2)


def set_account(path: Path, username: str, password: str, role: Role, grants=()) -> None:
    """Create or replace an account. Changing its credentials or grants ends all its sessions."""
    if not isinstance(username, str) or not _USERNAME.fullmatch(username):
        raise ValueError("Username must start with a letter or digit and use 1–64 ASCII letters, digits, ., _ or -.")
    username = username.lower()
    encoded = _password_bytes(password)
    if role == "admin":
        if grants:
            raise ValueError("An administrator already has access to all nodes.")
        normalized = []
    else:
        # Apply the same role and grant validation as consumer API keys.
        from app.keys_api import KeyCreate

        normalized = KeyCreate(name=username, role=role, grants=grants).grants
    grants_json = json.dumps([grant.model_dump(mode="json") for grant in normalized])
    salt = secrets.token_bytes(16)
    digest = _password_hash(encoded, salt)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        for node_id in {str(grant.node_id) for grant in normalized}:
            if db.execute("SELECT 1 FROM nodes WHERE node_id = ?", (node_id,)).fetchone() is None:
                raise ValueError(f"Grant node does not exist: {node_id}")
        db.execute("""INSERT INTO browser_accounts(username, role, grants_json, password_salt, password_hash)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT(username) DO UPDATE SET
                role = excluded.role, grants_json = excluded.grants_json,
                password_salt = excluded.password_salt, password_hash = excluded.password_hash""",
            (username, role, grants_json, salt, digest))
        db.execute("DELETE FROM browser_sessions WHERE username = ?", (username,))


def _session(row, raw_token: str, expires_at: datetime) -> BrowserSession:
    # The cookie is HttpOnly. A same-origin client receives only the derived CSRF proof.
    csrf = hmac.digest(raw_token.encode("ascii"), b"browser-session-csrf-v1", "sha256").hex()
    grants = tuple(Grant.model_validate(item) for item in json.loads(row["grants_json"]))
    username = row["username"]
    principal = Principal(role=row["role"], key_id="browser:" + username, grants=grants)
    return BrowserSession(username, principal, expires_at, raw_token, csrf)


def login(path: Path, username: str, password: str) -> BrowserSession | None:
    if not isinstance(username, str) or not _USERNAME.fullmatch(username):
        return None
    try:
        encoded = _password_bytes(password)
    except ValueError:
        return None
    with connect(path) as db:
        row = db.execute("SELECT * FROM browser_accounts WHERE username = ?", (username.lower(),)).fetchone()
    salt = row["password_salt"] if row else _DUMMY_SALT
    expected = row["password_hash"] if row else bytes(32)
    if not hmac.compare_digest(_password_hash(encoded, salt), expected) or row is None:
        return None
    raw_token = secrets.token_urlsafe(32)
    now = utc_now()
    expiry = now + timedelta(seconds=SESSION_SECONDS)
    with connect(path) as db:
        db.execute("DELETE FROM browser_sessions WHERE expires_at <= ?", (now.isoformat(),))
        # A concurrent password or grant change must invalidate an in-flight login too.
        inserted = db.execute("""INSERT INTO browser_sessions(token_hash, username, expires_at)
            SELECT ?, username, ? FROM browser_accounts
            WHERE username = ? AND password_hash = ?""",
            (token_digest(raw_token), expiry.isoformat(), row["username"], expected))
        if not inserted.rowcount:
            return None
    return _session(row, raw_token, expiry)


def lookup_session(path: Path, raw_token: str | None) -> BrowserSession | None:
    if not isinstance(raw_token, str) or not _TOKEN.fullmatch(raw_token):
        return None
    with connect(path) as db:
        return lookup_session_in(db, raw_token)


def lookup_session_in(db, raw_token: str) -> BrowserSession | None:
    """Look up a syntactically valid session token within the caller's transaction."""
    row = db.execute("""SELECT a.username, a.role, a.grants_json, s.expires_at
        FROM browser_sessions AS s JOIN browser_accounts AS a ON s.username = a.username
        WHERE s.token_hash = ? AND s.expires_at > ?""",
        (token_digest(raw_token), utc_now().isoformat())).fetchone()
    if row is None:
        return None
    return _session(row, raw_token, datetime.fromisoformat(row["expires_at"]))


def check_csrf(session: BrowserSession, supplied: str | None) -> bool:
    return (isinstance(supplied, str) and supplied.isascii()
            and hmac.compare_digest(session.csrf_token, supplied))


def revoke_session(path: Path, raw_token: str | None) -> None:
    if isinstance(raw_token, str) and _TOKEN.fullmatch(raw_token):
        with connect(path) as db:
            db.execute("DELETE FROM browser_sessions WHERE token_hash = ?", (token_digest(raw_token),))
