"""Start an isolated local monitor with an independent simulated edge node."""

import argparse
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

import uvicorn

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "cloud"))
from app.config import Settings
from app.browser_accounts import set_account
from app.main import create_app


@dataclass(frozen=True)
class Demo:
    port: int
    node_id: str
    viewer_key: str = field(repr=False)
    admin_password: str | None = field(default=None, repr=False)
    observer_password: str | None = field(default=None, repr=False)
    maintenance_node_id: str | None = None
    maintenance_rows: int = 0
    esp32_node_id: str | None = None
    esp32_operator_key: str | None = field(default=None, repr=False)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


def request(port, path, token=None, body=None, *, method=None):
    """Use the demo's own loopback listener, including when a proxy is configured."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method or ("POST" if data is not None else "GET"), path, data, headers)
        response = conn.getresponse()
        payload = response.read()
        if not 200 <= response.status < 300:
            raise RuntimeError(f"Demo request {path} returned HTTP {response.status}")
        return json.loads(payload) if response.getheader("Content-Type", "").startswith("application/json") else payload
    finally:
        conn.close()


@contextmanager
def cloud(directory, port, admin):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        port = sock.getsockname()[1]
        settings = Settings(
            admin_token=admin, database_path=directory / "cloud.sqlite3",
            stream_allowed_origins=(f"http://127.0.0.1:{port}",),
        )
        server = uvicorn.Server(uvicorn.Config(
            create_app(settings), ws="websockets-sansio", log_level="warning", access_log=False,
            timeout_graceful_shutdown=3,
        ))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not worker.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("The local cloud did not start.")
                time.sleep(0.05)
            yield port
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            if worker.is_alive():
                raise RuntimeError("The local cloud did not shut down in time.")


def check_process(process):
    if process.poll() is not None:
        raise RuntimeError(f"Edge process stopped (exit {process.returncode}).")


@contextmanager
def edge_process(args, env, cwd):
    process = subprocess.Popen(
        [sys.executable, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        start_new_session=os.name == "posix",
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def prepare_bluebird(original, directory, port, admin, env):
    """Provision a separate read-only bridge instance inside the demo directory."""
    from bridge.config import BridgeConfig
    config = BridgeConfig.load(original.resolve())
    node = request(port, "/api/nodes", admin, {"name": "BlueBird · 边缘采集站"})
    values = config.model_dump(mode="json")
    values.update(cloud_url=f"http://127.0.0.1:{port}", cloud_node_id=node["node_id"],
                  cloud_node_token=node["node_token"], enable_commands=False, write_targets=[],
                  journal_path=str(directory / "bridge-journal.sqlite3"),
                  outbox_path=str(directory / "bridge-outbox.sqlite3"))
    private = directory / "bridge.json"
    with os.fdopen(os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        json.dump(values, out)
    args = ["-m", "bridge", "--config", str(private)]
    # First poll checks every configured point before showing the dashboard.
    try:
        first = subprocess.run([sys.executable, *args, "--once"], cwd=REPO/"cloud", env=env,
                               stdin=subprocess.DEVNULL, timeout=15 + (2 * len(config.targets) + 1) * config.timeout_seconds)
    except subprocess.TimeoutExpired:
        raise RuntimeError("BlueBird read timed out. Check the running instance and configured points.") from None
    if first.returncode != 0:
        raise RuntimeError("BlueBird read failed. Check the running instance, credentials and configured points.")
    grants = [{"node_id": node["node_id"], "collector_id": t.collector_id, "tag_id": t.tag_id} for t in config.targets]
    return args, grants


def seed_unknown_example(port, admin, node):
    """Exercise the wire procedure on the new demo pump, before its worker starts."""
    base = "/api/nodes/" + node["node_id"] + "/commands"
    command_id = str(uuid4())
    request(port, base, admin, {"command_id": command_id, "collector_id": "101",
                                "tag_id": "1001", "value": 27, "ttl_seconds": 60})
    claimed = request(port, base + "/claim", node["node_token"], {})["command"]
    if claimed is None or claimed["command_id"] != command_id:
        raise RuntimeError("The isolated example command was not claimed.")
    request(port, base + "/" + command_id + "/result", node["node_token"], {
        "status": "UNKNOWN", "code": "READBACK_UNCONFIRMED",
        "finished_at": datetime.now(timezone.utc).isoformat(),
    })


@contextmanager
def running_demo(directory, *, port=0, interval=1.0, admin_token=None, bluebird_config=None, management=False,
                 bike=False, example_unknown=False, maintenance_data=None, esp32=None):
    if esp32 not in (None, "qemu", "host-test"):
        raise ValueError("Unknown ESP32 runtime")
    admin = admin_token or secrets.token_urlsafe(48)
    with cloud(directory, port, admin) as port:
        try:
            request(port, "/monitor/")
            request(port, "/monitor/sdk/index.js")
        except RuntimeError as exc:
            raise RuntimeError("Monitor assets unavailable. From the repository root run "
                               "'npm --prefix sdk/typescript ci' and 'npm --prefix sdk/typescript run build'.") from exc
        node = request(port, "/api/nodes", admin, {"name": "模拟泵站 01 · Pump station"})
        node_id = node["node_id"]
        # Example configuration applies only to the temporary simulated station.
        request(port, f"/api/v1/nodes/{node_id}/alarm-rules/101/1001", admin,
                {"high": 30.0, "recovery": 28.0, "unit": "°C"}, method="PUT")
        env = {k: v for k, v in os.environ.items()
               if k in {"PATH", "HOME", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR"}}
        env["PYTHONIOENCODING"] = "utf-8"
        grants = [{"node_id": node_id, "collector_id": "101", "tag_id": point} for point in ("1001", "1002")]
        required_points = {node_id: {"1001", "1002"}}
        maintenance_node_id = None
        maintenance_rows = 0
        if maintenance_data is not None:
            from analytics.replay import replay_dataset
            from simulator.node import NodeClient

            historical = request(port, "/api/nodes", admin, {"name": "模拟泵站历史数据 · Maintenance dataset"})
            maintenance_node_id = historical["node_id"]
            dataset_client = NodeClient(f"http://127.0.0.1:{port}", maintenance_node_id, historical["node_token"])
            maintenance_rows = replay_dataset(dataset_client, maintenance_data)
            grants.append({"node_id": maintenance_node_id})
        if bike:
            bike_node = request(port, "/api/nodes", admin, {"name": "模拟共享单车站 · Bicycle station"})
            required_points[bike_node["node_id"]] = {"1001", "1002"}
            grants.extend({"node_id": bike_node["node_id"], "collector_id": "101", "tag_id": point}
                          for point in ("1001", "1002"))
        esp32_id = esp32_key = None
        if esp32:
            station = request(port, "/api/nodes", admin, {"name": "ESP32-C3 cooling station"})
            esp32_id = station["node_id"]
            required_points[esp32_id] = {"1001", "1002", "1003"}
            station_grants = [{"node_id": esp32_id, "collector_id": "301", "tag_id": point}
                              for point in sorted(required_points[esp32_id])]
            grants.extend(station_grants)
            request(port, f"/api/v1/nodes/{esp32_id}/alarm-rules/301/1001", admin,
                    {"high": 30, "recovery": 28, "unit": "°C"}, method="PUT")
            if management:
                esp32_key = request(port, "/api/api-keys", admin, {
                    "name": "ESP32 fan operator", "role": "operator",
                    "expires_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
                    "grants": [dict(grant, can_write=grant["tag_id"] == "1002") for grant in station_grants],
                })["api_key"]
        if example_unknown:
            seed_unknown_example(port, admin, node)
        if bluebird_config is not None:
            bridge_args, bridge_grants = prepare_bluebird(bluebird_config, directory, port, admin, env)
            grants.extend(bridge_grants)
        viewer = request(port, "/api/api-keys", admin, {
            "name": "Local monitor", "role": "viewer",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
            "grants": grants,
        })
        admin_password = observer_password = None
        if management:
            admin_password, observer_password = secrets.token_urlsafe(18), secrets.token_urlsafe(18)
            database = directory / "cloud.sqlite3"
            set_account(database, "admin", admin_password, "admin")
            set_account(database, "observer", observer_password, "viewer", [
                {"node_id": node_id, "collector_id": "101", "tag_id": "1001"},
            ])
        demo = Demo(port, node_id, viewer["api_key"], admin_password, observer_password,
                    maintenance_node_id, maintenance_rows, esp32_id, esp32_key)
        with ExitStack() as processes:
            workers = []
            if bluebird_config is not None:
                workers.append(processes.enter_context(edge_process(bridge_args, env, REPO / "cloud")))
            if bike:
                bike_env = dict(env, CLOUD_URL=demo.url, CLOUD_NODE_ID=bike_node["node_id"],
                                CLOUD_NODE_TOKEN=bike_node["node_token"])
                args = ["-m", "simulator.bike", "--state", str(directory / "bike.sqlite3"),
                        "--interval", str(interval)]
                workers.append(processes.enter_context(edge_process(args, bike_env, REPO)))
            if esp32:
                station_env = dict(env, PYTHONPATH=str(REPO / "cloud"), CLOUD_URL=demo.url,
                                   CLOUD_NODE_ID=esp32_id, CLOUD_NODE_TOKEN=station["node_token"])
                args = ["-m", "simulator.esp32", "--state", str(directory / "esp32.sqlite3"),
                        "--interval", str(interval)]
                if esp32 == "host-test":
                    args.append("--host-test")
                workers.append(processes.enter_context(edge_process(args, station_env, REPO)))
            sim_env = dict(env, CLOUD_URL=demo.url, CLOUD_NODE_ID=node_id, CLOUD_NODE_TOKEN=node["node_token"])
            sim_args = ["-m", "simulator", "--state", str(directory / "edge.sqlite3"), "--interval", str(interval)]
            workers.append(processes.enter_context(edge_process(sim_args, sim_env, REPO)))
            deadline = time.monotonic() + (30 if esp32 else 15)
            while True:
                for worker in workers:
                    check_process(worker)
                ready = []
                for identity, points in required_points.items():
                    events = request(port, f"/api/v1/nodes/{identity}/telemetry?limit=6", demo.viewer_key)
                    ready.append({row["point_id"] for row in events} >= points)
                if all(ready):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Simulator did not upload all expected points in time.")
                time.sleep(0.1)
            yield demo, workers


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="loopback port (default: choose a free port)")
    parser.add_argument("--bluebird-config", type=Path, help="also read the points in this existing bridge config")
    parser.add_argument("--management", action="store_true", help="create temporary admin and temperature observer logins")
    parser.add_argument("--bike", action="store_true", help="also start a bicycle gateway with unlock audio updates")
    parser.add_argument("--esp32", action="store_true", help="start a QEMU ESP32-C3 cooling station")
    parser.add_argument("--example-unknown", action="store_true", help="create one simulated unconfirmed pump receipt")
    parser.add_argument("--maintenance-data", type=Path, help="load a generated dataset into an isolated historical node")
    args = parser.parse_args()
    port = args.port
    if not 0 <= port <= 65535:
        parser.error("port must be between 0 and 65535")
    if args.example_unknown and not args.management:
        parser.error("--example-unknown requires --management to review its receipt.")
    if args.management and not sys.stdout.isatty():
        parser.error("Run --management in an interactive terminal to display the temporary passwords.")

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        with tempfile.TemporaryDirectory(prefix="edge-monitor-") as tmp:
            with running_demo(Path(tmp), port=port, bluebird_config=args.bluebird_config,
                              management=args.management, bike=args.bike, example_unknown=args.example_unknown,
                              maintenance_data=args.maintenance_data,
                              esp32="qemu" if args.esp32 else None) as (demo, workers):
                print(f"Dashboard: {demo.url}/monitor/", flush=True)
                print(f"Viewer API key: {demo.viewer_key}", flush=True)
                if args.management:
                    print(f"Management: {demo.url}/manage/", flush=True)
                    print(f"Administrator login: admin  Password: {demo.admin_password}", flush=True)
                    print(f"Temperature observer login: observer  Password: {demo.observer_password}", flush=True)
                if args.example_unknown:
                    print("Simulated unconfirmed receipt on pump 101/1001. Its example worker has stopped.", flush=True)
                if demo.maintenance_node_id:
                    print(f"Maintenance dataset node: {demo.maintenance_node_id}", flush=True)
                    print(f"Historical dataset uploaded: {demo.maintenance_rows} rows", flush=True)
                if demo.esp32_operator_key:
                    print(f"ESP32 fan operator key (2h): {demo.esp32_operator_key}", flush=True)
                    print("ESP32-C3: use the fan operator key for 301/1002 (Boolean). "
                          "Read 301/1001 for temperature and 301/1003 for rpm.", flush=True)
                if demo.esp32_operator_key:
                    print("Use the viewer key for all nodes or the ESP32 operator key for fan control. "
                          "Ctrl+C stops the demo.", flush=True)
                else:
                    print("Paste the viewer key into the dashboard. Ctrl+C stops the demo.", flush=True)
                while True:
                    for worker in workers:
                        check_process(worker)
                    time.sleep(1)
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError) as exc:
        print(f"Demo: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
