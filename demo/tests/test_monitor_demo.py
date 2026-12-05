"""Run the real simulator and cloud with temporary identities and SQLite state."""
from pathlib import Path
import json
import secrets
import stat
import subprocess
import sys
import time
from uuid import uuid4

import pytest
from edge_node_cloud import CloudClient, CloudError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run import cloud, prepare_bluebird, request, running_demo


def test_demo_write_readback_live_stream_and_scope(tmp_path):
    admin = secrets.token_urlsafe(48)
    with running_demo(tmp_path, interval=0.5, admin_token=admin) as (demo, workers):
        viewer = CloudClient(demo.url, demo.viewer_key)
        assert any(n["is_online"] and n["node_id"] == demo.node_id for n in viewer.list_nodes())
        assert viewer.query_telemetry(demo.node_id, device_id="101", point_id="1001")[0]["value"] == 26.5
        write = dict(command_id=str(uuid4()), device_id="101", point_id="1001", value=30.0)
        with pytest.raises(CloudError) as forbidden:
            viewer.create_command(demo.node_id, **write)
        assert forbidden.value.status == 403
        operator = request(demo.port, "/api/api-keys", admin, {
            "name": "command test", "role": "operator", "grants": [
                {"node_id": demo.node_id, "collector_id": "101", "tag_id": "1001", "can_write": True}
            ],
        })
        target = {"node_id": demo.node_id, "device_id": "101", "point_id": "1001"}
        with viewer.subscribe([target]) as stream:
            issued = CloudClient(demo.url, operator["api_key"]).create_command(demo.node_id, **write)
            deadline = time.monotonic() + 10
            while True:
                current = viewer.get_command(demo.node_id, issued["command_id"])
                if current["status"] == "SUCCEEDED":
                    break
                assert current["status"] in ("PENDING", "CLAIMED")
                assert time.monotonic() < deadline
                time.sleep(0.1)
            assert current["result"]["code"] == "READBACK_MATCHED"
            assert current["result"]["observed_value"] == 30.0
            while True:
                remaining = deadline - time.monotonic()
                assert remaining > 0
                event = stream.recv(timeout=remaining)
                if event["value"] == 30.0:
                    break
            assert event["quality"] == "NORMAL"
            history = viewer.query_telemetry(demo.node_id, device_id="101", point_id="1001")
            assert event["event_id"] in [sample["event_id"] for sample in history]
    assert all(worker.poll() is not None for worker in workers)


def test_bluebird_uses_read_only_temp_identity_even_when_template_enables_writes(tmp_path, monkeypatch):
    template = tmp_path / "source.json"
    old_token = secrets.token_urlsafe(48)
    old_id = str(uuid4())
    template.write_text(json.dumps({
        "bluebird_url": "http://127.0.0.1:19167", "bluebird_credentials_file": "source-credentials.json",
        "cloud_url": "https://old-cloud.invalid", "cloud_node_id": old_id, "cloud_node_token": old_token,
        "enable_commands": True, "targets": [{"collector_id": "7", "tag_id": "9"}],
        "write_targets": [{"collector_id": "7", "tag_id": "9", "value_type": "boolean"}],
    }))
    original = template.read_bytes()

    def first_poll(args, **kwargs):
        assert args[-1] == "--once"
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", first_poll)
    admin = secrets.token_urlsafe(48)
    with cloud(tmp_path, 0, admin) as port:
        bridge_args, grants = prepare_bluebird(template, tmp_path, port, admin, {})
        private = Path(bridge_args[-1])
        cfg = json.loads(private.read_bytes())
        assert cfg["cloud_url"] == f"http://127.0.0.1:{port}"
        assert cfg["cloud_node_token"] != old_token and cfg["cloud_node_id"] != old_id
        assert cfg["enable_commands"] is False and cfg["write_targets"] == []
        assert Path(cfg["bluebird_credentials_file"]) == tmp_path / "source-credentials.json"
        assert grants == [{"node_id": cfg["cloud_node_id"], "collector_id": "7", "tag_id": "9"}]
        if sys.platform != "win32":
            assert stat.S_IMODE(private.stat().st_mode) == 0o600
        assert template.read_bytes() == original
