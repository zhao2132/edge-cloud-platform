"""Run real gateway processes through an outage and a crash after cloud commit."""

from contextlib import closing
from hashlib import sha256
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
from uuid import uuid4
import wave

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


CRASH_PROMPT = """
import os, runpy, sys
from simulator.node import NodeClient
point = sys.argv.pop(1)
original = NodeClient.post
def interrupt(self, route, body, expected=200):
    if point == "installed" and route.endswith("/result"):
        os._exit(75)
    reply = original(self, route, body, expected)
    if point == "claimed" and route.endswith("/claim") and reply.get("delivery"):
        os._exit(74)
    if point == "reported" and route.endswith("/result"):
        os._exit(76)
    return reply
NodeClient.post = interrupt
runpy.run_module("simulator.bike", run_name="__main__")
"""


def test_prompt_survives_crash_after_claim_install_and_result(tmp_path):
    admin = secrets.token_urlsafe(32)
    state = tmp_path / "bike.sqlite3"
    buffer = BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        stream.writeframes(bytes(range(256)) * 400)  # Larger than the JSON response limit.
    audio = buffer.getvalue()
    with cloud(tmp_path, 0, admin) as port:
        node = request(port, "/api/nodes", admin, {"name": "prompt-recovery"})
        base = "/api/v1/nodes/" + node["node_id"] + "/files/bike-prompt"
        env = dict(os.environ, CLOUD_NODE_ID=node["node_id"], CLOUD_NODE_TOKEN=node["node_token"],
                   CLOUD_URL=f"http://127.0.0.1:{port}")

        def run(point, expected):
            args = ["-c", CRASH_PROMPT, point] if point else ["-m", "simulator.bike"]
            result = subprocess.run([sys.executable, *args, "--state", str(state), "--once"],
                                    cwd=ROOT, env=env, timeout=15, capture_output=True, text=True)
            assert result.returncode == expected, result.stderr

        run(None, 0)
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request("PUT", base + "/" + str(uuid4()), audio,
                         {"Authorization": "Bearer " + admin, "Content-Type": "audio/wav"})
            assert conn.getresponse().status == 200
        run("claimed", 74)
        assert request(port, base, admin)["items"][0]["status"] == "CLAIMED"
        run("installed", 75)
        with closing(sqlite3.connect(state)) as db:
            assert db.execute("SELECT audio FROM bike_prompt").fetchone()[0] == audio
            assert db.execute("SELECT acknowledged FROM prompt_receipts").fetchall() == [(0,)]
            # Any subsequent install or replacement would trip this durable guard.
            db.execute("""CREATE TRIGGER prevent_reinstall BEFORE INSERT ON bike_prompt
                          BEGIN SELECT RAISE(ABORT, 'duplicate install'); END""")
        run("reported", 76)
        completed = request(port, base, admin)["items"]
        assert len(completed) == 1 and completed[0]["status"] == "APPLIED"
        assert completed[0]["attempts"] == 2 and completed[0]["sha256"] == sha256(audio).hexdigest()
        run(None, 0)
        assert request(port, base, admin)["items"] == completed
        with closing(sqlite3.connect(state)) as db:
            assert db.execute("SELECT acknowledged FROM prompt_receipts").fetchall() == [(1,)]
            assert db.execute("SELECT audio FROM bike_prompt").fetchone()[0] == audio
