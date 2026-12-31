"""Public contract and resource isolation / 公共协议与节点、测点级权限。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import connect
from app.main import create_app


ADMIN_TOKEN = "test-contract-admin-" + "a" * 32
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}
MAX_ID = "18446744073709551615"


@pytest.fixture
def settings(tmp_path):
    return Settings(admin_token=ADMIN_TOKEN, database_path=tmp_path / "contract.sqlite3")


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as api:
        yield api


def register(client, name="contract-edge"):
    response = client.post("/api/nodes", headers=ADMIN, json={"name": name})
    assert response.status_code == 201, response.text
    node = response.json()
    return node["node_id"], {"Authorization": "Bearer " + node["node_token"]}


def key(client, node_id, *, role="viewer", point="1001", write=False):
    grant = {"node_id": node_id, "can_write": write}
    if point is not None:
        grant.update(collector_id="101", tag_id=point)
    response = client.post("/api/api-keys", headers=ADMIN, json={
        "name": "contract-consumer", "role": role, "grants": [grant],
    })
    assert response.status_code == 201, response.text
    return {"Authorization": "Bearer " + response.json()["api_key"]}


def sample(**changes):
    body = {
        "spec_version": "1.0", "device_id": "101", "point_id": "1001",
        "name": "temperature", "value": 26.5, "quality": "NORMAL", "unit": "degC",
        "observed_at": "2026-11-13T12:00:00+08:00",
    }
    body.update(changes)
    return body


@pytest.mark.parametrize('field', ['name', 'value', 'unit'])
def test_invalid_unicode_is_rejected_without_database_error(client, field):
    node = register(client)
    payload = sample(**{field: '\ud800'})
    response = client.post(f'/api/v1/nodes/{node[0]}/telemetry', headers={
        **node[1], 'Content-Type': 'application/json'}, content=json.dumps(payload))
    assert response.status_code == 422
    assert client.get(f'/api/v1/nodes/{node[0]}/telemetry', headers=ADMIN).json() == []


def upload(client, node, **changes):
    response = client.post(f"/api/v1/nodes/{node[0]}/telemetry", headers=node[1], json=sample(**changes))
    assert response.status_code == 201, response.text
    return response.json()


def command(**changes):
    body = {"command_id": str(uuid4()), "collector_id": "101", "tag_id": "1001", "value": 30.0}
    body.update(changes)
    return body


def command_route(node_id):
    return f"/api/nodes/{node_id}/commands"


def create_command(client, node_id, *, auth=ADMIN, **changes):
    body = command(**changes)
    response = client.post(command_route(node_id), headers=auth, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_public_event_preserves_uint64_identifiers_unit_and_time(client, settings):
    node = register(client)
    event = upload(client, node, device_id=MAX_ID, point_id=MAX_ID)
    assert event["spec_version"] == "1.0" and event["type"] == "telemetry"
    assert event["device_id"] == MAX_ID and event["point_id"] == MAX_ID
    assert isinstance(event["event_id"], str) and event["event_id"].isdigit()
    assert event["node_id"] == node[0] and event["unit"] == "degC"
    assert datetime.fromisoformat(event["observed_at"].replace("Z", "+00:00")) == datetime(2026, 11, 13, 4, tzinfo=timezone.utc)
    assert "collector_id" not in event and "tag_id" not in event
    legacy = client.get(f"/api/nodes/{node[0]}/telemetry", headers=ADMIN).json()[0]
    assert legacy["collector_id"] == MAX_ID and legacy["tag_id"] == MAX_ID
    assert legacy["unit"] == "degC" and str(legacy["record_id"]) == event["event_id"]
    with connect(settings.database_path) as db:
        stored = db.execute("SELECT collector_id, tag_id, unit FROM telemetry").fetchone()
        assert tuple(stored) == (MAX_ID, MAX_ID, "degC")


@pytest.mark.parametrize("value", [True, 7, 7.25, "7.25"])
def test_public_scalar_types_survive_round_trip(client, value):
    node = register(client)
    event = upload(client, node, value=value)
    retrieved = client.get(f"/api/v1/nodes/{node[0]}/telemetry", headers=ADMIN).json()[0]
    assert type(event["value"]) is type(value)
    assert type(retrieved["value"]) is type(value) and retrieved["value"] == value


def test_legacy_upload_is_available_through_public_contract(client):
    node = register(client)
    old = {"collector_id": "101", "tag_id": "1001", "name": "temperature",
           "value": 26.5, "quality": "NORMAL", "observed_at": "2026-11-13T04:00:00Z"}
    response = client.post(f"/api/nodes/{node[0]}/telemetry", headers=node[1], json=old)
    assert response.status_code == 201, response.text
    event = client.get(f"/api/v1/nodes/{node[0]}/telemetry", headers=ADMIN).json()[0]
    assert event["device_id"] == "101" and event["point_id"] == "1001"
    assert event["value"] == 26.5 and event["unit"] is None
    assert event["event_id"] == str(response.json()["record_id"])


def test_sample_retry_survives_restart_and_is_scoped_to_the_authenticated_node(settings):
    sample_id = str(uuid4())
    with TestClient(create_app(settings)) as client:
        first = register(client)
        second = register(client, "second")
        receipt = upload(client, first, sample_id=sample_id)
    with TestClient(create_app(settings)) as client:
        # A different offset for the same instant maps to the original observation.
        assert upload(client, first, sample_id=sample_id, observed_at="2026-11-13T04:00:00Z") == receipt
        assert receipt["sample_id"] == sample_id
        other = upload(client, second, sample_id=sample_id, value=99)
        assert other["event_id"] != receipt["event_id"]
        path = f"/api/v1/nodes/{first[0]}/telemetry"
        assert client.post(path, json=sample(sample_id=sample_id), headers=second[1]).status_code == 401
        assert client.post(path, json=sample(sample_id="not-a-uuid"), headers=first[1]).status_code == 422
        assert client.get(path, headers=ADMIN).json() == [
            {name: value for name, value in receipt.items() if name != "sample_id"}]
        assert "sample_id" not in client.get(f"/api/nodes/{first[0]}/telemetry", headers=ADMIN).json()[0]
        # Independently acquired equal samples and requests from old clients still append.
        assert upload(client, first, sample_id=str(uuid4()))["event_id"] != receipt["event_id"]
        assert upload(client, first)["event_id"] != upload(client, first)["event_id"]


def test_concurrent_retries_share_one_event_and_conflicts_preserve_original(client):
    node = register(client)
    path = f"/api/v1/nodes/{node[0]}/telemetry"
    payload = sample(sample_id=str(uuid4()), value=1)

    def post(_):
        return client.post(path, headers=node[1], json=payload).raise_for_status().json()

    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(post, range(16)))
    assert receipts == [receipts[0]] * 16
    for changes in ({"value": True}, {"value": 1.0}, {"value": "1"}, {"quality": "LOST"},
                    {"name": "changed"}, {"point_id": "99"}, {"device_id": "8"}, {"unit": None},
                    {"observed_at": "2026-11-13T12:00:01+08:00"}):
        rejected = client.post(path, headers=node[1], json={**payload, **changes})
        assert rejected.status_code == 409
    assert post(None) == receipts[0]
    assert len(client.get(path + "/history", headers=ADMIN).json()["events"]) == 1


def test_rolled_back_insert_does_not_reserve_sample_id(client, settings, monkeypatch):
    from app import telemetry_store

    node = register(client)
    path = f"/api/v1/nodes/{node[0]}/telemetry"
    sample_id = str(uuid4())

    def fail_after_insert(db, row):
        raise sqlite3.OperationalError("simulated storage failure")

    with monkeypatch.context() as fault:
        fault.setattr(telemetry_store, "evaluate_reading", fail_after_insert)
        response = client.post(path, headers=node[1], json=sample(sample_id=sample_id))
        assert response.status_code == 503
    with connect(settings.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 0
    assert upload(client, node, sample_id=sample_id) == upload(client, node, sample_id=sample_id)


def test_lost_ack_does_not_republish_live_event_or_reopen_alarm(client, settings):
    node = register(client)
    route = f"/api/v1/nodes/{node[0]}"
    client.put(route + "/alarm-rules/101/1001", headers=ADMIN,
               json={"high": 30, "recovery": 28, "unit": "degC"}).raise_for_status()
    reader = key(client, node[0])["Authorization"].removeprefix("Bearer ")
    high = dict(sample_id=str(uuid4()), value=31)
    with client.websocket_connect("/api/v1/stream") as stream:
        stream.send_json({"type": "authenticate", "api_key": reader})
        stream.send_json({"type": "subscribe", "targets": [
            {"node_id": node[0], "device_id": "101", "point_id": "1001"}]})
        assert stream.receive_json()["type"] == "subscribed"
        opened = upload(client, node, **high)
        assert upload(client, node, **high) == opened
        resolved = upload(client, node, sample_id=str(uuid4()), value=25, observed_at="2026-11-13T04:01:00Z")
        assert upload(client, node, **high) == opened
        live = [stream.receive_json(), stream.receive_json()]
        assert [event["event_id"] for event in live] == [opened["event_id"], resolved["event_id"]]
        assert all("sample_id" not in event for event in live)
    with connect(settings.database_path) as db:
        pairs = db.execute("SELECT incident_id,resolved_record_id FROM alarm_incidents").fetchall()
        assert [tuple(row) for row in pairs] == [(int(opened["event_id"]), int(resolved["event_id"]))]
        assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 2


@pytest.mark.parametrize("changes", [
    {"spec_version": "2.0"}, {"node_id": str(uuid4())},
    {"device_id": 101}, {"point_id": "18446744073709551616"},
    {"observed_at": "2026-11-13T12:00:00"}, {"unit": "x" * 33},
    {"value": {"unexpected": "object"}},
])
def test_invalid_contract_does_not_write_rows(client, settings, changes):
    node = register(client)
    response = client.post(f"/api/v1/nodes/{node[0]}/telemetry", headers=node[1], json=sample(**changes))
    assert response.status_code == 422
    with connect(settings.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 0


def test_node_listing_exposes_only_authorized_nodes(client):
    allowed = register(client, "allowed")
    hidden = register(client, "hidden")
    viewer = key(client, allowed[0])
    response = client.get("/api/nodes", headers=viewer)
    assert response.status_code == 200, response.text
    assert [item["node_id"] for item in response.json()] == [allowed[0]]
    assert hidden[0] not in response.text
    assert len(client.get("/api/nodes", headers=ADMIN).json()) == 2


@pytest.mark.parametrize("version", ["", "/v1"])
def test_telemetry_filtering_happens_before_limit(client, version):
    node = register(client)
    allowed_event = upload(client, node, value=11.0)
    for hidden_value in range(5):
        upload(client, node, point_id="1002", value=hidden_value)
    viewer = key(client, node[0])
    response = client.get(f"/api{version}/nodes/{node[0]}/telemetry?limit=1", headers=viewer)
    assert response.status_code == 200, response.text
    assert len(response.json()) == 1 and response.json()[0]["value"] == 11.0
    record = response.json()[0]
    assert record.get("event_id", str(record.get("record_id"))) == allowed_event["event_id"]


def test_exact_point_and_cross_node_access_are_denied(client):
    allowed = register(client, "allowed")
    hidden = register(client, "hidden")
    upload(client, allowed)
    upload(client, allowed, point_id="1002", value="hidden-point")
    upload(client, hidden, value="hidden-node")
    viewer = key(client, allowed[0])
    base = f"/api/v1/nodes/{allowed[0]}/telemetry"
    ok = client.get(base, headers=viewer, params={"device_id": "101", "point_id": "1001"})
    assert ok.status_code == 200 and len(ok.json()) == 1
    denied = client.get(base, headers=viewer, params={"device_id": "101", "point_id": "1002"})
    assert denied.status_code == 403 and "hidden-point" not in denied.text
    for version in ("", "/v1"):
        response = client.get(f"/api{version}/nodes/{hidden[0]}/telemetry", headers=viewer)
        assert response.status_code == 403 and "hidden-node" not in response.text


@pytest.mark.parametrize("params", [{"device_id": "101"}, {"point_id": "1001"}, {"limit": 0}, {"limit": 101}])
def test_public_filters_require_a_complete_target_and_bounded_limit(client, params):
    node = register(client)
    assert client.get(f"/api/v1/nodes/{node[0]}/telemetry", headers=ADMIN, params=params).status_code == 422


def test_viewer_and_read_only_operator_cannot_create_commands(client, settings):
    node = register(client)
    for role in ("viewer", "operator"):
        auth = key(client, node[0], role=role)
        response = client.post(command_route(node[0]), headers=auth, json=command())
        assert response.status_code == 403
    with connect(settings.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0


def test_operator_write_grant_is_limited_to_its_node_and_point(client, settings):
    node = register(client)
    other = register(client, "other")
    operator = key(client, node[0], role="operator", write=True)
    created = create_command(client, node[0], auth=operator)
    assert created["status"] == "PENDING"
    for target_node, target_point in ((node[0], "1002"), (other[0], "1001")):
        response = client.post(command_route(target_node), headers=operator, json=command(tag_id=target_point))
        assert response.status_code == 403
    with connect(settings.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 1


def test_existing_command_id_does_not_bypass_resource_authorization(client):
    node = register(client)
    hidden = create_command(client, node[0], tag_id="1002", value=95.0)
    operator = key(client, node[0], role="operator", write=True)
    response = client.post(command_route(node[0]), headers=operator, json=command(
        command_id=hidden["command_id"], tag_id="1002", value=95.0,
    ))
    assert response.status_code == 403
    assert hidden["command_id"] not in response.text


def test_command_lists_and_details_apply_point_permissions(client):
    node = register(client)
    visible = create_command(client, node[0])
    hidden = create_command(client, node[0], tag_id="1002", value=95.0)
    viewer = key(client, node[0])
    listed = client.get(command_route(node[0]), headers=viewer, params={"limit": 1})
    assert listed.status_code == 200, listed.text
    assert [item["command_id"] for item in listed.json()] == [visible["command_id"]]
    assert client.get(command_route(node[0]) + "/" + visible["command_id"], headers=viewer).status_code == 200
    denied = client.get(command_route(node[0]) + "/" + hidden["command_id"], headers=viewer)
    assert denied.status_code == 403 and hidden["command_id"] not in denied.text


def test_operator_cannot_release_unknown_command(client):
    node = register(client)
    operator = key(client, node[0], role="operator", write=True)
    created = create_command(client, node[0], auth=operator)
    base = command_route(node[0])
    claim = client.post(base + "/claim", headers=node[1], json={})
    assert claim.status_code == 200 and claim.json()["command"]["command_id"] == created["command_id"]
    result = {"status": "UNKNOWN", "code": "WRITE_OUTCOME_UNKNOWN", "observed_value": None,
              "finished_at": datetime.now(timezone.utc).isoformat()}
    assert client.post(base + "/" + created["command_id"] + "/result", headers=node[1], json=result).status_code == 200
    body = {"confirmed_no_execution_in_progress": True, "note": "test confirmation"}
    response = client.post(base + "/" + created["command_id"] + "/release", headers=operator, json=body)
    assert response.status_code == 403
    status = client.get(base + "/" + created["command_id"], headers=ADMIN).json()
    assert status["status"] == "UNKNOWN" and status["released_at"] is None


def test_consumer_key_cannot_impersonate_the_edge(client):
    node = register(client)
    operator = key(client, node[0], role="operator", write=True)
    for path, body in (
        (f"/api/nodes/{node[0]}/heartbeat", {}),
        (f"/api/v1/nodes/{node[0]}/telemetry", sample()),
        (command_route(node[0]) + "/claim", {}),
    ):
        assert client.post(path, headers=operator, json=body).status_code == 401
    assert client.get("/api/nodes", headers=node[1]).status_code == 401
    assert client.get(f"/api/v1/nodes/{node[0]}/telemetry", headers=node[1]).status_code == 401
    assert client.get("/api/api-keys", headers=node[1]).status_code == 401


def test_old_database_upgrade_preserves_telemetry_and_is_repeatable(settings):
    node_id = str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(settings.database_path) as db:
        db.executescript("""
            CREATE TABLE nodes (node_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, last_seen_at TEXT);
            CREATE TABLE telemetry (record_id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id TEXT NOT NULL REFERENCES nodes(node_id), collector_id TEXT NOT NULL,
                tag_id TEXT NOT NULL, name TEXT NOT NULL, value_json TEXT NOT NULL,
                quality TEXT NOT NULL, observed_at TEXT NOT NULL, received_at TEXT NOT NULL);
        """)
        db.execute("INSERT INTO nodes VALUES (?, ?, ?, ?, ?)", (
            node_id, "pre-upgrade-edge", hashlib.sha256(b"test-old-node-token").hexdigest(), now, now,
        ))
        db.execute("""INSERT INTO telemetry
            (node_id, collector_id, tag_id, name, value_json, quality, observed_at, received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (node_id, "101", "1001", "temperature", json.dumps(26.5), "NORMAL", now, now))
    for _ in range(2):
        with TestClient(create_app(settings)) as client:
            response = client.get(f"/api/v1/nodes/{node_id}/telemetry", headers=ADMIN)
            assert response.status_code == 200, response.text
            assert len(response.json()) == 1
            event = response.json()[0]
            assert event["event_id"] == "1" and event["value"] == 26.5 and event["unit"] is None
