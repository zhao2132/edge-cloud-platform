"""Check durable sequence reconciliation and scoped paginated replay."""

from contextlib import closing
import json
import sqlite3
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from demo.benchmark_load import DEVICE_ID, POINT_ID, NAME, UNIT, sample_body
from demo import benchmark_verify as verify


@pytest.fixture
def benchmark_data(tmp_path):
    nodes = [(str(uuid4()), "sample-secret-a"), (str(uuid4()), "sample-secret-b")]
    database = tmp_path / "benchmark.sqlite3"
    acks = []
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TABLE telemetry (
            record_id INTEGER PRIMARY KEY, node_id TEXT, collector_id TEXT, tag_id TEXT,
            name TEXT, value_json TEXT, quality TEXT, observed_at TEXT, unit TEXT
        )""")
        for sequence in range(2):
            for node_id, _ in nodes:
                cursor = db.execute("""INSERT INTO telemetry (
                    node_id,collector_id,tag_id,name,value_json,quality,observed_at,unit)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (node_id, DEVICE_ID, POINT_ID, NAME, json.dumps(sequence), "NORMAL",
                     sample_body(sequence)["observed_at"], UNIT))
                acks.append((node_id, sequence, str(cursor.lastrowid)))
    return database, nodes, acks


def test_storage_reconciles_all_record_ids_without_writing(benchmark_data):
    db, nodes, acks = benchmark_data
    original = db.read_bytes()
    result = verify.verify_storage(db, nodes, 2, acks)
    assert result["passed"] and result["sqlite_quick_check_ok"]
    assert result["attempted"] == result["stored"] == result["acknowledged"] == result["unique"] == 4
    assert all(result[key] == 0 for key in ("missing", "duplicate", "invalid", "unexpected",
                                            "ack_mismatches", "unacknowledged_commits", "wal_bytes"))
    assert result["database_bytes"] == len(original)
    assert db.read_bytes() == original
    assert all(node_id not in json.dumps(result) and token not in json.dumps(result) for node_id, token in nodes)


def test_storage_reports_duplicate_missing_and_unacknowledged_commits(benchmark_data):
    db, nodes, acks = benchmark_data
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("UPDATE telemetry SET quality='ERROR' WHERE record_id=4")
        connection.execute("""INSERT INTO telemetry (node_id,collector_id,tag_id,name,value_json,quality,observed_at,unit)
                              SELECT node_id,collector_id,tag_id,name,value_json,quality,observed_at,unit
                              FROM telemetry WHERE record_id=1""")
        connection.execute("""INSERT INTO telemetry (node_id,collector_id,tag_id,name,value_json,quality,observed_at,unit)
                              SELECT node_id,collector_id,'1002',name,value_json,quality,observed_at,unit
                              FROM telemetry WHERE record_id=2""")
    acks[2] = (*acks[2][:2], "999")
    result = verify.verify_storage(db, nodes, 2, acks)
    assert not result["passed"]
    assert result["stored"] == 6 and result["unique"] == 3 and result["missing"] == 1
    assert result["duplicate"] == result["invalid"] == result["unexpected"] == 1
    assert result["ack_mismatches"] == result["unacknowledged_commits"] == 2


@pytest.mark.parametrize("change", [
    "value_json='true'", "value_json='0.0'", "value_json='-1'", "value_json='malformed'",
    "observed_at='2026-01-01T00:00:00'", "observed_at='2026-01-01T00:00:03Z'",
    "unit='other'", "name='other'",
])
def test_storage_rejects_wrong_sequence_or_metadata(benchmark_data, change):
    db, nodes, acks = benchmark_data
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(f"UPDATE telemetry SET {change} WHERE record_id=1")
    result = verify.verify_storage(db, nodes, 2, acks)
    assert not result["passed"] and result["invalid"] == result["missing"] == result["ack_mismatches"] == 1


def test_history_replays_all_nodes_with_fixed_cursor_and_scoped_key(benchmark_data, monkeypatch):
    _, nodes, acks = benchmark_data
    queries = []
    grouped_events = {
        node_id: [dict(sample_body(sequence), node_id=node_id, event_id=event_id,
                       type="telemetry", received_at="2026-02-01T00:00:00Z")
                  for owner, sequence, event_id in acks if owner == node_id]
        for node_id, _ in nodes
    }

    def issue_key(port, path, token, body):
        assert (port, path, token) == (18080, "/api/api-keys", "admin-secret")
        assert body["role"] == "viewer"
        assert body["grants"] == [{"node_id": node_id, "collector_id": DEVICE_ID, "tag_id": POINT_ID}
                                   for node_id, _ in nodes]
        return {"api_key": "viewer-secret"}

    def page(client, method, path):
        assert method == "GET"
        parsed = urlsplit(path)
        node_id = parsed.path.split("/")[4]
        assert parsed.path == f"/api/v1/nodes/{node_id}/telemetry/history"
        params = {key: value[0] for key, value in parse_qs(parsed.query).items()}
        assert (params["device_id"], params["point_id"], params["limit"]) == (DEVICE_ID, POINT_ID, "1")
        rows = grouped_events[node_id]
        after = params["after"]
        upper = rows[-1]["event_id"]
        if after == "0":
            assert "through" not in params
            rows = rows[:1]
        else:
            assert params["through"] == upper and after == rows[0]["event_id"]
            rows = rows[1:]
        queries.append(node_id)
        cursor = rows[0]["event_id"]
        return {"events": rows, "next_cursor": cursor, "through": upper, "has_more": cursor != upper}

    monkeypatch.setattr(verify, "request", issue_key)
    monkeypatch.setattr(verify.CloudClient, "_request", page)
    result = verify.verify_history(18080, "admin-secret", nodes, 2, page_size=1, acks=acks)
    assert result["passed"]
    assert result["expected"] == result["retrieved"] == result["unique"] == 4
    assert result["pages_succeeded"] == result["pages_attempted"] == 4
    assert queries == [nodes[0][0]] * 2 + [nodes[1][0]] * 2
    assert result["page_latency_ms"]["p95"] >= 0
    assert all(secret not in json.dumps(result) for secret in ("admin-secret", "viewer-secret", "sample-secret"))


def test_history_detects_cross_page_duplicate_and_ack_mismatch(benchmark_data, monkeypatch):
    _, nodes, acks = benchmark_data
    monkeypatch.setattr(verify, "request", lambda *args: {"api_key": "viewer-secret"})

    def page(client, method, path):
        node_id = urlsplit(path).path.split("/")[4]
        # Both nodes report the same global event IDs, and the second reading
        # repeats sequence zero instead of sequence one.
        rows = [dict(sample_body(0), node_id=node_id, event_id=str(index), type="telemetry",
                     received_at="2026-02-01T00:00:00Z") for index in (1, 2)]
        return {"events": rows, "next_cursor": "2", "through": "2", "has_more": False}

    monkeypatch.setattr(verify.CloudClient, "_request", page)
    result = verify.verify_history(18080, "admin-secret", nodes, 2, acks=acks)
    assert not result["passed"] and result["missing"] == result["duplicate"] == result["event_id_duplicates"] == 2
    assert result["ack_mismatches"] > 0


def test_history_rejects_bad_cursor_and_bounds_faulty_pagination(benchmark_data, monkeypatch):
    _, nodes, _ = benchmark_data
    monkeypatch.setattr(verify, "request", lambda *args: {"api_key": "viewer-secret"})

    def bad_cursor(client, method, path):
        return {"events": [], "next_cursor": "1", "through": "9", "has_more": True}

    monkeypatch.setattr(verify.CloudClient, "_request", bad_cursor)
    result = verify.verify_history(18080, "admin-secret", nodes, 2)
    assert not result["passed"] and result["errors"] == {"INVALID_RESPONSE": 2}
    assert result["pages_attempted"] == 2 and result["pages_succeeded"] == 0 and result["missing"] == 4

    def overflowing(client, method, path):
        parsed = urlsplit(path)
        after = int(parse_qs(parsed.query)["after"][0])
        event_id = str(after + 1)
        event = dict(sample_body(0), node_id=parsed.path.split("/")[4], event_id=event_id,
                     type="telemetry", received_at="2026-02-01T00:00:00Z")
        return {"events": [event], "next_cursor": event_id, "through": "9", "has_more": True}

    monkeypatch.setattr(verify.CloudClient, "_request", overflowing)
    result = verify.verify_history(18080, "admin-secret", nodes, 2, page_size=1)
    assert not result["passed"] and result["errors"] == {"PAGE_LIMIT": 2}
    assert result["pages_attempted"] == result["pages_succeeded"] == 6


def test_history_key_setup_failure_is_sanitized(benchmark_data, monkeypatch):
    _, nodes, _ = benchmark_data
    def fail(*args):
        raise RuntimeError("secret request content")
    monkeypatch.setattr(verify, "request", fail)
    result = verify.verify_history(18080, "admin-secret", nodes, 2)
    assert not result["passed"] and result["errors"] == {"KEY_SETUP_FAILED": 1}
    assert result["pages_attempted"] == 0 and result["elapsed_seconds"] == 0
    assert result["page_latency_ms"]["p95"] is None and "secret" not in json.dumps(result)
