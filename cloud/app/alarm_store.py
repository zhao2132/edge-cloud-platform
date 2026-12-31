"""Persist high-temperature rules and their transitions alongside accepted telemetry."""

from datetime import datetime
import json
import math

from app.database import connect


class ActiveIncidentConflict(ValueError):
    """An open incident must recover using the thresholds under which it opened."""


def initialize_alarms(path):
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS alarm_rules (
            node_id TEXT NOT NULL REFERENCES nodes(node_id), collector_id TEXT NOT NULL, tag_id TEXT NOT NULL,
            high_json TEXT NOT NULL, recovery_json TEXT NOT NULL, unit TEXT NOT NULL,
            last_observed_at TEXT, PRIMARY KEY (node_id, collector_id, tag_id))""")
        # The opening and closing samples each produce at most one transition. Their original
        # record IDs supply a stable cursor even if raw telemetry is pruned in the future.
        db.execute("""CREATE TABLE IF NOT EXISTS alarm_incidents (
            incident_id INTEGER PRIMARY KEY, node_id TEXT NOT NULL REFERENCES nodes(node_id),
            collector_id TEXT NOT NULL, tag_id TEXT NOT NULL, unit TEXT NOT NULL,
            high_json TEXT NOT NULL, recovery_json TEXT NOT NULL, opened_at TEXT NOT NULL,
            opened_value_json TEXT NOT NULL, resolved_record_id INTEGER UNIQUE,
            resolved_at TEXT, resolved_value_json TEXT,
            CHECK ((resolved_at IS NULL) = (resolved_value_json IS NULL)),
            CHECK ((resolved_at IS NULL) = (resolved_record_id IS NULL)))""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS alarm_one_active
            ON alarm_incidents(node_id, collector_id, tag_id) WHERE resolved_at IS NULL""")
        db.execute("CREATE INDEX IF NOT EXISTS alarm_node_open ON alarm_incidents(node_id, incident_id)")
        db.execute("""CREATE INDEX IF NOT EXISTS alarm_node_recovery
            ON alarm_incidents(node_id, resolved_record_id) WHERE resolved_record_id IS NOT NULL""")


def _number(value):
    # bool is an int subclass. JSON text preserves exact integers beyond SQLite's numeric range.
    return type(value) is int or (type(value) is float and math.isfinite(value))


TARGET = "node_id = ? AND collector_id = ? AND tag_id = ?"


def _rule_view(row):
    return dict(node_id=row["node_id"], device_id=row["collector_id"], point_id=row["tag_id"],
                high=json.loads(row["high_json"]), recovery=json.loads(row["recovery_json"]), unit=row["unit"])


def get_rule(db, node_id, device_id, point_id):
    row = db.execute(f"SELECT * FROM alarm_rules WHERE {TARGET}", (str(node_id), device_id, point_id)).fetchone()
    return _rule_view(row) if row is not None else None


def set_rule(db, node_id, device_id, point_id, *, high, recovery, unit):
    """Caller owns the write transaction. Editing a rule does not re-evaluate old samples."""
    if not (_number(high) and _number(recovery) and recovery < high):
        raise ValueError("Recovery must be a finite number below the upper threshold.")
    if not isinstance(unit, str) or not 1 <= len(unit.strip()) <= 32:
        raise ValueError("Expected a nonempty unit (up to 32 characters).")
    unit = unit.strip()
    target = (str(node_id), device_id, point_id)
    existing = get_rule(db, *target)
    if existing is not None:
        if (existing["high"], existing["recovery"], existing["unit"]) == (high, recovery, unit):
            return existing
        if db.execute(f"SELECT 1 FROM alarm_incidents WHERE {TARGET} AND resolved_at IS NULL", target).fetchone():
            raise ActiveIncidentConflict("Changing a rule requires its active incident to recover first.")
    # Telemetry timestamps are stored as UTC ISO strings by both ingestion routes. A duplicate
    # of a sample received before configuration must not suddenly open a new incident.
    latest = db.execute(f"""SELECT MAX(observed_at) FROM (
        SELECT MAX(observed_at) AS observed_at FROM telemetry WHERE {TARGET} AND unit=?
        AND quality='NORMAL' AND json_type(value_json) IN ('integer','real')
        UNION ALL SELECT observed_at FROM history_numeric WHERE {TARGET} AND unit=?
        )""", (*target, unit, *target, unit)).fetchone()[0]
    db.execute("""INSERT INTO alarm_rules
        (node_id,collector_id,tag_id,high_json,recovery_json,unit,last_observed_at)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(node_id,collector_id,tag_id) DO UPDATE SET
        high_json=excluded.high_json,recovery_json=excluded.recovery_json,unit=excluded.unit,
        last_observed_at=CASE WHEN excluded.unit != alarm_rules.unit OR alarm_rules.last_observed_at IS NULL OR
            excluded.last_observed_at > alarm_rules.last_observed_at THEN excluded.last_observed_at
            ELSE alarm_rules.last_observed_at END""",
               (*target, json.dumps(high), json.dumps(recovery), unit, latest))
    return get_rule(db, *target)


def evaluate_reading(db, row):
    """Evaluate inside the ingestion transaction, after inserting the telemetry row."""
    if row["quality"] != "NORMAL":
        return
    target = (row["node_id"], row["collector_id"], row["tag_id"])
    rule = db.execute(f"SELECT * FROM alarm_rules WHERE {TARGET}", target).fetchone()
    if rule is None or row["unit"] != rule["unit"]:
        return
    value = json.loads(row["value_json"])
    if not _number(value):
        return
    observed = row["observed_at"]
    previous = rule["last_observed_at"]
    if previous is not None and datetime.fromisoformat(observed) <= datetime.fromisoformat(previous):
        return
    db.execute(f"UPDATE alarm_rules SET last_observed_at=? WHERE {TARGET}", (observed, *target))
    if value > json.loads(rule["high_json"]):
        # An already-active target conflicts only with the partial unique index.
        db.execute("""INSERT INTO alarm_incidents
            (incident_id,node_id,collector_id,tag_id,unit,high_json,recovery_json,opened_at,opened_value_json)
            VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(node_id,collector_id,tag_id) WHERE resolved_at IS NULL
            DO NOTHING""", (row["record_id"], *target, rule["unit"], rule["high_json"],
                             rule["recovery_json"], observed, row["value_json"]))
    elif value <= json.loads(rule["recovery_json"]):
        db.execute(f"""UPDATE alarm_incidents SET resolved_record_id=?, resolved_at=?, resolved_value_json=?
            WHERE {TARGET} AND resolved_at IS NULL""", (row["record_id"], observed, row["value_json"], *target))


def list_rules(db, node_id, scope_sql, scope_args, *, limit=50):
    rows = db.execute(f"""SELECT * FROM alarm_rules WHERE node_id=? AND ({scope_sql})
        ORDER BY collector_id, tag_id LIMIT ?""", (str(node_id), *scope_args, limit))
    return [_rule_view(row) for row in rows]


def list_incidents(db, node_id, scope_sql, scope_args, *, status=None, limit=50):
    state_filter = {None: "", "ACTIVE": "AND resolved_at IS NULL", "RESOLVED": "AND resolved_at IS NOT NULL"}[status]
    rows = db.execute(f"""SELECT * FROM alarm_incidents WHERE node_id=? AND ({scope_sql}) {state_filter}
        ORDER BY incident_id DESC LIMIT ?""", (str(node_id), *scope_args, limit))
    return [dict(**_rule_view(row), incident_id=str(row["incident_id"]),
                 status="ACTIVE" if row["resolved_at"] is None else "RESOLVED",
                 opened_at=row["opened_at"], opened_value=json.loads(row["opened_value_json"]),
                 resolved_at=row["resolved_at"], resolved_value=json.loads(row["resolved_value_json"])
                 if row["resolved_at"] is not None else None) for row in rows]


def list_transitions(db, node_id, scope_sql, scope_args, *, after=0, limit=100):
    # The scope fragment is produced by point_filter, never supplied directly by a client.
    predicate = f"node_id=? AND ({scope_sql})"
    fields = "incident_id, node_id, collector_id, tag_id, high_json, recovery_json, unit"
    args = (str(node_id), *scope_args, int(after))
    rows = db.execute(f"""
        SELECT {fields}, incident_id AS cursor, 'ACTIVE' AS status, opened_at AS observed, opened_value_json AS val
        FROM alarm_incidents WHERE {predicate} AND incident_id > ?
        UNION ALL
        SELECT {fields}, resolved_record_id AS cursor, 'RESOLVED' AS status, resolved_at AS observed, resolved_value_json AS val
        FROM alarm_incidents WHERE {predicate} AND resolved_record_id > ?
        ORDER BY cursor LIMIT ?""", (*args, *args, limit))
    return [dict(**_rule_view(row), incident_id=str(row["incident_id"]), transition_id=str(row["cursor"]),
                 status=row["status"], observed_at=row["observed"], value=json.loads(row["val"])) for row in rows]
