"""Access behavior / 验证角色、资源范围、密钥生命周期及凭据隔离。"""

from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from app.access import Grant, Principal, authenticate_token, token_digest
from app.config import Settings
from app.database import connect
from app.main import create_app

ADMIN_TOKEN = "test-access-admin-" + "a" * 32
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}
START = datetime(2026, 11, 13, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    current = {"now": START}
    monkeypatch.setattr("app.access.utc_now", lambda: current["now"])
    monkeypatch.setattr("app.keys_api.utc_now", lambda: current["now"])
    return current


@pytest.fixture
def settings(tmp_path):
    return Settings(admin_token=ADMIN_TOKEN, database_path=tmp_path / "access.sqlite3")


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as api:
        yield api


@pytest.fixture
def node(client):
    response = client.post("/api/nodes", headers=ADMIN, json={"name": "access-edge"})
    assert response.status_code == 201
    return response.json()


def key_body(node, **changes):
    body = {"name": "analytics-client", "role": "viewer", "grants": [
        {"node_id": node["node_id"], "collector_id": "101", "tag_id": "1001"}
    ]}
    body.update(changes)
    return body


def create_key(client, node, **changes):
    response = client.post("/api/api-keys", headers=ADMIN, json=key_body(node, **changes))
    assert response.status_code == 201, response.text
    return response.json(), {"Authorization": "Bearer " + response.json()["api_key"]}


def test_key_is_shown_once_and_only_digest_is_persisted(client, node, settings):
    response = client.post("/api/api-keys", headers=ADMIN, json=key_body(node))
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    created = response.json()
    assert len(created["api_key"]) >= 43
    with connect(settings.database_path) as db:
        stored = dict(db.execute("SELECT * FROM api_keys").fetchone())
    assert stored["token_hash"] == token_digest(created["api_key"])
    assert created["api_key"] not in json.dumps(stored)
    listed = client.get("/api/api-keys", headers=ADMIN)
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "no-store"
    assert listed.json() == [{key: value for key, value in created.items() if key != "api_key"}]
    assert "api_key" not in listed.json()[0] and "token_hash" not in listed.json()[0]


def test_revocation_is_idempotent_and_invalidates_existing_token(client, node, settings, clock):
    created, _ = create_key(client, node)
    assert authenticate_token(settings, created["api_key"]).role == "viewer"
    route = f"/api/api-keys/{created['key_id']}/revoke"
    revoked = client.post(route, headers=ADMIN)
    assert revoked.status_code == 200
    assert revoked.json()["revoked_at"] is not None
    assert "api_key" not in revoked.json() and "token_hash" not in revoked.json()
    clock["now"] += timedelta(hours=1)
    assert client.post(route, headers=ADMIN).json() == revoked.json()
    with pytest.raises(HTTPException) as rejected:
        authenticate_token(settings, created["api_key"])
    assert rejected.value.status_code == 401


def test_expiry_boundary_denies_a_previously_valid_token(client, node, settings, clock):
    created, _ = create_key(client, node, expires_at=(START + timedelta(seconds=10)).isoformat())
    assert authenticate_token(settings, created["api_key"]).key_id == created["key_id"]
    clock["now"] = START + timedelta(seconds=10)
    with pytest.raises(HTTPException) as rejected:
        authenticate_token(settings, created["api_key"])
    assert rejected.value.status_code == 401


def test_operator_requires_explicit_write_grant_and_cannot_cross_node_or_point(client, node, settings):
    created, _ = create_key(client, node, role="operator", grants=[
        {"node_id": node["node_id"], "collector_id": "101", "tag_id": "1001", "can_write": True},
        {"node_id": node["node_id"], "collector_id": "101", "tag_id": "1002"},
    ])
    principal = authenticate_token(settings, created["api_key"])
    assert principal.permits(node["node_id"])
    assert principal.permits(node["node_id"], "101", "1001", write=True)
    assert principal.permits(node["node_id"], "101", "1002")
    assert not principal.permits(node["node_id"], "101", "1002", write=True)
    assert not principal.permits(node["node_id"], "101", "1003")
    assert not principal.permits(node["node_id"], "102", "1001", write=True)
    assert not principal.permits(uuid4(), "101", "1001", write=True)


def test_node_read_grant_can_be_combined_with_one_point_write_grant(client, node, settings):
    created, _ = create_key(client, node, role="operator", grants=[
        {"node_id": node["node_id"]},
        {"node_id": node["node_id"], "collector_id": "101", "tag_id": "1001", "can_write": True},
    ])
    principal = authenticate_token(settings, created["api_key"])
    assert principal.permits(node["node_id"], "102", "9999")
    assert not principal.permits(node["node_id"], "102", "9999", write=True)
    assert principal.permits(node["node_id"], "101", "1001", write=True)
    assert not principal.permits(uuid4(), "101", "1001")


def test_viewer_cannot_write_even_with_malformed_in_memory_grant():
    node_id = uuid4()
    principal = Principal("viewer", str(uuid4()), (Grant(node_id=node_id, can_write=True),))
    assert principal.permits(node_id, "101", "1001")
    assert not principal.permits(node_id, "101", "1001", write=True)


def test_identifiers_are_canonicalized_without_losing_uint64_precision(client, node, settings):
    created, _ = create_key(client, node, grants=[{
        "node_id": node["node_id"], "collector_id": "18446744073709551615", "tag_id": "001001"
    }])
    assert created["grants"][0]["collector_id"] == "18446744073709551615"
    assert created["grants"][0]["tag_id"] == "1001"
    assert authenticate_token(settings, created["api_key"]).permits(
        node["node_id"], "18446744073709551615", "1001")


@pytest.mark.parametrize("grant_changes", [
    {"collector_id": None}, {"tag_id": None}, {"collector_id": 101},
    {"collector_id": "18446744073709551616"}, {"tag_id": "-1"}, {"can_write": "true"},
])
def test_invalid_grant_shapes_are_rejected(client, node, grant_changes):
    body = key_body(node)
    body["grants"][0].update(grant_changes)
    assert client.post("/api/api-keys", headers=ADMIN, json=body).status_code == 422
    assert client.get("/api/api-keys", headers=ADMIN).json() == []


@pytest.mark.parametrize("changes", [
    {"role": "admin"}, {"role": "owner"}, {"grants": []},
    {"expires_at": START.isoformat()}, {"expires_at": "2026-11-13T13:00:00"},
    {"unexpected": "ignored?"},
])
def test_invalid_key_definitions_are_rejected(client, node, changes):
    assert client.post("/api/api-keys", headers=ADMIN, json=key_body(node, **changes)).status_code == 422


def test_viewer_write_grant_and_duplicate_canonical_targets_are_rejected(client, node):
    body = key_body(node)
    body["grants"][0]["can_write"] = True
    assert client.post("/api/api-keys", headers=ADMIN, json=body).status_code == 422
    body = key_body(node)
    body["grants"].append({"node_id": node["node_id"], "collector_id": "0101", "tag_id": "01001"})
    assert client.post("/api/api-keys", headers=ADMIN, json=body).status_code == 422


def test_nonexistent_node_cannot_receive_a_grant(client, node):
    body = key_body(node)
    body["grants"][0]["node_id"] = str(uuid4())
    assert client.post("/api/api-keys", headers=ADMIN, json=body).status_code == 404


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_consumer_cannot_manage_keys_or_register_nodes(client, node, role):
    created, auth = create_key(client, node, role=role)
    assert client.get("/api/api-keys", headers=auth).status_code == 403
    assert client.post("/api/api-keys", headers=auth, json=key_body(node)).status_code == 403
    assert client.post(f"/api/api-keys/{created['key_id']}/revoke", headers=auth).status_code == 403
    assert client.post("/api/nodes", headers=auth, json={"name": "privilege-escalation"}).status_code == 403


def test_edge_identity_and_consumer_identity_are_not_interchangeable(client, node, settings):
    node_auth = {"Authorization": "Bearer " + node["node_token"]}
    assert client.get("/api/api-keys", headers=node_auth).status_code == 401
    with pytest.raises(HTTPException) as rejected:
        authenticate_token(settings, node["node_token"])
    assert rejected.value.status_code == 401
    _, consumer_auth = create_key(client, node, role="operator", grants=[{
        "node_id": node["node_id"], "can_write": True
    }])
    route = f"/api/nodes/{node['node_id']}"
    assert client.post(route + "/heartbeat", headers=consumer_auth).status_code == 401
    assert client.post(route + "/commands/claim", headers=consumer_auth, json={}).status_code == 401


@pytest.mark.parametrize("auth", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic abc"}])
def test_missing_or_invalid_key_cannot_access_key_management(client, node, auth):
    assert client.get("/api/api-keys", headers=auth).status_code == 401
    assert client.post("/api/api-keys", headers=auth, json=key_body(node)).status_code == 401


def test_rotation_uses_independent_keys_and_revoking_one_keeps_other_valid(client, node, settings):
    first, _ = create_key(client, node)
    second, _ = create_key(client, node)
    assert first["api_key"] != second["api_key"] and first["key_id"] != second["key_id"]
    client.post(f"/api/api-keys/{first['key_id']}/revoke", headers=ADMIN)
    assert authenticate_token(settings, second["api_key"]).key_id == second["key_id"]
    with pytest.raises(HTTPException):
        authenticate_token(settings, first["api_key"])


def test_keys_and_revocations_survive_app_restart(client, node, settings):
    first, _ = create_key(client, node)
    second, _ = create_key(client, node)
    client.post(f"/api/api-keys/{first['key_id']}/revoke", headers=ADMIN)
    with TestClient(create_app(settings)) as restarted:
        metadata = restarted.get("/api/api-keys", headers=ADMIN).json()
        assert {entry["key_id"] for entry in metadata} == {first["key_id"], second["key_id"]}
        assert authenticate_token(settings, second["api_key"]).role == "viewer"
        with pytest.raises(HTTPException):
            authenticate_token(settings, first["api_key"])


def test_revoke_unknown_key_does_not_create_a_record(client):
    assert client.post(f"/api/api-keys/{uuid4()}/revoke", headers=ADMIN).status_code == 404
    assert client.get("/api/api-keys", headers=ADMIN).json() == []
