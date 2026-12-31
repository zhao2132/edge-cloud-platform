"""Verify concurrency, durability and per-reading atomicity of the telemetry writer."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from app import alarm_store as alarms
from app import telemetry_writer as writer_module
from app.config import Settings
from app.database import connect, initialize
from app.main import create_app
from app.models import TelemetryCreate
from app.telemetry_writer import TelemetryUnavailable, TelemetryWriter


NODE = "8e958ff1-8d62-4734-8020-e53de145f50d"
TARGET = (NODE, "101", "1001")
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "telemetry-writer.sqlite3"
    initialize(database)
    alarms.initialize_alarms(database)
    with connect(database) as db:
        db.execute("INSERT INTO nodes (node_id,name,token_hash,created_at) VALUES (?,?,?,?)",
                   (NODE, "pump", "test", START.isoformat()))
    return database


def sample(sequence, value=None):
    return TelemetryCreate(collector_id="101", tag_id="1001", name="Temperature",
                           value=sequence if value is None else value, unit="°C", quality="NORMAL",
                           observed_at=START + timedelta(seconds=sequence))


def wait_for_queue(writer, count):
    """Observe the bounded queue while a deliberately gated insert holds the writer."""
    deadline = monotonic() + 5
    while writer._queue.qsize() < count and monotonic() < deadline:
        sleep(0.002)
    assert writer._queue.qsize() == count


def test_concurrent_acknowledgements_are_unique_and_already_committed(path):
    def upload(writer, sequence):
        receipt = writer.store(NODE, sample(sequence))
        with connect(path) as db:
            persisted = db.execute("SELECT * FROM telemetry WHERE record_id=?",
                                   (receipt["record_id"],)).fetchone()
        assert persisted is not None
        assert dict(persisted) == receipt
        assert json.loads(receipt["value_json"]) == sequence
        return receipt["record_id"]

    with TelemetryWriter(path) as writer:
        with ThreadPoolExecutor(max_workers=12) as pool:
            ids = list(pool.map(lambda sequence: upload(writer, sequence), range(48)))
    assert len(set(ids)) == 48
    with connect(path) as db:
        assert {json.loads(row[0]) for row in db.execute("SELECT value_json FROM telemetry")} == set(range(48))
        assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 48
        assert db.execute("SELECT last_seen_at FROM nodes WHERE node_id=?", (NODE,)).fetchone()[0] is not None
    writer.close()
    with pytest.raises(TelemetryUnavailable):
        writer.store(NODE, sample(49))


def test_acknowledgement_waits_for_commit(path, monkeypatch):
    inserted = Event()
    release = Event()
    original = writer_module.insert_reading

    def hold_insert(db, prepared):
        row = original(db, prepared)
        inserted.set()
        assert release.wait(timeout=5)
        return row

    monkeypatch.setattr(writer_module, "insert_reading", hold_insert)
    with TelemetryWriter(path) as writer:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(writer.store, NODE, sample(1))
            try:
                assert inserted.wait(timeout=5)
                assert not pending.done()
                with connect(path) as db:
                    assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 0
                    assert db.execute("SELECT last_seen_at FROM nodes").fetchone()[0] is None
            finally:
                release.set()
            receipt = pending.result(timeout=5)
        with connect(path) as db:
            assert db.execute("SELECT record_id FROM telemetry").fetchone()[0] == receipt["record_id"]


def test_queued_older_receipt_cannot_regress_a_newer_heartbeat(path, monkeypatch):
    newer = (START + timedelta(seconds=20)).isoformat()
    older = (START + timedelta(seconds=10)).isoformat()
    with connect(path) as db:
        db.execute("UPDATE nodes SET last_seen_at=? WHERE node_id=?", (newer, NODE))
    original = writer_module.prepare_reading

    def prepare_older(node_id, body, **kwargs):
        prepared = original(node_id, body, **kwargs)
        prepared["received_at"] = older
        return prepared

    monkeypatch.setattr(writer_module, "prepare_reading", prepare_older)
    with TelemetryWriter(path) as writer:
        assert writer.store(NODE, sample(1))["received_at"] == older
    with connect(path) as db:
        assert db.execute("SELECT last_seen_at FROM nodes WHERE node_id=?", (NODE,)).fetchone()[0] == newer


def test_failed_reading_rolls_back_only_its_telemetry_alarm_and_watermark(path, monkeypatch):
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        alarms.set_rule(db, *TARGET, high=30, recovery=28, unit="°C")

    started = Event()
    release = Event()
    original = writer_module.insert_reading

    def fail_one(db, prepared):
        row = original(db, prepared)
        stamp = datetime.fromisoformat(prepared["observed_at"])
        if stamp == START + timedelta(seconds=1):
            started.set()
            assert release.wait(timeout=5)
        if stamp == START + timedelta(seconds=2):
            # This sample has already inserted a row, updated the heartbeat and
            # recovered the alarm. All three effects must roll back together.
            raise RuntimeError("private injected failure")
        return row

    monkeypatch.setattr(writer_module, "insert_reading", fail_one)
    with TelemetryWriter(path, batch_size=8, batch_wait_seconds=0) as writer:
        with ThreadPoolExecutor(max_workers=3) as pool:
            opening = pool.submit(writer.store, NODE, sample(1, 31))
            try:
                assert started.wait(timeout=5)
                failed = pool.submit(writer.store, NODE, sample(2, 27))
                wait_for_queue(writer, 1)
                recovery = pool.submit(writer.store, NODE, sample(3, 28))
                wait_for_queue(writer, 2)
            finally:
                release.set()
            first = opening.result(timeout=5)
            with pytest.raises(RuntimeError):
                failed.result(timeout=5)
            last = recovery.result(timeout=5)

    with connect(path) as db:
        rows = db.execute("SELECT record_id,value_json,observed_at FROM telemetry ORDER BY record_id").fetchall()
        assert [(r["record_id"], json.loads(r["value_json"]), datetime.fromisoformat(r["observed_at"]))
                for r in rows] == [(first["record_id"], 31, START + timedelta(seconds=1)),
                                   (last["record_id"], 28, START + timedelta(seconds=3))]
        transitions = alarms.list_transitions(db, NODE, "1", [])
        assert [(r["status"], r["transition_id"], r["value"]) for r in transitions] == [
            ("ACTIVE", str(first["record_id"]), 31), ("RESOLVED", str(last["record_id"]), 28)]


def test_commit_failure_rejects_all_batch_receipts_then_recovers(path, monkeypatch):
    started = Event()
    release = Event()
    original = writer_module.insert_reading

    class CommitFault(sqlite3.Connection):
        commits = 0

        def commit(self):
            self.commits += 1
            if self.commits == 2:
                raise sqlite3.OperationalError("injected storage failure")
            super().commit()

    def open_faulty_connection(database):
        db = sqlite3.connect(database, timeout=10, factory=CommitFault)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def hold_first(db, prepared):
        row = original(db, prepared)
        if json.loads(prepared["value_json"]) == 1:
            started.set()
            assert release.wait(timeout=5)
        return row

    monkeypatch.setattr(writer_module, "open_connection", open_faulty_connection)
    monkeypatch.setattr(writer_module, "insert_reading", hold_first)
    with TelemetryWriter(path, batch_size=8, batch_wait_seconds=0) as writer:
        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(writer.store, NODE, sample(1))
            try:
                assert started.wait(timeout=5)
                failed_a = pool.submit(writer.store, NODE, sample(2))
                wait_for_queue(writer, 1)
                failed_b = pool.submit(writer.store, NODE, sample(3))
                wait_for_queue(writer, 2)
            finally:
                release.set()
            first.result(timeout=5)
            for failed in (failed_a, failed_b):
                with pytest.raises(RuntimeError):
                    failed.result(timeout=5)
        final = writer.store(NODE, sample(4))
        assert json.loads(final["value_json"]) == 4
    with connect(path) as db:
        assert [json.loads(row[0]) for row in db.execute(
            "SELECT value_json FROM telemetry ORDER BY record_id")] == [1, 4]


def test_bounded_queue_rejects_extra_requests_and_close_drains(path, monkeypatch):
    started = Event()
    release = Event()
    original = writer_module.insert_reading

    def hold_first(db, prepared):
        if json.loads(prepared["value_json"]) == 1:
            started.set()
            assert release.wait(timeout=5)
        return original(db, prepared)

    monkeypatch.setattr(writer_module, "insert_reading", hold_first)
    with TelemetryWriter(path, queue_capacity=1, batch_size=1, batch_wait_seconds=0) as writer:
        with ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(writer.store, NODE, sample(1))
            try:
                assert started.wait(timeout=5)
                second = pool.submit(writer.store, NODE, sample(2))
                wait_for_queue(writer, 1)
                rejected = pool.submit(writer.store, NODE, sample(3))
                with pytest.raises(TelemetryUnavailable):
                    rejected.result(timeout=2)
                closer = pool.submit(writer.close)
                assert not closer.done()
            finally:
                release.set()
            first.result(timeout=5)
            second.result(timeout=5)
            closer.result(timeout=5)
        with pytest.raises(TelemetryUnavailable):
            writer.store(NODE, sample(4))
    with connect(path) as db:
        assert [json.loads(row[0]) for row in db.execute(
            "SELECT value_json FROM telemetry ORDER BY record_id")] == [1, 2]


def test_startup_failure_does_not_leave_a_writer_accepting_requests(path, monkeypatch):
    def unavailable(_path):
        raise sqlite3.OperationalError("private injected connection error")

    monkeypatch.setattr(writer_module, "open_connection", unavailable)
    writer = TelemetryWriter(path)
    with pytest.raises(TelemetryUnavailable, match="could not start"):
        with writer:
            pass
    with pytest.raises(TelemetryUnavailable):
        writer.store(NODE, sample(1))
    writer.close()


def test_both_http_ingestion_routes_return_safe_503_for_unavailable_writer(tmp_path, monkeypatch):
    token = "telemetry-test-" + "x" * 32
    settings = Settings(admin_token=token, database_path=tmp_path / "api.sqlite3")
    admin = {"Authorization": f"Bearer {token}"}
    app = create_app(settings)
    with TestClient(app) as client:
        registration = client.post("/api/nodes", headers=admin, json={"name": "test"}).raise_for_status().json()
        node_id = registration["node_id"]
        node_headers = {"Authorization": f"Bearer {registration['node_token']}"}

        def reject(_node_id, _body, **kwargs):
            raise TelemetryUnavailable("private internal error detail")

        monkeypatch.setattr(app.state.telemetry_writer, "store", reject)
        body = sample(1).model_dump(mode="json")
        legacy = f"/api/nodes/{node_id}/telemetry"
        v1 = f"/api/v1/nodes/{node_id}/telemetry"
        v1_body = dict(body)
        v1_body["device_id"] = v1_body.pop("collector_id")
        v1_body["point_id"] = v1_body.pop("tag_id")
        v1_body["spec_version"] = "1.0"
        for route, payload in ((legacy, body), (v1, v1_body)):
            response = client.post(route, headers=node_headers, json=payload)
            assert response.status_code == 503
            assert response.json() == {"detail": "Telemetry storage temporarily unavailable"}
            assert client.post(route, json=payload).status_code == 401
        with connect(settings.database_path) as db:
            assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 0


def test_both_http_ingestion_routes_use_committed_records(tmp_path):
    """Both API generations retain response IDs and authorization under overlap."""
    token = "telemetry-test-" + "x" * 32
    settings = Settings(admin_token=token, database_path=tmp_path / "api.sqlite3")
    admin = {"Authorization": f"Bearer {token}"}
    with TestClient(create_app(settings)) as client:
        registration = client.post("/api/nodes", headers=admin, json={"name": "test"}).raise_for_status().json()
        node_id = registration["node_id"]
        node_headers = {"Authorization": f"Bearer {registration['node_token']}"}

        def post(sequence):
            body = sample(sequence).model_dump(mode="json")
            if sequence % 2:
                route = f"/api/nodes/{node_id}/telemetry"
            else:
                route = f"/api/v1/nodes/{node_id}/telemetry"
                body["device_id"] = body.pop("collector_id")
                body["point_id"] = body.pop("tag_id")
                body["spec_version"] = "1.0"
            response = client.post(route, headers=node_headers, json=body)
            assert response.status_code == 201
            event = response.json()
            assert event["value"] == sequence
            with connect(settings.database_path) as db:
                record_id = int(event.get("event_id", event.get("record_id")))
                row = db.execute("SELECT node_id,value_json FROM telemetry WHERE record_id=?",
                                 (record_id,)).fetchone()
                assert row is not None and row["node_id"] == node_id
                assert json.loads(row["value_json"]) == sequence
            return record_id

        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(post, range(24)))
        page = client.get(f"/api/v1/nodes/{node_id}/telemetry/history",
                          headers=admin, params={"limit": 100}).raise_for_status().json()
        assert not page["has_more"]
        assert [int(event["event_id"]) for event in page["events"]] == sorted(ids)
        assert {event["value"] for event in page["events"]} == set(range(24))
