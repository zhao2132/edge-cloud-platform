"""Two read-only edge sources share a cloud without sharing a device namespace."""
import secrets

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def bearer(token):
    return {"Authorization": "Bearer " + token}


def test_industrial_and_bike_sources_share_protocol_and_preserve_scope(tmp_path):
    admin_token = secrets.token_urlsafe(32)
    settings = Settings(admin_token=admin_token, database_path=tmp_path / "interop.sqlite")
    with TestClient(create_app(settings)) as api:
        def register(name):
            return api.post("/api/nodes", headers=bearer(admin_token), json={"name": name}).raise_for_status().json()

        pump, bikes = register("Simulated pump"), register("Simulated bicycle gateway")
        # Both adapters chose device 101 and point 1001 for different measurements.
        samples = [
            (pump, "1001", "temperature", 26.5, "°C"),
            (bikes, "1001", "battery_level", 72, "%"),
            (bikes, "1002", "docked", True, None),
        ]
        targets = [{"node_id": node["node_id"], "device_id": "101", "point_id": point}
                   for node, point, *_ in samples]

        def reader(name, grants):
            response = api.post("/api/api-keys", headers=bearer(admin_token), json={
                "name": name, "role": "viewer", "grants": [{"node_id": t["node_id"], "collector_id": t["device_id"],
                                                           "tag_id": t["point_id"]} for t in grants],
            })
            return response.raise_for_status().json()["api_key"]

        common_reader = reader("Cross-site display", targets)
        bike_reader = reader("Bicycle availability display", targets[1:])
        with api.websocket_connect("/api/v1/stream") as stream:
            stream.send_json({"type": "authenticate", "api_key": common_reader})
            stream.send_json({"type": "subscribe", "targets": targets})
            ack = stream.receive_json()
            assert ack["type"] == "subscribed" and ack["targets"] == targets
            for node, point, name, value, unit in samples:
                payload = {
                    "spec_version": "1.0", "device_id": "101", "point_id": point, "name": name,
                    "value": value, "quality": "NORMAL", "observed_at": "2026-12-01T10:00:00Z",
                }
                if unit is not None:
                    payload["unit"] = unit
                path = "/api/v1/nodes/" + node["node_id"] + "/telemetry"
                uploaded = api.post(path, headers=bearer(node["node_token"]), json=payload)
                assert uploaded.status_code == 201
                live = stream.receive_json()
                assert live == uploaded.json()
                assert (live["node_id"], live["device_id"], live["point_id"]) == (node["node_id"], "101", point)
                assert (live["name"], live.get("unit"), type(live["value"]), live["value"]) == (name, unit, type(value), value)

        headers = bearer(bike_reader)
        visible = api.get("/api/nodes", headers=headers).raise_for_status().json()
        assert [node["node_id"] for node in visible] == [bikes["node_id"]]
        assert api.get(f"/api/v1/nodes/{pump['node_id']}/telemetry", headers=headers).status_code == 403
        bike_history = api.get(f"/api/v1/nodes/{bikes['node_id']}/telemetry", headers=headers).raise_for_status().json()
        assert [(event["name"], event["value"]) for event in bike_history] == [("docked", True), ("battery_level", 72)]
