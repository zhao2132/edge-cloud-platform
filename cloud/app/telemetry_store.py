"""One storage path for both protocols / 新旧数据入口共用持久化逻辑。"""
from datetime import datetime, timezone
import json

from fastapi import HTTPException

from app.database import connect
from app.alarm_store import evaluate_reading
from app.resource_scope import normalize_filter, point_filter, require_access
from app.timeseries import MAX_PENDING, TelemetryUnavailable, fingerprint, snapshot


class SampleConflict(Exception):
    """A node reused a sample ID for different normalized telemetry."""


def prepare_reading(node_id, body, *, sample_id=None):
    """Serialize validated input before it enters the write queue."""
    return {
        "sample_id": str(sample_id) if sample_id is not None else None,
        "node_id": str(node_id), "collector_id": body.collector_id,
        "tag_id": body.tag_id, "name": body.name,
        "value_json": json.dumps(body.value, ensure_ascii=False, allow_nan=False),
        "quality": body.quality, "observed_at": body.observed_at.isoformat(),
        "received_at": datetime.now(timezone.utc).isoformat(), "unit": body.unit,
    }


def insert_reading(db, prepared):
    """Insert one reading and its alarm changes inside the caller's transaction."""
    state = db.execute("SELECT pending,trimmed_through FROM history_state").fetchone()
    if prepared["sample_id"] is not None:
        previous = db.execute("""SELECT * FROM telemetry
            WHERE node_id=:node_id AND sample_id=:sample_id""", prepared).fetchone()
        if previous is not None:
            # Compare canonical JSON so that e.g. true, 1 and 1.0 stay distinct.
            if any(previous[key] != value for key, value in prepared.items() if key != "received_at"):
                raise SampleConflict()
            return dict(previous)
        if state and state["trimmed_through"]:
            receipt = db.execute("""SELECT * FROM history_receipts
                WHERE node_id=:node_id AND sample_id=:sample_id""", prepared).fetchone()
            if receipt is not None:
                if fingerprint(prepared) != receipt["fingerprint"]:
                    raise SampleConflict()
                return dict(prepared, record_id=receipt["record_id"], received_at=receipt["received_at"])
    if state:
        if state["pending"] >= MAX_PENDING:
            raise TelemetryUnavailable("History queue is full.")
        db.execute("UPDATE history_state SET pending=pending+1")
    cursor = db.execute('''INSERT INTO telemetry
        (node_id,collector_id,tag_id,name,value_json,quality,observed_at,received_at,unit,sample_id)
        VALUES (:node_id,:collector_id,:tag_id,:name,:value_json,:quality,:observed_at,:received_at,:unit,:sample_id)''',
        prepared)
    advance_last_seen(db, prepared["node_id"], prepared["received_at"])
    row = dict(db.execute('SELECT * FROM telemetry WHERE record_id=?', (cursor.lastrowid,)).fetchone())
    evaluate_reading(db, row)
    return row


def advance_last_seen(db, node_id, received_at):
    # A queued reading or heartbeat may have arrived before a more recent one.
    db.execute('''UPDATE nodes SET last_seen_at=? WHERE node_id=?
        AND (last_seen_at IS NULL OR last_seen_at < ?)''', (received_at, node_id, received_at))


def reading_filter(principal, node_id, collector_id, tag_id):
    collector_id, tag_id = normalize_filter(collector_id, tag_id)
    require_access(principal, node_id, collector_id, tag_id)
    clause, args = point_filter(principal, node_id)
    if collector_id is not None:
        clause += ' AND collector_id=? AND tag_id=?'
        args += [collector_id, tag_id]
    return clause, args


def require_node_exists(db, node_id):
    if db.execute('SELECT 1 FROM nodes WHERE node_id=?', (str(node_id),)).fetchone() is None:
        raise HTTPException(404, 'Node not found')


def query_readings(settings, principal, node_id, limit, collector_id=None, tag_id=None, *, by_observation=False):
    clause, args = reading_filter(principal, node_id, collector_id, tag_id)
    if by_observation and collector_id is None:
        raise HTTPException(422, 'Observation ordering requires a device and point')
    with connect(settings.database_path) as db:
        db.execute('BEGIN')
        require_node_exists(db, node_id)
        with snapshot(db, settings) as history:
            if by_observation:
                return history.observations(f'node_id=? AND {clause}', [str(node_id), *args], limit)
            return history.page(f'node_id=? AND {clause}', [str(node_id), *args], limit, newest=True)


def query_history(settings, principal, node_id, limit, after, through=None,
                  collector_id=None, tag_id=None, observed_from=None, observed_before=None):
    """Read a bounded page in commit order; the cursor belongs to this resource/filter scope."""
    clause, args = reading_filter(principal, node_id, collector_id, tag_id)
    try:
        # Ingestion has stored canonical UTC ISO timestamps since v1's predecessor.
        start = observed_from.astimezone(timezone.utc).isoformat() if observed_from is not None else None
        end = observed_before.astimezone(timezone.utc).isoformat() if observed_before is not None else None
    except (ValueError, OverflowError):
        raise HTTPException(422, 'Observed time must be representable in UTC') from None
    if start is not None and end is not None and start >= end:
        raise HTTPException(422, 'observed_from must precede observed_before')
    with connect(settings.database_path) as db:
        # Both the high-water mark and the page read the same database snapshot.
        db.execute('BEGIN')
        require_node_exists(db, node_id)
        scoped_where = f'node_id=? AND {clause}'
        scoped_args = [str(node_id), *args]
        with snapshot(db, settings) as history:
            latest = history.maximum(scoped_where, scoped_args)
            if through is None:
                through = latest
            if not 0 <= after <= through <= latest:
                raise HTTPException(422, 'Cursor outside authorized history')

            page_where = f'{scoped_where} AND record_id>? AND record_id<=?'
            page_args = [*scoped_args, after, through]
            if start is not None:
                page_where += ' AND observed_at>=?'
                page_args.append(start)
            if end is not None:
                page_where += ' AND observed_at<?'
                page_args.append(end)
            rows = history.page(page_where, page_args, limit + 1)
    has_more = len(rows) > limit
    rows = rows[:limit]
    # Skip filtered-out records only once the entire bounded window is exhausted.
    next_cursor = rows[-1]['record_id'] if has_more else through
    return rows, next_cursor, through, has_more
