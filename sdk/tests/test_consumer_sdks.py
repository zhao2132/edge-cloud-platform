"""Exercise both installed SDKs against one temporary cloud service on loopback."""

import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import threading
import time
from uuid import uuid4

import httpx
import pytest
import uvicorn

from app.config import Settings
from app.main import create_app
from edge_node_cloud import CloudClient, CloudError


@pytest.fixture
def live_cloud(tmp_path):
    admin = secrets.token_urlsafe(32)
    app = create_app(Settings(admin_token=admin, database_path=tmp_path / "test.sqlite3"))
    config = uvicorn.Config(app, ws="websockets-sansio", log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not worker.is_alive() or time.monotonic() >= deadline:
                    pytest.fail("Temporary cloud server failed to start")
                time.sleep(0.02)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as api:
                yield api, {"Authorization": f"Bearer {admin}"}
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive(), "Temporary cloud server failed to stop"


def test_two_languages_consume_one_event_and_enforce_scope(live_cloud):
    api, admin = live_cloud
    node = api.post("/api/nodes", headers=admin, json={"name": "simulator"}).raise_for_status().json()
    node_id = node["node_id"]
    # IDs beyond JavaScript's safe integer range must survive the whole trip as strings.
    device, point = "18446744073709551615", "9007199254740993"
    target = {"node_id": node_id, "device_id": device, "point_id": point}

    def key(role):
        grant = {"node_id": node_id, "collector_id": device, "tag_id": point, "can_write": role == "operator"}
        return api.post("/api/api-keys", headers=admin, json={
            "name": role, "role": role, "grants": [grant],
        }).raise_for_status().json()

    viewer, operator = key("viewer"), key("operator")
    base_url = str(api.base_url).rstrip("/")
    client = CloudClient(base_url, viewer["api_key"])
    assert [row["node_id"] for row in client.list_nodes()] == [node_id]
    command_id = str(uuid4())
    # Node's JSON.stringify sends 30; Python's json.dumps sends 30.0.
    command = dict(command_id=command_id, device_id=device, point_id=point, value=30.0, ttl_seconds=60)
    with pytest.raises(CloudError) as denied:
        client.create_command(node_id, **command)
    assert denied.value.status == 403

    with client.subscribe([target]) as stream:
        peer = subprocess.run(
            [os.environ.get("NODE_BINARY", "node"), str(Path(__file__).with_name("consumer.mjs"))],
            input=json.dumps({
                "url": base_url, "operatorKey": operator["api_key"], "nodeToken": node["node_token"],
                "target": target, "command": command,
            }),
            capture_output=True, text=True, timeout=25, check=False,
        )
        assert peer.returncode == 0, peer.stderr
        ts_event = json.loads(peer.stdout)
        assert stream.recv(timeout=5) == ts_event
        assert client.query_telemetry(node_id, device_id=device, point_id=point, limit=1) == [ts_event]
        assert client.query_telemetry(node_id, device_id=device, point_id=point, order_by="observed_at") == [ts_event]
        assert client.list_points(node_id) == [dict(device_id=device, point_id=point, name=ts_event["name"],
                                                   unit=ts_event["unit"])]
        assert client.get_command(node_id, command_id)["status"] == "PENDING"

        # Reusing the UUID across languages must return the same queued write.
        writer = CloudClient(base_url, operator["api_key"])
        assert writer.create_command(node_id, **command)["command_id"] == command_id
        all_commands = api.get(f"/api/nodes/{node_id}/commands", headers=admin).raise_for_status().json()
        assert [row["command_id"] for row in all_commands] == [command_id]

        api.post(f"/api/api-keys/{viewer['key_id']}/revoke", headers=admin).raise_for_status()
        with pytest.raises(CloudError) as ended:
            stream.recv(timeout=5)
        assert ended.value.code == "AUTHENTICATION_FAILED"
