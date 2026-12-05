from pathlib import Path
import secrets
import sys
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run import request, running_demo


def test_two_live_adapters_and_operator_queue_after_review(tmp_path):
    admin = secrets.token_urlsafe(40)
    with running_demo(tmp_path, interval=.2, management=True, bike=True, example_unknown=True,
                      admin_token=admin) as (demo, workers):
        nodes = request(demo.port, "/api/nodes", demo.viewer_key)
        assert len(nodes) == 2 and all(node["is_online"] for node in nodes)
        bike = next(n["node_id"] for n in nodes if n["node_id"] != demo.node_id)
        bike_records = request(demo.port, f"/api/v1/nodes/{bike}/telemetry", demo.viewer_key)
        assert any(e["point_id"] == "1001" and e["unit"] == "%" and 0 <= e["value"] <= 100 for e in bike_records)
        assert any(e["point_id"] == "1002" and type(e["value"]) is bool for e in bike_records)

        point = f"/api/v1/nodes/{demo.node_id}/devices/101/points/1001/command-state"
        commands = f"/api/nodes/{demo.node_id}/commands"
        original = request(demo.port, point, demo.viewer_key)["blocked_by"]
        assert original
        key = request(demo.port, "/api/api-keys", admin, {
            "name": "Pump writer", "role": "operator", "grants": [
                {"node_id": demo.node_id, "collector_id": "101", "tag_id": "1001", "can_write": True},
            ],
        })["api_key"]
        submitted = request(demo.port, commands, key, {"command_id": str(uuid4()), "collector_id": "101",
                                                       "tag_id": "1001", "value": 32})
        assert submitted["status"] == "PENDING"
        request(demo.port, commands + "/" + original + "/release", admin, {
            "confirmed_no_execution_in_progress": True, "note": "Example receipt generator stopped.",
        })
        deadline = time.monotonic() + 10
        while True:
            following = request(demo.port, commands + "/" + submitted["command_id"], key)
            if following["status"] == "SUCCEEDED":
                break
            assert following["status"] in ("PENDING", "CLAIMED") and time.monotonic() < deadline
            time.sleep(.1)
        assert following["result"]["observed_value"] == 32
        old = request(demo.port, commands + "/" + original, key)
        assert old["status"] == "UNKNOWN" and old["released_at"]
        assert request(demo.port, point, key)["blocked_by"] is None
    assert all(worker.poll() is not None for worker in workers)
