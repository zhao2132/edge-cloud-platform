"""Run real gateway processes through an outage and a crash after cloud commit."""

from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from demo.run import cloud, request


ROOT = Path(__file__).resolve().parents[2]
CRASH_AFTER_COMMIT = """
import os, runpy, sys
from simulator.node import NodeClient
original = NodeClient.post
def lose_reply(self, route, body, expected=200):
    reply = original(self, route, body, expected)
    if route.endswith("/telemetry"):
        os._exit(73)
    return reply
NodeClient.post = lose_reply
runpy.run_module(sys.argv.pop(1), run_name="__main__")
"""


def queued(path):
    with closing(sqlite3.connect(path)) as db:
        return [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM telemetry_outbox ORDER BY sequence")]


@pytest.mark.parametrize("module", ["simulator", "simulator.bike"])
def test_disconnected_gateway_then_process_crash_after_commit(tmp_path, module):
    admin = secrets.token_urlsafe(32)
    database = tmp_path / "cloud.sqlite3"
    state = tmp_path / "gateway.sqlite3"
    settings = Settings(admin_token=admin, database_path=database)
    with TestClient(create_app(settings)) as api:
        node = api.post("/api/nodes", headers={"Authorization": "Bearer " + admin},
                        json={"name": "offline-test"}).raise_for_status().json()
    node_id = node["node_id"]

    def run_cycle(port, *, crash=False):
        env = dict(os.environ, CLOUD_NODE_ID=node_id, CLOUD_NODE_TOKEN=node["node_token"],
                   CLOUD_URL=f"http://127.0.0.1:{port}")
        launcher = ["-c", CRASH_AFTER_COMMIT] if crash else ["-m"]
        return subprocess.run([sys.executable, *launcher, module, "--state", str(state), "--once"],
                              cwd=ROOT, env=env, timeout=15, capture_output=True, text=True)

    # Reserve a real loopback port without listening, then bring up the cloud on that same port.
    with socket.socket() as offline:
        offline.bind(("127.0.0.1", 0))
        port = offline.getsockname()[1]
        for expected in (2, 4):
            failed = run_cycle(port)
            assert failed.returncode == 1 and f"Pending telemetry: {expected}" in failed.stderr
    saved = queued(state)
    assert len(saved) == 4 and len({row["sample_id"] for row in saved}) == 4
    with cloud(tmp_path, port, admin):
        crashed = run_cycle(port, crash=True)
        assert crashed.returncode == 73, crashed.stderr
        still_pending = queued(state)
        assert len(still_pending) == 6 and still_pending[:4] == saved
        path = f"/api/v1/nodes/{node_id}/telemetry/history"
        first = request(port, path, admin)["events"]
        assert len(first) == 1
        restarted = run_cycle(port)
        assert restarted.returncode == 0, restarted.stderr
        assert queued(state) == []
        history = request(port, path, admin)["events"]
        assert len(history) == 8 and history[0] == first[0]
        assert len({row["event_id"] for row in history}) == 8
        for original, event in zip(still_pending, history):
            assert all(event[key] == value for key, value in original.items() if key != "sample_id")
        with closing(sqlite3.connect(database)) as db:
            ids = [row[0] for row in db.execute("SELECT sample_id FROM telemetry ORDER BY record_id")]
            assert len(set(ids)) == 8 and ids[:6] == [row["sample_id"] for row in still_pending]
