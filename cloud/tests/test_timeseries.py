"""Storage contract tests. RUN_TIMESCALE_TESTS=1 adds a throwaway real database."""
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import os
import secrets
import subprocess
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app import main, realtime, telemetry_store, timeseries as ts
from app.browser_accounts import set_account
from app.config import Settings
from app.database import connect, initialize
from app.management import PREFIX
from app.models import TelemetryCreate


TOKEN = "local-history-admin-" + "x" * 32
ADMIN = {"Authorization": "Bearer " + TOKEN}
SAMPLE = dict(spec_version="1.0", device_id="301", point_id="1001", name="温度", value=32.5,
              quality="NORMAL", unit="°C", observed_at="2026-12-01T17:00:00.000001+08:00")


def register(client):
    node = client.post("/api/nodes", headers=ADMIN, json={"name": "cooling"}).raise_for_status().json()
    path = "/api/v1/nodes/" + node["node_id"]
    return path, {"Authorization": "Bearer " + node["node_token"]}


def test_dsn_is_explicit_and_private(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUD_ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv("CLOUD_TIMESCALE_DSN", "host=demo password=secret-value")
    settings = Settings.from_env()
    assert "secret-value" not in repr(settings) and "secret-value" in settings.timescale_dsn
    with pytest.raises(ValueError):
        replace(settings, timescale_dsn="  ")
    settings = Settings(TOKEN, tmp_path / "bound.db")
    initialize(settings.database_path)
    with connect(settings.database_path) as db:
        db.execute("INSERT INTO history_state(singleton,store_id,pending) VALUES(1,'paired',0)")
    with pytest.raises(ts.TelemetryUnavailable, match="original TimescaleDB"):
        ts.initialize_history(settings)


def test_storage_status_is_admin_only(tmp_path):
    settings = Settings(TOKEN, tmp_path / "control.db")
    origin = "https://example.test"
    url = PREFIX + "/history-storage"
    with TestClient(main.create_app(settings), base_url=origin) as client:
        path, _ = register(client)
        assert client.get(url, headers=ADMIN).status_code == 401
        for role in ("viewer", "operator", "admin"):
            grants = [] if role == "admin" else [{"node_id": path.split("/")[-1]}]
            set_account(settings.database_path, role, "test-fixture-password", role, grants)
            client.post(PREFIX + "/login", headers={"Origin": origin},
                        json={"username": role, "password": "test-fixture-password"}).raise_for_status()
            response = client.get(url)
            if role != "admin":
                assert response.status_code == 403
            else:
                assert response.headers["cache-control"] == "no-store"
                assert response.json() == dict(backend="sqlite", available=True, pending=0,
                                               capacity=None, archived_through=None)


def test_compaction_preserves_receipts_and_protects_alarm_and_stream(tmp_path, monkeypatch):
    settings = Settings(TOKEN, tmp_path / "control.db")
    monkeypatch.setattr(ts, "LIVE_CACHE", 1)
    monkeypatch.setattr(telemetry_store, "MAX_PENDING", 2)
    with TestClient(main.create_app(settings), base_url="https://example.test") as client:
        path, node_auth = register(client)
        route = path + "/telemetry"
        with connect(settings.database_path) as db:
            db.execute("INSERT INTO history_state(singleton,store_id,pending) VALUES(1,'test',0)")
        original = dict(SAMPLE, value=1, sample_id=str(uuid4()))
        first = client.post(route, headers=node_auth, json=original).raise_for_status().json()
        client.post(route, headers=node_auth, json=dict(SAMPLE, point_id="1002")).raise_for_status()
        assert client.post(route, headers=node_auth, json=SAMPLE).status_code == 503
        assert client.post(route, headers=node_auth, json=original).json() == first
        with connect(settings.database_path) as db:
            state = db.execute("SELECT * FROM history_state").fetchone()
            rows = db.execute("SELECT * FROM telemetry ORDER BY record_id").fetchall()
        ts._checkpoint(settings.database_path, state, rows)
        assert client.post(route, headers=node_auth, json=original).json() == first
        for changed in (True, 1.0, "1"):
            assert client.post(route, headers=node_auth, json=dict(original, value=changed)).status_code == 409
        with connect(settings.database_path) as db:
            assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 1
            assert db.execute("SELECT pending FROM history_state").fetchone()[0] == 0
        with pytest.raises(realtime.StreamFailure, match="cache expired"):
            realtime.live_batch(settings.database_path, [], 0)
        set_account(settings.database_path, "supervisor", "test-fixture-password", "admin")
        client.post(PREFIX + "/login", headers={"Origin": "https://example.test"},
                    json={"username": "supervisor", "password": "test-fixture-password"}).raise_for_status()
        points = client.get(PREFIX + "/nodes/" + path.split("/")[-1] + "/points").raise_for_status().json()
        assert [(p["point_id"], p["name"]) for p in points] == [("1001", "温度"), ("1002", "温度")]
        client.put(path + "/alarm-rules/301/1001", headers=ADMIN,
                   json={"high": 30, "recovery": 28, "unit": "°C"}).raise_for_status()
        # This high sample is older than the archived normal numeric watermark.
        client.post(route, headers=node_auth,
                    json=dict(SAMPLE, observed_at="2026-12-01T09:00:00Z")).raise_for_status()
        assert client.get(path + "/alarms", headers=ADMIN).json() == []


def test_failed_compaction_rolls_back_checkpoint_and_rows(tmp_path, monkeypatch):
    path = tmp_path / "rollback.db"
    initialize(path)
    with connect(path) as db:
        db.execute("INSERT INTO history_state(singleton,store_id,pending) VALUES(1,'test',1)")
        state = db.execute("SELECT * FROM history_state").fetchone()

    def fail(db, through):
        db.execute("INSERT INTO history_receipts VALUES('a','b',1,'now',X'01')")
        raise OSError("full disk")

    monkeypatch.setattr(ts, "_trim", fail)
    with pytest.raises(OSError):
        ts._checkpoint(path, state, [{"record_id": 1}])
    with connect(path) as db:
        assert dict(db.execute("SELECT * FROM history_state").fetchone()) == dict(state)
        assert db.execute("SELECT COUNT(*) FROM history_receipts").fetchone()[0] == 0


@pytest.fixture
def isolated_timescale():
    if os.getenv("RUN_TIMESCALE_TESTS") != "1":
        pytest.skip("Set RUN_TIMESCALE_TESTS=1 to start a disposable TimescaleDB container")
    import psycopg
    from psycopg.conninfo import make_conninfo

    root = Path(__file__).resolve().parents[2]
    init = root / "deployment" / "init_history.sql"
    password = secrets.token_urlsafe(36)
    env = dict(os.environ, POSTGRES_PASSWORD=secrets.token_urlsafe(36), TIMESCALE_APP_PASSWORD=password)
    container = subprocess.check_output([
        "docker", "run", "-d", "--rm", "-p", "127.0.0.1::5432",
        "-e", "POSTGRES_PASSWORD", "-e", "TIMESCALE_APP_PASSWORD", "-e", "POSTGRES_DB=edgecloud",
        "-e", "NO_TS_TUNE=true", "-e", "TIMESCALEDB_TELEMETRY=off",
        "-v", f"{init}:/docker-entrypoint-initdb.d/010_history.sql:ro",
        "timescale/timescaledb:2.32.3-pg17",
    ], env=env, text=True).strip()
    try:
        addr = subprocess.check_output(["docker", "port", container, "5432/tcp"], text=True).strip()
        assert addr.startswith("127.0.0.1:")
        dsn = make_conninfo(host="127.0.0.1", port=addr.split(":")[-1], user="edge_history",
                            password=password, dbname="edgecloud", connect_timeout=2)
        for _ in range(100):
            try:
                with psycopg.connect(dsn) as pg:
                    assert pg.execute("SELECT rolsuper FROM pg_roles WHERE rolname=current_user").fetchone() == (False,)
                break
            except psycopg.OperationalError:
                time.sleep(0.25)
        else:
            pytest.fail("Isolated TimescaleDB did not start")
        yield dsn
    finally:
        subprocess.run(["docker", "stop", "-t", "5", container], check=True, stdout=subprocess.DEVNULL)


def test_real_migration_recovery_and_scoped_pagination(isolated_timescale, tmp_path, monkeypatch):
    settings = Settings(TOKEN, tmp_path / "control.db")
    original = dict(SAMPLE, sample_id=str(uuid4()))
    with TestClient(main.create_app(settings)) as client:
        path, node_auth = register(client)
        route = path + "/telemetry"
        grant = {"node_id": path.split("/")[-1], "collector_id": "301", "tag_id": "1001"}
        key = client.post("/api/api-keys", headers=ADMIN,
                          json={"name": "scoped", "role": "viewer", "grants": [grant]}).raise_for_status().json()
        viewer = {"Authorization": "Bearer " + key["api_key"]}
        client.put(path + "/alarm-rules/301/1001", headers=ADMIN,
                   json={"high": 30, "recovery": 28, "unit": "°C"}).raise_for_status()
        first = client.post(route, headers=node_auth, json=original).raise_for_status().json()
        client.post(route, headers=node_auth, json=dict(SAMPLE, point_id="1002", value=True)).raise_for_status()
        initial = client.get(route + "/history", headers=viewer).json()
    settings = replace(settings, timescale_dsn=isolated_timescale)
    ts.initialize_history(settings)
    monkeypatch.setattr(ts, "LIVE_CACHE", 1)
    with monkeypatch.context() as patch:
        def interrupted(*_):
            raise OSError("crash after PostgreSQL commit")
        patch.setattr(ts, "_checkpoint", interrupted)
        with pytest.raises(OSError, match="crash"):
            ts.transfer_batch(settings)
    with connect(settings.database_path) as db:
        assert tuple(db.execute("SELECT pending,archived_through FROM history_state").fetchone()) == (2, 0)
        db.execute("UPDATE telemetry SET value_json='77' WHERE record_id=1")
    with pytest.raises(ts.TelemetryUnavailable, match="conflicting batch"):
        ts.transfer_batch(settings)
    with connect(settings.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 2
        db.execute("UPDATE telemetry SET value_json='32.5' WHERE record_id=1")

    @contextmanager
    def manual_transfer(config):
        ts.initialize_history(config)
        yield

    monkeypatch.setattr(main, "history_service", manual_transfer)
    with TestClient(main.create_app(settings)) as client:
        # New samples may arrive before retrying the interrupted batch.
        more = dict(SAMPLE, value="text\u0000原样", name="x\u0000y", observed_at="2026-12-01T09:00:00Z")
        client.post(route, headers=node_auth, json=more).raise_for_status()
        assert ts.transfer_batch(settings) == 3
        assert ts.transfer_batch(settings) == 0
        assert client.post(route, headers=node_auth, json=original).json() == first
        assert client.post(route, headers=node_auth, json=dict(original, value=33)).status_code == 409
        assert client.get(route + "/history", headers=viewer, params={"through": "1"}).json() == initial
        assert client.get(route, headers=viewer, params={"device_id": "301", "point_id": "1002"}).status_code == 403
        assert [r["value"] for r in client.get(route, headers=ADMIN).json()] == [more["value"], True, 32.5]
        late = dict(SAMPLE, value=27, observed_at="2026-12-01T09:01:00Z")
        client.post(route, headers=node_auth, json=late).raise_for_status()
        client.post(route, headers=node_auth, json=dict(late, point_id="1002")).raise_for_status()
        page = client.get(route + "/history", headers=viewer, params={"limit": 2}).raise_for_status().json()
        assert page["has_more"] and page["next_cursor"] == "3" and page["through"] == "4"
        assert [r["event_id"] for r in page["events"]] == ["1", "3"]
        assert [r["event_id"] for r in client.get(route, headers=viewer).json()] == ["4", "3", "1"]
        params = {"device_id": "301", "point_id": "1001", "order_by": "observed_at"}
        observed = client.get(route, headers=viewer, params=params).raise_for_status().json()
        assert [r["event_id"] for r in observed] == ["4", "1", "3"]
        top = client.get(route, headers=viewer, params=dict(params, limit=2)).json()
        assert top == observed[:2]
        assert ts.transfer_batch(settings) == 2
        tail = client.get(route + "/history", headers=viewer,
                          params={"after": page["next_cursor"], "through": page["through"]}).json()
        assert [r["event_id"] for r in tail["events"]] == ["4"] and not tail["has_more"]
        interval = {"observed_from": "2026-12-01T17:00:00+08:00",
                    "observed_before": "2026-12-01T09:00:00.000001Z"}
        filtered = client.get(route + "/history", headers=viewer, params=interval).raise_for_status().json()
        assert [r["event_id"] for r in filtered["events"]] == ["3"]
        assert [r["status"] for r in client.get(path + "/alarm-events", headers=viewer).json()] == [
            "ACTIVE", "RESOLVED"]
        legacy = client.get(route.replace("/v1/", "/"), headers=ADMIN).raise_for_status().json()
        assert [r["record_id"] for r in legacy] == [5, 4, 3, 2, 1]
    with ts.postgres(settings.timescale_dsn) as pg:
        row = pg.execute("""SELECT count(*) AS total,count(DISTINCT record_id) AS ids,
            count(DISTINCT time_bucket('1 minute',observed_at)) AS minutes FROM edge_history.telemetry""").fetchone()
        assert row == {"total": 5, "ids": 5, "minutes": 2}
    foreign = replace(settings, database_path=tmp_path / "foreign.db")
    initialize(foreign.database_path)
    with pytest.raises(ts.TelemetryUnavailable, match="volumes"):
        ts.initialize_history(foreign)
    with connect(foreign.database_path) as db:
        assert db.execute("SELECT * FROM history_state").fetchone() is None

    # Cross a real cache boundary and multiple batches. Keep keyed receipts
    # compact even after the original payloads have been removed from SQLite.
    monkeypatch.setattr(ts, "LIVE_CACHE", 1024)
    with connect(settings.database_path) as db:
        db.execute("BEGIN IMMEDIATE")
        for i in range(1100):
            body = TelemetryCreate(collector_id="301", tag_id="1003", name="rpm", unit="rpm",
                                   observed_at="2026-12-20T12:00:00Z", quality="NORMAL", value=i)
            prepared = telemetry_store.prepare_reading(grant["node_id"], body, sample_id=uuid4())
            telemetry_store.insert_reading(db, prepared)
            if i == 0:
                saved = prepared
    assert [ts.transfer_batch(settings) for _ in range(6)] == [256, 256, 256, 256, 76, 0]
    with connect(settings.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 1024
        assert telemetry_store.insert_reading(db, saved)["record_id"] == 6
    assert ts.history_status(settings) == dict(backend="timescaledb", available=True,
                                               pending=0, capacity=100000, archived_through="1105")
    with ts.postgres(settings.timescale_dsn) as pg:
        assert pg.execute("SELECT count(*) AS n FROM edge_history.telemetry").fetchone()["n"] == 1105
    with TestClient(main.create_app(settings)) as client:
        page = client.get(route + "/history", headers=ADMIN, params={"limit": 1000}).raise_for_status().json()
        assert [int(r["event_id"]) for r in page["events"]] == list(range(1, 1001))
        assert page["through"] == "1105" and page["has_more"]
        assert len(client.get(route, headers=viewer).raise_for_status().json()) == 3
        assert client.get(route, headers=viewer, params=params).json() == observed
        points = client.get(path + "/points", headers=viewer).raise_for_status().json()
        assert [p["point_id"] for p in points] == ["1001"]
        assert points[0]["name"] == SAMPLE["name"]
