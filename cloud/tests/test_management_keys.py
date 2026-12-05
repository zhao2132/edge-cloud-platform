"""Browser-issued keys use the same grants and command lifecycle as consumer API keys."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.browser_accounts import set_account
from app.config import Settings
from app.main import create_app
from app.management import PREFIX


ORIGIN = "https://management.example"
KEYS = PREFIX + "/api-keys"
ADMIN_TOKEN = "test-management-keys-" + "x" * 32
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}
PASSWORD = "management-test-password"


@pytest.fixture
def site(tmp_path):
    path = tmp_path / "test.sqlite3"
    with TestClient(create_app(Settings(admin_token=ADMIN_TOKEN, database_path=path)), base_url=ORIGIN) as client:
        node = client.post("/api/nodes", headers=ADMIN, json={"name": "pump"}).raise_for_status().json()
        yield client, path, node


def login(site, role):
    client, path, node = site
    grants = [] if role == "admin" else [{"node_id": node["node_id"]}]
    set_account(path, role, PASSWORD, role, grants)
    session = client.post(PREFIX + "/login", headers={"Origin": ORIGIN},
                          json={"username": role, "password": PASSWORD}).raise_for_status().json()
    return {"Origin": ORIGIN, "X-CSRF-Token": session["csrf_token"]}


def operator_key(node):
    return {"name": "pump control", "role": "operator", "grants": [
        {"node_id": node["node_id"], "collector_id": "101", "tag_id": "1001", "can_write": True}
    ]}


def test_browser_issuer_shares_key_metadata_scope_and_revocation_with_consumers(site):
    client, _, node = site
    edit = login(site, "admin")
    response = client.post(KEYS, json=operator_key(node), headers=edit)
    assert response.status_code == 201 and response.headers["cache-control"] == "no-store"
    metadata = response.json()
    raw_key = metadata.pop("api_key")
    auth = {"Authorization": "Bearer " + raw_key}
    for route, headers in ((KEYS, {}), ("/api/api-keys", ADMIN)):
        listing = client.get(route, headers=headers)
        assert listing.json() == [metadata] and listing.headers["cache-control"] == "no-store"
        assert raw_key not in listing.text and "token_hash" not in listing.text

    commands = f"/api/nodes/{node['node_id']}/commands"
    body = {"command_id": str(uuid4()), "collector_id": "101", "tag_id": "1001", "value": 29, "ttl_seconds": 120}
    assert client.post(commands, headers=auth, json={**body, "tag_id": "1002"}).status_code == 403
    assert client.post(commands, headers=auth, json=body).status_code == 201
    edge = {"Authorization": "Bearer " + node["node_token"]}
    assert client.post(commands + "/claim", headers=edge).json()["command"]["command_id"] == body["command_id"]
    queued = client.post(commands, headers=auth, json={**body, "command_id": str(uuid4())}).raise_for_status().json()

    revoke = KEYS + "/" + metadata["key_id"] + "/revoke"
    revoked = client.post(revoke, headers=edit).raise_for_status().json()
    assert revoked["revoked_at"] and revoked.keys() == metadata.keys()
    assert client.post(revoke, headers=edit).json() == revoked
    assert client.get("/api/nodes", headers=auth).status_code == 401
    assert client.get(commands + "/" + body["command_id"], headers=ADMIN).json()["status"] == "CLAIMED"
    cancelled = client.get(commands + "/" + queued["command_id"], headers=ADMIN).raise_for_status().json()
    assert (cancelled["status"], cancelled["cancellation_reason"]) == ("CANCELLED", "KEY_REVOKED")


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_key_inventory_and_mutations_require_an_admin_browser_account(site, role):
    client, _, node = site
    definition = operator_key(node)
    existing = client.post("/api/api-keys", headers=ADMIN, json=definition).raise_for_status().json()
    revoke = KEYS + "/" + existing["key_id"] + "/revoke"
    assert client.get(KEYS, headers=ADMIN).status_code == 401
    edit = login(site, role)
    assert client.get(KEYS).status_code == 403
    assert client.post(KEYS, headers=edit, json=definition).status_code == 403
    assert client.post(revoke, headers=edit).status_code == 403
    listed = client.get("/api/api-keys", headers=ADMIN).raise_for_status().json()
    assert len(listed) == 1 and listed[0]["revoked_at"] is None


def test_browser_key_mutations_require_csrf_and_apply_existing_grant_validation(site):
    client, _, node = site
    edit = login(site, "admin")
    body = operator_key(node)
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    created = client.post(KEYS, headers=edit, json={**body, "expires_at": expires}).raise_for_status().json()
    assert datetime.fromisoformat(created["expires_at"]) == datetime.fromisoformat(expires)
    revoke = KEYS + "/" + created["key_id"] + "/revoke"
    for headers in ({"Origin": ORIGIN}, {**edit, "Origin": "https://outside.example"}):
        assert client.post(KEYS, headers=headers, json=body).status_code == 403
        assert client.post(revoke, headers=headers).status_code == 403
    assert client.post(KEYS, headers=edit, json={**body, "role": "viewer"}).status_code == 422
    assert client.post(KEYS, headers=edit, json={**body, "expires_at": "2000-01-01T00:00:00Z"}).status_code == 422
    listed = client.get(KEYS).raise_for_status().json()
    assert len(listed) == 1 and listed[0]["revoked_at"] is None
