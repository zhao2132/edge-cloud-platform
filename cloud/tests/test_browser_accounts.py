from datetime import timedelta
from uuid import uuid4

import pytest

import account_admin
from app import browser_accounts as accounts
from app.access import Grant, token_digest
from app.database import connect, initialize


PASSWORD = "local account test password"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "cloud.sqlite3"
    initialize(path)
    accounts.initialize_accounts(path)
    return path


@pytest.fixture
def node(db):
    node_id = str(uuid4())
    with connect(db) as connection:
        connection.execute("""INSERT INTO nodes(node_id, name, token_hash, created_at)
            VALUES (?, 'local test node', 'test hash', ?)""", (node_id, accounts.utc_now().isoformat()))
    return node_id


def test_login_and_restore_keep_secrets_out_of_storage_and_repr(db):
    accounts.set_account(db, "Alice", PASSWORD, "admin")
    first = accounts.login(db, "ALICE", PASSWORD)
    second = accounts.login(db, "alice", PASSWORD)
    assert first and second and first.token != second.token
    assert first.principal.role == "admin" and first.username == "alice"
    accounts.initialize_accounts(db)
    assert accounts.lookup_session(db, first.token) == first
    assert accounts.check_csrf(first, first.csrf_token)
    for invalid in (None, first.token, second.csrf_token, "你好"):
        assert not accounts.check_csrf(first, invalid)
    with connect(db) as connection:
        row = connection.execute("SELECT * FROM browser_accounts").fetchone()
        hashes = [item[0] for item in connection.execute("SELECT token_hash FROM browser_sessions")]
    assert len(row["password_salt"]) == 16 and len(row["password_hash"]) == 32
    assert PASSWORD.encode() not in row["password_hash"]
    assert set(hashes) == {token_digest(first.token), token_digest(second.token)}
    assert first.csrf_token not in repr(first) and first.token not in repr(first)
    accounts.revoke_session(db, first.token)
    accounts.revoke_session(db, first.token)
    assert accounts.lookup_session(db, first.token) is None
    assert accounts.lookup_session(db, second.token) == second


def test_wrong_password_unknown_user_and_malformed_credentials(db):
    accounts.set_account(db, "local-admin", PASSWORD, "admin")
    assert accounts.login(db, "local-admin", "incorrect password") is None
    assert accounts.login(db, "missing", PASSWORD) is None
    assert accounts.login(db, "invalid user", PASSWORD) is None
    assert accounts.login(db, "local-admin", chr(0xd800) * 16) is None
    assert accounts.lookup_session(db, "?" * 43) is None
    with connect(db) as connection:
        assert connection.execute("SELECT count(*) FROM browser_sessions").fetchone()[0] == 0


def test_expiry_at_exact_boundary_and_cleanup_on_next_login(db, monkeypatch):
    now = accounts.utc_now()
    monkeypatch.setattr(accounts, "utc_now", lambda: now)
    accounts.set_account(db, "alice", PASSWORD, "admin")
    session = accounts.login(db, "alice", PASSWORD)
    assert session.expires_at == now + timedelta(seconds=accounts.SESSION_SECONDS)
    now = session.expires_at - timedelta(microseconds=1)
    assert accounts.lookup_session(db, session.token) == session
    now = session.expires_at
    assert accounts.lookup_session(db, session.token) is None
    assert accounts.login(db, "alice", PASSWORD)
    with connect(db) as connection:
        assert connection.execute("SELECT count(*) FROM browser_sessions").fetchone()[0] == 1


def test_password_or_grant_rotation_revokes_sessions_and_reuses_existing_scopes(db, node):
    accounts.set_account(db, "operator", PASSWORD, "operator", [
        Grant(node_id=node, collector_id="101", tag_id="1001", can_write=True)])
    old = accounts.login(db, "operator", PASSWORD)
    assert old.principal.permits(node, "101", "1001", write=True)
    assert not old.principal.permits(node, "101", "1002")
    accounts.set_account(db, "Operator", PASSWORD + " new", "viewer", [{"node_id": node}])
    assert accounts.lookup_session(db, old.token) is None
    assert accounts.login(db, "operator", PASSWORD) is None
    viewer = accounts.login(db, "operator", PASSWORD + " new").principal
    assert viewer.role == "viewer" and viewer.permits(node, "101", "1002")
    assert not viewer.permits(node, "101", "1001", write=True)


def test_inflight_login_cannot_create_session_after_password_reset(db, monkeypatch):
    accounts.set_account(db, "alice", PASSWORD, "admin")
    hash_password = accounts._password_hash

    def rotate_after_authenticating(password, salt):
        result = hash_password(password, salt)
        monkeypatch.setattr(accounts, "_password_hash", hash_password)
        accounts.set_account(db, "alice", PASSWORD + " new", "admin")
        return result

    monkeypatch.setattr(accounts, "_password_hash", rotate_after_authenticating)
    assert accounts.login(db, "alice", PASSWORD) is None
    assert accounts.login(db, "alice", PASSWORD + " new")


def test_invalid_replacement_preserves_account_and_sessions(db, node):
    accounts.set_account(db, "original", PASSWORD, "admin")
    original = accounts.login(db, "original", PASSWORD)
    for role, grants in [("admin", [{"node_id": node}]), ("viewer", []), ("operator", []),
                         ("viewer", [{"node_id": node, "can_write": True}]),
                         ("viewer", [{"node_id": node}, {"node_id": node}]),
                         ("operator", [{"node_id": str(uuid4())}])]:
        with pytest.raises(ValueError):
            accounts.set_account(db, "original", PASSWORD, role, grants)
    assert accounts.lookup_session(db, original.token) == original


def test_cli_provision_and_password_confirmation(tmp_path, monkeypatch, capsys):
    path = tmp_path / "cloud.sqlite3"
    monkeypatch.setenv("CLOUD_DB_PATH", str(path))
    monkeypatch.setenv("CLOUD_ADMIN_TOKEN", "t" * 32)
    answers = iter([PASSWORD, PASSWORD + " mismatch", PASSWORD, PASSWORD])
    monkeypatch.setattr(account_admin, "getpass", lambda prompt: next(answers))
    with pytest.raises(SystemExit):
        account_admin.main(["alice", "--role", "admin"])
    assert not path.exists()
    account_admin.main(["alice", "--role", "admin"])
    assert accounts.login(path, "alice", PASSWORD).principal.role == "admin"
    captured = capsys.readouterr()
    assert PASSWORD not in captured.out and PASSWORD not in captured.err
