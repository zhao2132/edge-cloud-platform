"""Scoped commands / 授权隔离、密钥失效取消及旧数据库迁移。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.access import authenticate_token, initialize_access, require_principal
from app.config import Settings
from app.database import connect, initialize
from app.main import create_app

ADMIN_TOKEN = "test-command-permission-admin-" + "a" * 32
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}
START = datetime(2026, 11, 14, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    current = {"now": START}
    for module in ("app.access", "app.keys_api", "app.commands_api"):
        monkeypatch.setattr(module + ".utc_now", lambda: current["now"])
    return current


@pytest.fixture
def settings(tmp_path):
    return Settings(admin_token=ADMIN_TOKEN, database_path=tmp_path / "permissions.sqlite3")


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as api:
        yield api


def register(client, name="edge"):
    response = client.post("/api/nodes", headers=ADMIN, json={"name": name})
    assert response.status_code == 201
    node = response.json()
    return node["node_id"], {"Authorization": "Bearer " + node["node_token"]}


@pytest.fixture
def node(client):
    return register(client)


def key(client, node, *, role="operator", write=True, tag="1001", expires_at=None):
    response = client.post("/api/api-keys", headers=ADMIN, json={
        "name": "scoped-consumer", "role": role,
        "grants": [{"node_id": node[0], "collector_id": "101", "tag_id": tag, "can_write": write}],
        "expires_at": expires_at,
    })
    assert response.status_code == 201, response.text
    created = response.json()
    return created, {"Authorization": "Bearer " + created["api_key"]}


def command(**changes):
    body = {"command_id": str(uuid4()), "collector_id": "101", "tag_id": "1001",
            "value": 30.0, "ttl_seconds": 300}
    body.update(changes)
    return body


def route(node, suffix=""):
    return f"/api/nodes/{node[0]}/commands" + suffix


def create(client, node, auth=ADMIN, **changes):
    body = command(**changes)
    response = client.post(route(node), headers=auth, json=body)
    assert response.status_code == 201, response.text
    return body, response.json()


def claim(client, node):
    response = client.post(route(node, "/claim"), headers=node[1], json={})
    assert response.status_code == 200, response.text
    return response.json()["command"]


def detail(client, node, command_id, auth=ADMIN):
    response = client.get(route(node, "/" + command_id), headers=auth)
    assert response.status_code == 200, response.text
    return response.json()


def revoke(client, created):
    response = client.post(f"/api/api-keys/{created['key_id']}/revoke", headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


def test_viewer_can_read_allowed_command_but_cannot_create_even_idempotently(client, node):
    body, existing = create(client, node)
    _, viewer = key(client, node, role="viewer", write=False)
    assert detail(client, node, existing["command_id"], viewer)["status"] == "PENDING"
    assert client.post(route(node), headers=viewer, json=body).status_code == 403
    assert client.post(route(node), headers=viewer, json=command()).status_code == 403


def test_operator_can_only_write_explicitly_granted_point(client, node):
    _, operator = key(client, node)
    assert client.post(route(node), headers=operator, json=command()).status_code == 201
    assert client.post(route(node), headers=operator, json=command(tag_id="1002")).status_code == 403
    other = register(client, "other-edge")
    assert client.post(route(other), headers=operator, json=command()).status_code == 403
    _, readonly_operator = key(client, node, write=False)
    assert client.post(route(node), headers=readonly_operator, json=command()).status_code == 403


def test_list_filters_before_limit_and_detail_checks_exact_resource(client, node):
    _, allowed = create(client, node)
    for _ in range(4):
        _, hidden = create(client, node, tag_id="1002")
    _, viewer = key(client, node, role="viewer", write=False)
    response = client.get(route(node) + "?limit=1", headers=viewer)
    assert response.status_code == 200
    assert [item["command_id"] for item in response.json()] == [allowed["command_id"]]
    assert client.get(route(node, "/" + hidden["command_id"]), headers=viewer).status_code == 403
    other = register(client, "hidden-node")
    assert client.get(route(other), headers=viewer).status_code == 403


def test_operator_cannot_manually_release_unknown(client, node):
    _, operator = key(client, node)
    _, existing = create(client, node, operator)
    assert claim(client, node)["command_id"] == existing["command_id"]
    response = client.post(route(node, f"/{existing['command_id']}/result"), headers=node[1], json={
        "status": "UNKNOWN", "code": "WRITE_OUTCOME_UNKNOWN", "finished_at": START.isoformat()
    })
    assert response.status_code == 200
    released = client.post(route(node, f"/{existing['command_id']}/release"), headers=operator,
                           json={"confirmed_no_execution_in_progress": True, "note": "not an admin"})
    assert released.status_code == 403


def test_revoke_atomically_cancels_only_its_own_pending_commands(client, node, settings):
    first, first_auth = key(client, node)
    _, second_auth = key(client, node)
    _, cancelled = create(client, node, first_auth)
    _, unrelated = create(client, node, second_auth, tag_id="1001")
    _, administrator = create(client, node, ADMIN, tag_id="1002")
    revoke(client, first)
    # Read the DB directly: cancellation must already be committed by revoke,
    # without relying on a later list/detail/claim call to refresh it.
    with connect(settings.database_path) as db:
        rows = {row["command_id"]: dict(row) for row in db.execute("SELECT * FROM commands")}
    assert rows[cancelled["command_id"]]["status"] == "CANCELLED"
    assert rows[cancelled["command_id"]]["cancellation_reason"] == "KEY_REVOKED"
    assert rows[unrelated["command_id"]]["status"] == "PENDING"
    assert rows[administrator["command_id"]]["status"] == "PENDING"
    assert rows[administrator["command_id"]]["created_by_key_id"] is None
    assert rows[cancelled["command_id"]]["created_by_key_id"] == first["key_id"]
    visible = detail(client, node, cancelled["command_id"])
    assert "created_by_key_id" not in visible
    assert claim(client, node)["command_id"] == unrelated["command_id"]


@pytest.mark.parametrize("refresh", ["claim", "list", "detail"])
def test_expired_key_cancels_pending_on_claim_or_query(client, node, clock, refresh):
    created, auth = key(client, node, expires_at=(START + timedelta(seconds=10)).isoformat())
    _, existing = create(client, node, auth)
    clock["now"] += timedelta(seconds=10)
    if refresh == "claim":
        assert claim(client, node) is None
    elif refresh == "list":
        assert client.get(route(node), headers=ADMIN).json()[0]["status"] == "CANCELLED"
    else:
        assert detail(client, node, existing["command_id"])["status"] == "CANCELLED"
    stored = detail(client, node, existing["command_id"])
    assert stored["cancellation_reason"] == "KEY_EXPIRED"
    assert stored["claimed_at"] is None and stored["result"] is None
    assert client.post(route(node), headers=auth, json=command()).status_code == 401


@pytest.mark.parametrize("invalidate", ["revoke", "expire"])
def test_invalidating_creator_does_not_cancel_claimed_or_prevent_result(client, node, clock, invalidate):
    created, auth = key(client, node, expires_at=(START + timedelta(seconds=10)).isoformat())
    _, existing = create(client, node, auth)
    assert claim(client, node)["command_id"] == existing["command_id"]
    if invalidate == "revoke":
        revoke(client, created)
    else:
        clock["now"] += timedelta(seconds=10)
    assert detail(client, node, existing["command_id"])["status"] == "CLAIMED"
    response = client.post(route(node, f"/{existing['command_id']}/result"), headers=node[1], json={
        "status": "SUCCEEDED", "code": "READBACK_MATCHED", "observed_value": 30.0,
        "finished_at": clock["now"].isoformat(),
    })
    assert response.status_code == 200
    assert response.json()["status"] == "SUCCEEDED"
    assert "cancellation_reason" not in response.json()


def test_revoke_preserves_unknown_and_its_target_block(client, node, clock):
    created, auth = key(client, node)
    _, existing = create(client, node, auth)
    claim(client, node)
    clock["now"] += timedelta(seconds=61)
    assert detail(client, node, existing["command_id"])["status"] == "UNKNOWN"
    revoke(client, created)
    _, queued = create(client, node)
    assert claim(client, node) is None
    assert detail(client, node, existing["command_id"])["status"] == "UNKNOWN"
    assert detail(client, node, queued["command_id"])["status"] == "PENDING"


def test_new_key_retry_of_cancelled_id_never_revives_old_command(client, node):
    old, old_auth = key(client, node)
    body, existing = create(client, node, old_auth)
    revoke(client, old)
    _, new_auth = key(client, node)
    replay = client.post(route(node), headers=new_auth, json=body)
    assert replay.status_code == 200
    assert replay.json()["status"] == "CANCELLED"
    assert replay.json()["expires_at"] == existing["expires_at"]
    assert claim(client, node) is None
    response = client.post(route(node, f"/{existing['command_id']}/result"), headers=node[1], json={
        "status": "SUCCEEDED", "code": "READBACK_MATCHED", "observed_value": 30.0,
        "finished_at": START.isoformat(),
    })
    assert response.status_code == 409


@pytest.mark.parametrize("invalidate", ["revoke", "expire"])
def test_create_rechecks_key_inside_transaction_after_dependency_auth(client, node, settings, clock, invalidate):
    created, auth = key(client, node, expires_at=(START + timedelta(seconds=10)).isoformat())
    cached = authenticate_token(settings, created["api_key"])
    if invalidate == "revoke":
        revoke(client, created)
    else:
        clock["now"] += timedelta(seconds=10)
    client.app.dependency_overrides[require_principal] = lambda: cached
    try:
        assert client.post(route(node), headers=auth, json=command()).status_code == 401
    finally:
        client.app.dependency_overrides.clear()
    assert client.get(route(node), headers=ADMIN).json() == []


def test_concurrent_revoke_and_claim_have_one_atomic_outcome(client, node):
    created, auth = key(client, node)
    _, existing = create(client, node, auth)
    barrier = Barrier(2)

    def claim_at_barrier():
        barrier.wait()
        return claim(client, node)

    def revoke_at_barrier():
        barrier.wait()
        return revoke(client, created)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed_future = pool.submit(claim_at_barrier)
        revoked_future = pool.submit(revoke_at_barrier)
        claimed = claimed_future.result(timeout=10)
        revoked_future.result(timeout=10)
    state = detail(client, node, existing["command_id"])
    if claimed is None:
        assert state["status"] == "CANCELLED" and state["claimed_at"] is None
    else:
        assert state["status"] == "CLAIMED" and "cancellation_reason" not in state


def test_legacy_command_replies_preserve_required_nulls_without_new_fields(client, node):
    _, existing = create(client, node, ADMIN)
    assert 'cancellation_reason' not in existing
    assert existing['claimed_at'] is None and existing['result'] is None
    claimed = claim(client, node)
    assert 'cancellation_reason' not in claimed and 'created_by_key_id' not in claimed
    assert claimed['command_id'] == existing['command_id']
    assert claimed['released_at'] is None and claimed['release_note'] is None


OLD_COMMAND_SCHEMA = """CREATE TABLE commands (
    command_id TEXT PRIMARY KEY, node_id TEXT NOT NULL REFERENCES nodes(node_id),
    collector_id TEXT NOT NULL, tag_id TEXT NOT NULL, request_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('PENDING','CLAIMED','SUCCEEDED','FAILED','UNKNOWN','EXPIRED')),
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL, claimed_at TEXT, result_due_at TEXT,
    result_json TEXT, result_received_at TEXT, released_at TEXT, release_note TEXT
)"""


def legacy_database(path):
    node_id = str(uuid4())
    with connect(path) as db:
        db.execute("CREATE TABLE nodes(node_id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                   "token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_seen_at TEXT)")
        db.execute("INSERT INTO nodes VALUES (?, 'legacy-edge', 'test-legacy-hash', ?, NULL)",
                   (node_id, START.isoformat()))
        db.execute(OLD_COMMAND_SCHEMA)
        for row_id, status in enumerate(("PENDING", "CLAIMED", "SUCCEEDED", "FAILED", "UNKNOWN", "EXPIRED"), 40):
            body = command()
            db.execute("""INSERT INTO commands(rowid, command_id, node_id, collector_id, tag_id,
                request_json, status, created_at, expires_at, release_note)
                VALUES (?, ?, ?, '101', '1001', ?, ?, ?, ?, 'preserve this note')""",
                (row_id, body["command_id"], node_id, json.dumps(body), status,
                 START.isoformat(), (START + timedelta(minutes=5)).isoformat()))
        db.execute("CREATE INDEX local_command_index ON commands(created_at, command_id)")
        db.execute("CREATE TABLE migration_audit(command_id TEXT)")
        db.execute("CREATE TRIGGER local_command_trigger AFTER UPDATE ON commands "
                   "BEGIN INSERT INTO migration_audit VALUES (new.command_id); END")
        return [dict(row) for row in db.execute("SELECT rowid, * FROM commands ORDER BY rowid")]


def test_stage3_migration_preserves_records_rowids_indexes_triggers_and_is_idempotent(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    original = legacy_database(path)
    initialize_access(path)
    initialize(path)
    initialize(path)
    with connect(path) as db:
        migrated = [dict(row) for row in db.execute("SELECT rowid, * FROM commands ORDER BY rowid")]
        assert [{key: row[key] for key in original[0]} for row in migrated] == original
        assert all(row["created_by_key_id"] is None and row["cancellation_reason"] is None for row in migrated)
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='local_command_index'").fetchone()
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='local_command_trigger'").fetchone()
        assert "unit" in {row["name"] for row in db.execute("PRAGMA table_info(telemetry)")}
        db.execute("UPDATE commands SET status='CANCELLED', cancellation_reason='KEY_REVOKED' WHERE rowid=40")
        assert db.execute("SELECT COUNT(*) FROM migration_audit").fetchone()[0] == 1
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_unknown_legacy_schema_aborts_without_losing_rows_or_columns(tmp_path):
    path = tmp_path / "unknown.sqlite3"
    original = legacy_database(path)
    with connect(path) as db:
        db.execute("ALTER TABLE commands ADD COLUMN local_extension TEXT DEFAULT 'keep'")
    with pytest.raises(RuntimeError, match="requires review"):
        initialize(path)
    with connect(path) as db:
        rows = [dict(row) for row in db.execute("SELECT rowid, * FROM commands ORDER BY rowid")]
        assert [{key: row[key] for key in original[0]} for row in rows] == original
        assert all(row["local_extension"] == "keep" for row in rows)
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='commands_stage4_migration'").fetchone() is None
        assert "CANCELLED" not in db.execute("SELECT sql FROM sqlite_master WHERE name='commands'").fetchone()[0]
