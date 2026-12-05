"""Exercise the published wire examples across one independent edge and consumer."""
import json
from pathlib import Path
import re
import secrets

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


PROTOCOL = Path(__file__).resolve().parents[2] / "docs" / "protocol-v1.md"


def bearer(token):
    return {"Authorization": "Bearer " + token}


def test_protocol_document_examples_round_trip(tmp_path):
    examples = {
        name: json.loads(content) for name, content in re.findall(
            r"<!-- example: (\w+) -->\n```json\n(.*?)\n```", PROTOCOL.read_text(encoding="utf-8"), re.DOTALL
        )
    }
    assert set(examples) == {"telemetry", "authenticate", "subscribe", "command", "result"}
    admin = secrets.token_urlsafe(32)
    with TestClient(create_app(Settings(admin_token=admin, database_path=tmp_path / "contract.sqlite"))) as api:
        protocol = api.get("/api/v1/protocol").raise_for_status().json()
        sample = examples["telemetry"]
        assert protocol["spec_version"] == sample["spec_version"]
        node = api.post("/api/nodes", headers=bearer(admin), json={"name": "Independent edge"}).raise_for_status().json()
        edge = bearer(node["node_token"])
        node_id = node["node_id"]
        path = "/api/nodes/" + node_id
        api.post(path + "/heartbeat", headers=edge).raise_for_status()
        grant = {"node_id": node_id, "collector_id": sample["device_id"], "tag_id": sample["point_id"], "can_write": True}
        credential = api.post("/api/api-keys", headers=bearer(admin), json={
            "name": "Protocol consumer", "role": "operator", "grants": [grant],
        }).raise_for_status().json()["api_key"]
        consumer = bearer(credential)
        auth, subscription = examples["authenticate"], examples["subscribe"]
        assert auth["api_key"] == "<api_key>" and subscription["targets"][0]["node_id"] == "<node_id>"
        auth["api_key"] = credential
        subscription["targets"][0]["node_id"] = node_id
        history = f"/api/v1/nodes/{node_id}/telemetry"
        with api.websocket_connect(protocol["stream"]["url"]) as stream:
            stream.send_json(auth)
            stream.send_json(subscription)
            ack = stream.receive_json()
            assert ack["type"] == "subscribed" and ack["targets"] == subscription["targets"]
            uploaded = api.post(history, headers=edge, json=sample)
            assert uploaded.status_code == 201
            assert stream.receive_json() == uploaded.json()
        params = {"device_id": sample["device_id"], "point_id": sample["point_id"]}
        assert api.get(history, headers=consumer, params=params).json() == [uploaded.json()]

        write = examples["command"]
        commands = path + "/commands"
        created = api.post(commands, headers=consumer, json=write)
        assert created.status_code == 201 and created.json()["status"] == "PENDING"
        claimed = api.post(commands + "/claim", headers=edge).raise_for_status().json()["command"]
        assert claimed["command_id"] == write["command_id"] and claimed["status"] == "CLAIMED"
        command = commands + "/" + claimed["command_id"]
        reported = api.post(command + "/result", headers=edge, json=examples["result"]).raise_for_status().json()
        assert reported["status"] == "SUCCEEDED" and reported["result"]["observed_value"] == write["value"]
        assert api.get(command, headers=consumer).raise_for_status().json() == reported
        address = protocol["command_state"]["path"].format(node_id=node_id, **params)
        state = api.get(address, headers=consumer).raise_for_status().json()
        assert state == {"can_write": True, "blocked_by": None, "commands": [reported]}
