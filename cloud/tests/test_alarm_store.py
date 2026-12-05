import json

import pytest

from app import alarm_store as alarms
from app.database import connect, initialize


NODE = "8e958ff1-8d62-4734-8020-e53de145f50d"
TARGET = (NODE, "101", "1001")


@pytest.fixture
def path(tmp_path):
    database = tmp_path / "cloud.sqlite3"
    initialize(database)
    alarms.initialize_alarms(database)
    with connect(database) as db:
        db.execute("INSERT INTO nodes (node_id,name,token_hash,created_at) VALUES (?,?,?,?)",
                   (NODE, "pump", "test", "2026-11-23T00:00:00+00:00"))
    return database


def configure(path, *, high=30, recovery=28, unit="°C"):
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        return alarms.set_rule(db, *TARGET, high=high, recovery=recovery, unit=unit)


def ingest(db, minute, value, *, quality="NORMAL", unit="°C"):
    timestamp = f"2026-11-23T01:{minute:02d}:00+00:00"
    result = db.execute("""INSERT INTO telemetry
        (node_id,collector_id,tag_id,name,value_json,quality,unit,observed_at,received_at)
        VALUES (?,?,?,'temperature',?,?,?,?,?)""", (*TARGET, json.dumps(value), quality, unit, timestamp, timestamp))
    row = db.execute("SELECT * FROM telemetry WHERE record_id=?", (result.lastrowid,)).fetchone()
    alarms.evaluate_reading(db, row)
    return str(result.lastrowid)


def test_boundary_order_quality_restarts_and_paging(path):
    with connect(path) as db:
        ingest(db, 2, 80)  # Predates the rule. Creating the rule must not replay this sample.
    configure(path)
    with connect(path) as db:
        ingest(db, 1, 70)
        ingest(db, 2, 80)
        ingest(db, 3, 30)
        ingest(db, 4, 33, quality="LOST")
        ingest(db, 5, 70, unit="°F")
        ingest(db, 6, "35")
        assert not alarms.list_incidents(db, NODE, "1", [])
        opened = ingest(db, 7, 31)
        ingest(db, 7, 20)  # Conflicting duplicate timestamp.
        ingest(db, 6, 20)
        ingest(db, 8, 32)
        ingest(db, 9, 29)
        ingest(db, 10, 20, quality="ERROR")
        ingest(db, 11, False)
        ingest(db, 12, 20, unit=None)
        assert [row["status"] for row in alarms.list_incidents(db, NODE, "1", [])] == ["ACTIVE"]
    alarms.initialize_alarms(path)  # Startup migration must preserve the open incident and cursor.
    with connect(path) as db:
        resolved = ingest(db, 13, 28)
        again = ingest(db, 14, 30.5)
        assert [row["transition_id"] for row in alarms.list_transitions(db, NODE, "1", [])] == [opened, resolved, again]
        page = alarms.list_transitions(db, NODE, "1", [], after=int(opened), limit=1)
        assert [(r["incident_id"], r["status"], r["value"]) for r in page] == [(opened, "RESOLVED", 28)]
        assert not alarms.list_incidents(db, NODE, "collector_id=? AND tag_id=?", ["101", "1002"])


def test_active_config_conflict_and_immutable_snapshots(path):
    rule = configure(path)
    with connect(path) as db:
        ingest(db, 2, 32)
    assert configure(path) == rule
    with pytest.raises(alarms.ActiveIncidentConflict):
        configure(path, high=35)
    with connect(path) as db:
        ingest(db, 3, 27)
    configure(path, high=35)
    with connect(path) as db:
        ingest(db, 4, 32)
        assert not alarms.list_incidents(db, NODE, "1", [], status="ACTIVE")
        resolved, = alarms.list_incidents(db, NODE, "1", [], status="RESOLVED")
        assert (resolved["high"], resolved["recovery"], resolved["resolved_value"]) == (30, 28, 27)
        transitions = alarms.list_transitions(db, NODE, "1", [])
        assert [r["high"] for r in transitions] == [30, 30]


def test_rule_watermark_is_specific_to_eligible_samples_and_current_unit(path):
    with connect(path) as db:
        ingest(db, 4, 17)
        ingest(db, 27, 200, unit="K")
        ingest(db, 28, 5, quality="ERROR")
        ingest(db, 29, "42")
        ingest(db, 30, True)
    configure(path)
    with connect(path) as db:
        ingest(db, 4, 43)
        assert not alarms.list_incidents(db, NODE, "1", [])
        ingest(db, 5, 43)
        ingest(db, 35, 27)
    configure(path, high=280, recovery=275, unit="K")
    with connect(path) as db:
        ingest(db, 27, 300, unit="K")
        assert not alarms.list_incidents(db, NODE, "1", [], status="ACTIVE")
        ingest(db, 28, 300, unit="K")
        reopened, = alarms.list_incidents(db, NODE, "1", [], status="ACTIVE")
        assert reopened["unit"] == "K" and reopened["opened_value"] == 300


def test_telemetry_alarm_and_watermark_rollback_together(path):
    configure(path)
    with pytest.raises(RuntimeError):
        with connect(path) as db:
            ingest(db, 7, 33)
            raise RuntimeError("Abort the telemetry transaction before commit")
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 0
        assert not alarms.list_transitions(db, NODE, "1", [])
        opened = ingest(db, 7, 33)
        assert alarms.list_transitions(db, NODE, "1", [])[0]["transition_id"] == opened


def test_precision_at_large_integer_boundary(path):
    high = 2**63
    configure(path, high=high, recovery=high-1)
    with connect(path) as db:
        ingest(db, 1, high)
        ingest(db, 2, high+1)
        ingest(db, 3, high-1)
        incident, = alarms.list_incidents(db, NODE, "1", [])
        assert (incident["high"], incident["opened_value"], incident["resolved_value"]) == (high, high+1, high-1)
