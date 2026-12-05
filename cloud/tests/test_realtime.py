"""Live-stream behavior / 实时性、资源隔离、撤销和连接资源边界。"""

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json

from fastapi import WebSocket
from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.database import connect
from app.main import create_app
from app import realtime

ADMIN_TOKEN = "test-stream-admin-" + "a" * 32
ADMIN = {"Authorization": "Bearer " + ADMIN_TOKEN}


@pytest.fixture
def settings(tmp_path):
    return Settings(admin_token=ADMIN_TOKEN, database_path=tmp_path / "stream.sqlite3")


@pytest.fixture
def client(settings, monkeypatch):
    monkeypatch.setattr(realtime, "POLL_SECONDS", 0.01)
    with TestClient(create_app(settings)) as api:
        yield api


def register(client, name="stream-edge"):
    response = client.post("/api/nodes", headers=ADMIN, json={"name": name})
    assert response.status_code == 201, response.text
    node = response.json()
    return node["node_id"], {"Authorization": "Bearer " + node["node_token"]}


@pytest.fixture
def node(client):
    return register(client)


def create_key(client, node_id, *, point="1001", expires_at=None):
    grant = {"node_id": node_id, "can_write": False}
    if point is not None:
        grant.update(collector_id="101", tag_id=point)
    response = client.post("/api/api-keys", headers=ADMIN, json={
        "name": "stream-reader", "role": "viewer", "grants": [grant], "expires_at": expires_at,
    })
    assert response.status_code == 201, response.text
    return response.json()


def target(node_id, point="1001"):
    return {"node_id": node_id, "device_id": "101", "point_id": point}


def test_escaped_surrogate_credential_fails_closed(client):
    with client.websocket_connect('/api/v1/stream') as socket:
        socket.send_text(json.dumps({'type': 'authenticate', 'api_key': 'a' * 32 + '\ud800'}))
        assert_error(socket, 'AUTHENTICATION_FAILED')


def sample(client, node, value=26.5, point="1001"):
    node_id, auth = node
    response = client.post(f"/api/nodes/{node_id}/telemetry", headers=auth, json={
        "collector_id": "101", "tag_id": point, "name": "temperature", "value": value,
        "quality": "NORMAL", "observed_at": "2026-11-13T12:00:00Z",
    })
    assert response.status_code == 201, response.text
    return response.json()


@contextmanager
def subscribed(client, key, targets):
    with client.websocket_connect("/api/v1/stream") as socket:
        socket.send_json({"type": "authenticate", "api_key": key})
        socket.send_json({"type": "subscribe", "targets": targets})
        response = socket.receive_json()
        assert response == {"type": "subscribed", "spec_version": "1.0", "mode": "live", "targets": targets}
        yield socket


def assert_error(socket, code, close=1008):
    error = socket.receive_json()
    assert error["type"] == "error", error
    assert error["code"] == code, error
    with pytest.raises(WebSocketDisconnect) as failure:
        socket.receive_json()
    assert failure.value.code == close
    return error


def test_authorized_new_data_keeps_identity_value_and_time(client, node):
    key = create_key(client, node[0])
    with subscribed(client, key["api_key"], [target(node[0])]) as socket:
        stored = sample(client, node, value=30.0)
        event = socket.receive_json()
        assert event["type"] == "telemetry"
        assert event["spec_version"] == "1.0"
        assert event["event_id"] == str(stored["record_id"])
        assert event["node_id"] == node[0]
        assert event["device_id"] == "101" and event["point_id"] == "1001"
        assert type(event["value"]) is float and event["value"] == 30.0
        assert event["quality"] == "NORMAL"
        assert event["observed_at"] == stored["observed_at"]
        assert event["received_at"] == stored["received_at"]


def test_subscription_does_not_replay_history(client, node):
    old = sample(client, node, value=1.0)
    key = create_key(client, node[0])
    with subscribed(client, key["api_key"], [target(node[0])]) as socket:
        socket.send_json({"type": "ping"})
        assert socket.receive_json() == {"type": "pong"}
        new = sample(client, node, value=2.0)
        event = socket.receive_json()
        assert event["event_id"] != str(old["record_id"])
        assert event["event_id"] == str(new["record_id"])
        assert event["value"] == 2.0


def test_other_nodes_and_points_are_not_forwarded(client, node):
    other = register(client, "other-edge")
    key = create_key(client, node[0])
    with subscribed(client, key["api_key"], [target(node[0])]) as socket:
        sample(client, other, value=90.0)
        sample(client, node, value=91.0, point="1002")
        sample(client, node, value=27.0)
        assert socket.receive_json()["value"] == 27.0


@pytest.mark.parametrize("other_point", [False, True])
def test_any_unauthorized_target_rejects_entire_subscription(client, node, other_point):
    other = register(client, "denied-edge")
    key = create_key(client, node[0])
    denied = target(node[0], "1002") if other_point else target(other[0])
    with client.websocket_connect("/api/v1/stream") as socket:
        socket.send_json({"type": "authenticate", "api_key": key["api_key"]})
        socket.send_json({"type": "subscribe", "targets": [target(node[0]), denied]})
        assert_error(socket, "ACCESS_DENIED")


def test_bootstrap_admin_can_subscribe(client, node):
    with subscribed(client, ADMIN_TOKEN, [target(node[0])]) as socket:
        sample(client, node)
        assert socket.receive_json()["node_id"] == node[0]


@pytest.mark.parametrize("kind", ["unknown", "node"])
def test_unknown_and_edge_credentials_are_not_subscriber_credentials(client, node, kind):
    token = "test-unknown-key-" + "x" * 32 if kind == "unknown" else node[1]["Authorization"][7:]
    with client.websocket_connect("/api/v1/stream") as socket:
        socket.send_json({"type": "authenticate", "api_key": token})
        error = assert_error(socket, "AUTHENTICATION_FAILED")
        assert token not in json.dumps(error)


@pytest.mark.parametrize("action", ["revoke", "expire"])
def test_revocation_or_expiry_closes_even_an_idle_live_connection(client, node, settings, action):
    key = create_key(client, node[0])
    with subscribed(client, key["api_key"], [target(node[0])]) as socket:
        if action == "revoke":
            response = client.post(f"/api/api-keys/{key['key_id']}/revoke", headers=ADMIN)
            assert response.status_code == 200
        else:
            past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            with connect(settings.database_path) as db:
                db.execute("UPDATE api_keys SET expires_at=? WHERE key_id=?", (past, key["key_id"]))
        assert_error(socket, "AUTHENTICATION_FAILED")
    with client.websocket_connect("/api/v1/stream") as socket:
        socket.send_json({"type": "authenticate", "api_key": key["api_key"]})
        assert_error(socket, "AUTHENTICATION_FAILED")


@pytest.mark.parametrize("change", ["duplicate", "missing", "overflow", "too_many"])
def test_subscription_schema_is_strict(client, node, change):
    entry = target(node[0])
    entries = [entry]
    if change == "duplicate":
        entries = [entry, entry]
    elif change == "missing":
        entries = [{"node_id": node[0], "device_id": "101"}]
    elif change == "overflow":
        entries = [{**entry, "point_id": str(2**64)}]
    else:
        entries = [target(node[0], str(i)) for i in range(21)]
    with client.websocket_connect("/api/v1/stream") as socket:
        socket.send_json({"type": "authenticate", "api_key": ADMIN_TOKEN})
        socket.send_json({"type": "subscribe", "targets": entries})
        assert_error(socket, "INVALID_MESSAGE")


def test_missing_authentication_is_rejected(client, node):
    with client.websocket_connect("/api/v1/stream") as socket:
        socket.send_json({"type": "subscribe", "targets": [target(node[0])]})
        assert_error(socket, "INVALID_MESSAGE")


def test_authentication_timeout_releases_connection_slot(client, monkeypatch):
    monkeypatch.setattr(realtime, "AUTH_TIMEOUT_SECONDS", 0.1)
    with client.websocket_connect("/api/v1/stream") as socket:
        assert_error(socket, "HANDSHAKE_TIMEOUT")
    assert client.app.state.stream_connections.total == 0


def test_binary_and_oversized_first_messages_are_rejected(client):
    with client.websocket_connect("/api/v1/stream") as socket:
        socket.send_bytes(b"not-json")
        assert_error(socket, "INVALID_MESSAGE", 1003)
    with client.websocket_connect("/api/v1/stream") as socket:
        socket.send_text(" " * 4097)
        assert_error(socket, "MESSAGE_TOO_LARGE", 1009)


@pytest.mark.parametrize("url,headers", [
    ("/api/v1/stream?api_key=test-not-a-real-key", {}),
    ("/api/v1/stream", {"Origin": "https://untrusted.example"}),
])
def test_query_credentials_and_unapproved_origins_are_rejected(client, url, headers):
    with pytest.raises(WebSocketDisconnect) as failure:
        with client.websocket_connect(url, headers=headers):
            pytest.fail("Handshake should have been rejected")
    assert failure.value.code == 1008


def test_approved_origin_can_connect(client, node):
    with client.websocket_connect("/api/v1/stream", headers={"Origin": "http://127.0.0.1:18000"}) as socket:
        socket.send_json({"type": "authenticate", "api_key": ADMIN_TOKEN})
        socket.send_json({"type": "subscribe", "targets": [target(node[0])]})
        assert socket.receive_json()["type"] == "subscribed"


def test_connection_limit_and_disconnect_cleanup(client, node, monkeypatch):
    monkeypatch.setattr(realtime, "MAX_CONNECTIONS_PER_KEY", 1)
    key = create_key(client, node[0])
    with subscribed(client, key["api_key"], [target(node[0])]) as first:
        with client.websocket_connect("/api/v1/stream") as second:
            second.send_json({"type": "authenticate", "api_key": key["api_key"]})
            assert_error(second, "CONNECTION_LIMIT", 1013)
        first.send_json({"type": "ping"})
        assert first.receive_json() == {"type": "pong"}
    assert client.app.state.stream_connections.total == 0
    assert client.app.state.stream_connections.identities == {}
    with subscribed(client, key["api_key"], [target(node[0])]):
        assert client.app.state.stream_connections.total == 1


def test_repeated_connect_disconnect_reclaims_all_slots(client, node, monkeypatch):
    monkeypatch.setattr(realtime, 'MAX_CONNECTIONS', 1)
    for _ in range(20):
        with subscribed(client, ADMIN_TOKEN, [target(node[0])]):
            pass
        assert client.app.state.stream_connections.total == 0
        assert client.app.state.stream_connections.identities == {}


def test_global_limit_rejects_before_accept_without_leaking_slots(client, node, monkeypatch):
    monkeypatch.setattr(realtime, "MAX_CONNECTIONS", 1)
    with client.websocket_connect("/api/v1/stream") as first:
        with pytest.raises(WebSocketDisconnect) as failure:
            with client.websocket_connect("/api/v1/stream"):
                pytest.fail("Global limit must reject the second connection")
        assert failure.value.code == 1013
        first.send_json({"type": "authenticate", "api_key": ADMIN_TOKEN})
        first.send_json({"type": "subscribe", "targets": [target(node[0])]})
        assert first.receive_json()["type"] == "subscribed"
        assert client.app.state.stream_connections.total == 1
    assert client.app.state.stream_connections.total == 0


def test_slow_subscriber_does_not_block_another_subscriber(client, node, monkeypatch):
    original_send = WebSocket.send_json

    async def slow_send(socket, data, *args, **kwargs):
        if data.get("type") == "telemetry" and data.get("point_id") == "1001":
            await asyncio.sleep(1)
        return await original_send(socket, data, *args, **kwargs)

    monkeypatch.setattr(WebSocket, "send_json", slow_send)
    monkeypatch.setattr(realtime, "SEND_TIMEOUT_SECONDS", 0.1)
    key = create_key(client, node[0], point=None)
    with subscribed(client, key["api_key"], [target(node[0])]) as slow:
        with subscribed(client, key["api_key"], [target(node[0], "1002")]) as fast:
            sample(client, node, value=28.0)
            sample(client, node, value=29.0, point="1002")
            assert fast.receive_json()["value"] == 29.0
            assert_error(slow, "SLOW_CONSUMER", 1013)
            fast.send_json({"type": "ping"})
            assert fast.receive_json() == {"type": "pong"}


def test_close_is_attempted_even_when_error_frame_cannot_be_sent(client, node, monkeypatch):
    original_send = WebSocket.send_json

    async def blocked_send(socket, data, *args, **kwargs):
        if data.get("type") in {"telemetry", "error"}:
            await asyncio.sleep(1)
        return await original_send(socket, data, *args, **kwargs)

    monkeypatch.setattr(WebSocket, "send_json", blocked_send)
    monkeypatch.setattr(realtime, "SEND_TIMEOUT_SECONDS", 0.05)
    with subscribed(client, ADMIN_TOKEN, [target(node[0])]) as socket:
        sample(client, node)
        with pytest.raises(WebSocketDisconnect) as failure:
            socket.receive_json()
        assert failure.value.code == 1013
    assert client.app.state.stream_connections.total == 0


def test_unexpected_action_is_not_executed(client, node):
    with subscribed(client, ADMIN_TOKEN, [target(node[0])]) as socket:
        socket.send_json({"type": "write_tag", "value": 100})
        assert_error(socket, "INVALID_MESSAGE")


def test_control_message_flood_is_limited(client, node, monkeypatch):
    monkeypatch.setattr(realtime, "MAX_CONTROL_MESSAGES", 2)
    with subscribed(client, ADMIN_TOKEN, [target(node[0])]) as socket:
        for _ in range(2):
            socket.send_json({"type": "ping"})
            assert socket.receive_json() == {"type": "pong"}
        socket.send_json({"type": "ping"})
        assert_error(socket, "RATE_LIMIT")


def test_backlog_is_bounded_and_reports_a_gap(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        node = register(client)
        with connect(settings.database_path) as db:
            for index in range(realtime.MAX_BACKLOG + 1):
                db.execute("""INSERT INTO telemetry
                    (node_id, collector_id, tag_id, name, value_json, quality, observed_at, received_at)
                    VALUES (?, '101', '1001', 'temperature', ?, 'NORMAL', ?, ?)""",
                    (node[0], json.dumps(index), "2026-11-13T12:00:00Z", "2026-11-13T12:00:00Z"))
        with pytest.raises(realtime.StreamFailure) as failure:
            realtime.live_batch(settings.database_path, [realtime.StreamTarget(**target(node[0]))], 0)
        assert failure.value.code == "STREAM_GAP"
        assert failure.value.close_code == 1013
