"""Behavior tests / 验证真实接口行为、身份隔离与持久化。"""

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import connect
from app.main import create_app

ADMIN_TOKEN = "test-admin-token-" + "a" * 32
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}


@pytest.fixture
def settings(tmp_path):
    return Settings(admin_token=ADMIN_TOKEN, database_path=tmp_path / "cloud.sqlite3")


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as api:
        yield api


def register(client, name="lab-edge"):
    response = client.post("/api/nodes", headers=ADMIN, json={"name": name})
    assert response.status_code == 201, response.text
    node = response.json()
    return node, {"Authorization": "Bearer " + node["node_token"]}


def reading(**changes):
    result = {
        "collector_id": "18446744073709551615", "tag_id": "1001", "name": "temperature",
        "value": 26.5, "quality": "NORMAL", "observed_at": "2026-11-10T12:00:00+08:00",
    }
    result.update(changes)
    return result


def test_registration_heartbeat_telemetry_and_admin_query(client):
    assert client.get("/health").json() == {"status": "ok"}
    node, auth = register(client)
    assert node["is_online"] is False
    route = f"/api/nodes/{node['node_id']}"
    heartbeat = client.post(route + "/heartbeat", headers=auth)
    assert heartbeat.status_code == 200
    assert heartbeat.json()["node_id"] == node["node_id"]

    uploaded = client.post(route + "/telemetry", headers=auth, json=reading())
    assert uploaded.status_code == 201, uploaded.text
    record = uploaded.json()
    assert record["collector_id"] == "18446744073709551615"
    assert record["node_id"] == node["node_id"]
    assert datetime.fromisoformat(record["observed_at"]) == datetime(2026, 11, 10, 4, tzinfo=timezone.utc)
    assert record["received_at"] != record["observed_at"]

    assert client.get(route + "/telemetry", headers=ADMIN).json() == [record]
    nodes = client.get("/api/nodes", headers=ADMIN).json()
    assert nodes[0]["is_online"] is True
    assert "node_token" not in nodes[0] and "token_hash" not in nodes[0]


@pytest.mark.parametrize("auth", [{}, {"Authorization": "Bearer incorrect"}, {"Authorization": "Basic abc"}])
def test_admin_endpoints_require_admin_identity(client, auth):
    assert client.post("/api/nodes", headers=auth, json={"name": "forbidden"}).status_code == 401
    assert client.get("/api/nodes", headers=auth).status_code == 401
    assert client.get("/api/nodes", headers=ADMIN).json() == []


def test_node_cannot_impersonate_another_node_or_become_admin(client):
    first, first_auth = register(client, "first")
    second, second_auth = register(client, "second")
    route = f"/api/nodes/{second['node_id']}"
    for auth in ({}, {"Authorization": "Bearer wrong"}, first_auth, ADMIN):
        assert client.post(route + "/heartbeat", headers=auth).status_code == 401
        assert client.post(route + "/telemetry", headers=auth, json=reading()).status_code == 401
    assert client.get("/api/nodes", headers=first_auth).status_code == 401
    assert client.get(route + "/telemetry", headers=first_auth).status_code == 401
    assert client.post("/api/nodes", headers=first_auth, json={"name": "escalation"}).status_code == 401
    assert client.post(route + "/heartbeat", headers=second_auth).status_code == 200
    assert client.get(route + "/telemetry", headers=ADMIN).json() == []


def test_only_token_digest_is_stored_and_raw_token_is_not_listed(client, settings):
    response = client.post("/api/nodes", headers=ADMIN, json={"name": "credential-check"})
    node = response.json()
    assert response.headers["cache-control"] == "no-store"
    with connect(settings.database_path) as connection:
        stored = dict(connection.execute("SELECT * FROM nodes").fetchone())
    assert len(stored["token_hash"]) == 64
    assert node["node_token"] not in json.dumps(stored)
    assert node["node_token"] not in client.get("/api/nodes", headers=ADMIN).text


@pytest.mark.parametrize("value", [True, False, 42, 26.5, "26.5"])
def test_value_type_survives_http_and_database_round_trip(client, value):
    node, auth = register(client)
    route = f"/api/nodes/{node['node_id']}/telemetry"
    response = client.post(route, headers=auth, json=reading(value=value))
    assert response.status_code == 201, response.text
    returned = client.get(route, headers=ADMIN).json()[0]["value"]
    assert returned == value
    assert type(returned) is type(value)


@pytest.mark.parametrize("changes", [
    {"value": []}, {"value": {}}, {"value": None}, {"value": "x" * 1025},
    {"quality": "unknown"}, {"observed_at": "2026-11-10T12:00:00"},
    {"node_id": str(uuid4())}, {"tag_id": 1001}, {"tag_id": "-1"},
    {"tag_id": "18446744073709551616"}, {"name": "   "},
])
def test_invalid_telemetry_is_rejected_without_storage(client, changes):
    node, auth = register(client)
    route = f"/api/nodes/{node['node_id']}/telemetry"
    response = client.post(route, headers=auth, json=reading(**changes))
    assert response.status_code == 422, response.text
    assert client.get(route, headers=ADMIN).json() == []


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_input_returns_validation_error_not_server_error(client, value):
    node, auth = register(client)
    response = client.post(
        f"/api/nodes/{node['node_id']}/telemetry",
        headers={**auth, "Content-Type": "application/json"},
        content=json.dumps(reading(value=value)),
    )
    assert response.status_code == 422, response.text
    assert all("input" not in error for error in response.json()["detail"])


def test_server_time_determines_online_state_and_timeout(client, settings):
    node, auth = register(client)
    before = datetime.now(timezone.utc)
    response = client.post(
        f"/api/nodes/{node['node_id']}/telemetry", headers=auth,
        json=reading(observed_at="2099-01-01T00:00:00Z", quality="ERROR"),
    )
    assert response.status_code == 201
    view = client.get("/api/nodes", headers=ADMIN).json()[0]
    assert before <= datetime.fromisoformat(view["last_seen_at"]) <= datetime.now(timezone.utc)
    assert view["is_online"] is True  # A faulty sensor does not imply an offline node.
    old = (datetime.now(timezone.utc) - timedelta(seconds=91)).isoformat()
    with connect(settings.database_path) as connection:
        connection.execute("UPDATE nodes SET last_seen_at = ?", (old,))
    assert client.get("/api/nodes", headers=ADMIN).json()[0]["is_online"] is False


def test_nodes_tokens_and_values_survive_application_restart(settings):
    with TestClient(create_app(settings)) as first:
        node, auth = register(first)
        route = f"/api/nodes/{node['node_id']}"
        assert first.post(route + "/telemetry", headers=auth, json=reading()).status_code == 201
    with TestClient(create_app(settings)) as second:
        assert second.get("/api/nodes", headers=ADMIN).json()[0]["node_id"] == node["node_id"]
        assert second.get(route + "/telemetry", headers=ADMIN).json()[0]["value"] == 26.5
        assert second.post(route + "/heartbeat", headers=auth).status_code == 200


def test_latest_first_limit_bounds_and_unknown_node(client):
    node, auth = register(client)
    route = f"/api/nodes/{node['node_id']}/telemetry"
    for value in (1, 2, 3):
        assert client.post(route, headers=auth, json=reading(value=value)).status_code == 201
    assert [x["value"] for x in client.get(route + "?limit=2", headers=ADMIN).json()] == [3, 2]
    for limit in (0, 101):
        assert client.get(route + f"?limit={limit}", headers=ADMIN).status_code == 422
    unknown = f"/api/nodes/{uuid4()}"
    assert client.get(unknown + "/telemetry", headers=ADMIN).status_code == 404
    assert client.post(unknown + "/heartbeat", headers=auth).status_code == 401
