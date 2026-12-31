"""One storage path for both protocols / 新旧数据入口共用持久化逻辑。"""
from datetime import datetime, timezone
import json

from fastapi import HTTPException

from app.database import connect
from app.alarm_store import evaluate_reading
from app.resource_scope import normalize_filter, point_filter, require_access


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
    if prepared["sample_id"] is not None:
        previous = db.execute("""SELECT * FROM telemetry
            WHERE node_id=:node_id AND sample_id=:sample_id""", prepared).fetchone()
        if previous is not None:
            # Compare canonical JSON so that e.g. true, 1 and 1.0 stay distinct.
            if any(previous[key] != value for key, value in prepared.items() if key != "received_at"):
                raise SampleConflict()
            return dict(previous)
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


def query_readings(settings, principal, node_id, limit, collector_id=None, tag_id=None):
    clause, args = reading_filter(principal, node_id, collector_id, tag_id)
    with connect(settings.database_path) as db:
        require_node_exists(db, node_id)
        return [dict(row) for row in db.execute(
            f'SELECT * FROM telemetry WHERE node_id=? AND {clause} ORDER BY record_id DESC LIMIT ?',
            [str(node_id), *args, limit])]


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
        latest = db.execute(
            f'SELECT MAX(record_id) FROM telemetry WHERE {scoped_where}', scoped_args).fetchone()[0] or 0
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
        rows = [dict(row) for row in db.execute(
            f'SELECT * FROM telemetry WHERE {page_where} ORDER BY record_id LIMIT ?',
            [*page_args, limit + 1])]
    has_more = len(rows) > limit
    rows = rows[:limit]
    # Skip filtered-out records only once the entire bounded window is exhausted.
    next_cursor = rows[-1]['record_id'] if has_more else through
    return rows, next_cursor, through, has_more
