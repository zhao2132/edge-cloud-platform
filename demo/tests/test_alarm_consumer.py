"""Exercise triggered and recovered alarms through a separate SDK consumer process."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from uuid import uuid4

from edge_node_cloud import CloudClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "demo"))
from run import request, running_demo


def test_alarm_feed_resumes_after_recovery(tmp_path):
    admin = secrets.token_urlsafe(48)
    with running_demo(tmp_path, interval=0.15, admin_token=admin) as (demo, _):
        node = demo.node_id
        key = request(demo.port, "/api/api-keys", admin, {
            "name": "Writable simulator temperature", "role": "operator",
            "grants": [{"node_id": node, "collector_id": "101", "tag_id": "1001", "can_write": True}],
        })["api_key"]
        writer = CloudClient(demo.url, key)
        for value in (31, 32, 29, 28):
            cmd = str(uuid4())
            writer.create_command(node, command_id=cmd, device_id="101", point_id="1001", value=value)
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                if writer.get_command(node, cmd)["status"] == "SUCCEEDED":
                    history = writer.query_telemetry(node, device_id="101", point_id="1001", limit=1)
                    if history and history[0]["value"] == value:
                        break
                time.sleep(0.04)
            else:
                raise AssertionError(f"Simulator failed to report {value}")

        env = dict(os.environ, CLOUD_URL=demo.url, CLOUD_CONSUMER_KEY=demo.viewer_key)
        def collect(after):
            result = subprocess.run([sys.executable, str(ROOT / "consumers/alarm_log.py"),
                                     "--node", node, "--after", after], env=env, capture_output=True,
                                    timeout=10, check=True, text=True)
            return [json.loads(line) for line in result.stdout.splitlines()]
        opened, recovered = collect("0")
        assert [(e["status"], e["value"]) for e in (opened, recovered)] == [("ACTIVE", 31), ("RESOLVED", 28)]
        assert opened["incident_id"] == recovered["incident_id"]
        assert collect(opened["transition_id"]) == [recovered]
        assert collect(recovered["transition_id"]) == []
