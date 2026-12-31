"""Durable transfer from the cloud's transaction log to TimescaleDB.

Only the SQLite checkpoint makes a PostgreSQL batch visible to API readers.
The checkpoint, pruning and receipt compaction are a single local transaction.
"""
from contextlib import contextmanager
from datetime import timezone
from hashlib import sha256
import json
import logging
from threading import Event, Thread
from uuid import uuid4

from app.database import connect


logger = logging.getLogger(__name__)
BATCH_SIZE = 256
LIVE_CACHE = 1024
MAX_PENDING = 100_000
FIELDS = ("record_id", "node_id", "collector_id", "tag_id", "name", "value_json", "quality",
          "observed_at", "received_at", "unit", "sample_id")


class TelemetryUnavailable(RuntimeError):
    """Storage cannot safely serve this operation."""


def fingerprint(row):
    # Keep type distinctions (true, 1, 1.0) and original Unicode. received_at
    # is assigned by the cloud and must never participate in retry matching.
    values = [row[key] for key in FIELDS if key not in ("record_id", "received_at")]
    return sha256(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()).digest()


@contextmanager
def postgres(dsn):
    # Standalone installations do not need libpq. Never expose a DSN, sample,
    # query parameters or the server's exception in a log or API response.
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        raise TelemetryUnavailable("Install the PostgreSQL driver from cloud/requirements.txt.") from None
    try:
        with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=4,
                             options="-c timezone=UTC -c statement_timeout=10000 -c lock_timeout=3000",
                             tcp_user_timeout=12000) as pg:
            yield pg
    except (psycopg.Error, ValueError, OSError):
        raise TelemetryUnavailable("TimescaleDB connection or transaction failed.") from None


def _remote_state(pg, state, *, lock=False):
    row = pg.execute("SELECT store_id, through_id FROM edge_history.checkpoint WHERE singleton"
                     + (" FOR UPDATE" if lock else "")).fetchone()
    if (not row or row["store_id"] != state["store_id"]
            or row["through_id"] < state["archived_through"]):
        raise TelemetryUnavailable("History volumes do not match. Restore the paired databases.")
    return row["through_id"]


def initialize_history(settings):
    """Bind one control database to one history volume, before starting ingestion."""
    with connect(settings.database_path) as db:
        db.execute("BEGIN IMMEDIATE")
        state = db.execute("SELECT * FROM history_state").fetchone()
        if not settings.timescale_dsn:
            if state:
                raise TelemetryUnavailable("This cloud requires its original TimescaleDB configuration.")
            return
        with postgres(settings.timescale_dsn) as pg:
            if not pg.execute("SELECT 1 FROM pg_extension WHERE extname='timescaledb'").fetchone():
                raise TelemetryUnavailable("The database requires the TimescaleDB extension.")
            pg.execute("""CREATE TABLE IF NOT EXISTS edge_history.checkpoint (
                singleton BOOLEAN PRIMARY KEY CHECK(singleton), store_id TEXT NOT NULL,
                through_id BIGINT NOT NULL)""")
            pg.execute("""CREATE TABLE IF NOT EXISTS edge_history.telemetry (
                record_id BIGINT NOT NULL, node_id TEXT NOT NULL, collector_id TEXT NOT NULL,
                tag_id TEXT NOT NULL, name JSON NOT NULL, value_json TEXT NOT NULL, quality TEXT NOT NULL,
                observed_at TIMESTAMPTZ NOT NULL, received_at TIMESTAMPTZ NOT NULL,
                unit JSON, sample_id TEXT, PRIMARY KEY(record_id,observed_at)
                ) WITH (tsdb.hypertable, tsdb.partition_column='observed_at',
                        tsdb.chunk_interval='7 days')""")
            if not pg.execute("""SELECT 1 FROM timescaledb_information.hypertables
                    WHERE hypertable_schema='edge_history' AND hypertable_name='telemetry'""").fetchone():
                raise TelemetryUnavailable("Expected a TimescaleDB hypertable.")
            pg.execute("""CREATE INDEX IF NOT EXISTS history_by_point ON edge_history.telemetry
                          (node_id,collector_id,tag_id,observed_at DESC,record_id)""")
            pg.execute("""CREATE INDEX IF NOT EXISTS history_by_event ON edge_history.telemetry
                          (node_id,record_id DESC)""")
            if not state:
                db.execute("""INSERT INTO history_state(singleton,store_id,pending)
                              SELECT 1,?,COUNT(*) FROM telemetry""", (str(uuid4()),))
                state = db.execute("SELECT * FROM history_state").fetchone()
            if not state["archived_through"]:
                pg.execute("""INSERT INTO edge_history.checkpoint VALUES(TRUE,%s,0)
                              ON CONFLICT DO NOTHING""", (state["store_id"],))
            remote = _remote_state(pg, state, lock=True)
            last = pg.execute(
                "SELECT COALESCE(MAX(record_id),0) AS last FROM edge_history.telemetry"
            ).fetchone()["last"]
            local = db.execute("SELECT COALESCE(MAX(record_id),0) FROM telemetry").fetchone()[0]
            if last != remote or remote > local:
                raise TelemetryUnavailable("Inconsistent history checkpoint. Check both volumes.")
            # Persist the identity first. If PostgreSQL commit fails on first
            # boot, the same identity can safely initialize an empty target.
            db.commit()


def _archive_values(row):
    # PostgreSQL TEXT cannot represent NUL. JSON strings preserve every
    # accepted name and unit, including escaped control characters.
    return tuple(json.dumps(row[key], ensure_ascii=False) if key in ("name", "unit")
                 and row[key] is not None else row[key] for key in FIELDS)


def _decoded(row):
    for key in ("observed_at", "received_at"):
        row[key] = row[key].astimezone(timezone.utc).isoformat()
    return row


def _transfer(pg, state, rows):
    remote = _remote_state(pg, state, lock=True)
    if remote > state["archived_through"]:
        # A crash after PostgreSQL COMMIT but before the local checkpoint.
        # Check every value before accepting the remote prefix. A conflicting
        # restore must never discard local data, even if record IDs match.
        stored = pg.execute("""SELECT * FROM edge_history.telemetry
            WHERE record_id > %s AND record_id <= %s ORDER BY record_id LIMIT %s""",
            (state["archived_through"], remote, len(rows) + 1)).fetchall()
        prefix = [row for row in rows if row["record_id"] <= remote]
        if not prefix or prefix[-1]["record_id"] != remote or [_decoded(r) for r in stored] != prefix:
            raise TelemetryUnavailable("Archive recovery found a conflicting batch.")
        rows = rows[len(prefix):]
    if rows:
        with pg.cursor() as cursor:
            cursor.executemany("""INSERT INTO edge_history.telemetry
                (record_id,node_id,collector_id,tag_id,name,value_json,quality,observed_at,received_at,unit,sample_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", map(_archive_values, rows))
        pg.execute("UPDATE edge_history.checkpoint SET through_id=%s WHERE singleton",
                   (rows[-1]["record_id"],))


def _trim(db, through):
    end = db.execute("""SELECT record_id FROM telemetry WHERE record_id<=?
                        ORDER BY record_id DESC LIMIT 1 OFFSET ?""", (through, LIVE_CACHE)).fetchone()
    if end is None:
        return
    # Compact only acknowledged rows. These summaries retain exactly the
    # information needed by keyed retries, point discovery and rule edits.
    rows = db.execute("SELECT * FROM telemetry WHERE record_id<=? ORDER BY record_id", (end[0],)).fetchall()
    db.executemany("INSERT INTO history_receipts VALUES(?,?,?,?,?)", (
        (r["node_id"], r["sample_id"], r["record_id"], r["received_at"], fingerprint(r))
        for r in rows if r["sample_id"] is not None))
    db.executemany("""INSERT INTO history_points VALUES(:node_id,:collector_id,:tag_id,:record_id,:name,:unit)
        ON CONFLICT(node_id,collector_id,tag_id) DO UPDATE SET
        record_id=excluded.record_id, name=excluded.name, unit=excluded.unit""", map(dict, rows))
    db.execute("""INSERT INTO history_numeric
        SELECT node_id,collector_id,tag_id,unit,MAX(observed_at) FROM telemetry
        WHERE record_id<=? AND unit IS NOT NULL AND quality='NORMAL'
        AND json_type(value_json) IN ('integer','real') GROUP BY node_id,collector_id,tag_id,unit
        ON CONFLICT(node_id,collector_id,tag_id,unit) DO UPDATE SET
        observed_at=MAX(history_numeric.observed_at,excluded.observed_at)""", (end[0],))
    db.execute("DELETE FROM telemetry WHERE record_id<=?", (end[0],))
    db.execute("UPDATE history_state SET trimmed_through=?", (end[0],))


def _checkpoint(path, state, rows):
    through = rows[-1]["record_id"]
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("""UPDATE history_state SET archived_through=?, pending=pending-?
            WHERE store_id=? AND archived_through=?""",
            (through, len(rows), state["store_id"], state["archived_through"]))
        if changed.rowcount != 1:
            raise TelemetryUnavailable("Another archiver changed the checkpoint.")
        _trim(db, through)


def transfer_batch(settings):
    with connect(settings.database_path) as db:
        db.execute("BEGIN")
        state = db.execute("SELECT * FROM history_state").fetchone()
        if not state["pending"]:
            return 0
        rows = [dict(r) for r in db.execute("""SELECT * FROM telemetry
            WHERE record_id>? ORDER BY record_id LIMIT ?""", (state["archived_through"], BATCH_SIZE))]
    if not rows:
        raise TelemetryUnavailable("Missing staging records.")
    # No SQLite write lock is held during network I/O.
    with postgres(settings.timescale_dsn) as pg:
        _transfer(pg, state, rows)
    _checkpoint(settings.database_path, state, rows)
    return len(rows)


def history_status(settings):
    """Only aggregate operational data. No credentials, endpoints or telemetry."""
    with connect(settings.database_path) as db:
        state = db.execute("SELECT * FROM history_state").fetchone()
    if not state:
        return dict(backend="sqlite", available=True, pending=0, capacity=None, archived_through=None)
    try:
        with postgres(settings.timescale_dsn) as pg:
            _remote_state(pg, state)
            pg.execute("SELECT 1 FROM edge_history.telemetry LIMIT 1")
    except TelemetryUnavailable:
        available = False
    else:
        available = True
    return dict(backend="timescaledb", available=available, pending=state["pending"],
                capacity=MAX_PENDING, archived_through=str(state["archived_through"]))


@contextmanager
def history_service(settings):
    initialize_history(settings)
    if not settings.timescale_dsn:
        yield
        return
    stop = Event()

    def run():
        delay = 0
        while not stop.wait(delay):
            try:
                count = transfer_batch(settings)
            except Exception:
                if delay < 1:
                    logger.warning("History transfer paused. Pending telemetry remains in local storage.")
                delay = min(30, max(1, delay * 2))
            else:
                if delay >= 1:
                    logger.info("History transfer resumed.")
                delay = 0 if count == BATCH_SIZE else 0.5

    worker = Thread(target=run, name="timescale-history", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


class HistorySnapshot:
    """Append-only history split at one SQLite snapshot's committed watermark."""

    def __init__(self, db, pg, through):
        self.db, self.pg, self.through = db, pg, through

    def maximum(self, where, args):
        recent = self.db.execute(f"SELECT MAX(record_id) FROM telemetry WHERE {where} AND record_id>?",
                                 [*args, self.through]).fetchone()[0]
        if recent is not None or self.pg is None:
            return recent or 0
        return self.pg.execute(f"""SELECT COALESCE(MAX(record_id),0) AS latest FROM edge_history.telemetry
            WHERE {where.replace('?', '%s')} AND record_id<=%s""", [*args, self.through]).fetchone()["latest"]

    def observations(self, where, args, limit):
        # Replay may interleave old and new observations across the archive boundary.
        # Take at most 'limit' from each side of this snapshot, then merge in UTC.
        params = [*args, self.through, limit]
        rows = [dict(row) for row in self.db.execute(f"""SELECT * FROM telemetry
            WHERE {where} AND record_id>? ORDER BY observed_at DESC,record_id DESC LIMIT ?""", params)]
        if self.pg is not None:
            archived = self.pg.execute(f"""SELECT * FROM edge_history.telemetry
                WHERE {where.replace('?', '%s')} AND record_id<=%s
                ORDER BY observed_at DESC,record_id DESC LIMIT %s""", params)
            rows.extend(_decoded(row) for row in archived)
            rows.sort(key=lambda r: (r["observed_at"], r["record_id"]), reverse=True)
        return rows[:limit]

    def page(self, where, args, limit, *, newest=False):
        # The two ID intervals are disjoint, so never overfetch or sort a
        # whole archive in Python. Only application-built SQL fragments enter.
        order = "DESC" if newest else "ASC"
        result = []
        sources = ("local", "archive") if newest else ("archive", "local")
        for source in sources:
            if len(result) == limit:
                break
            params = [*args, self.through, limit - len(result)]
            if source == "archive":
                if self.pg is None:
                    continue
                rows = self.pg.execute(f"""SELECT * FROM edge_history.telemetry
                    WHERE {where.replace('?', '%s')} AND record_id<=%s ORDER BY record_id {order} LIMIT %s""",
                    params)
                result.extend(_decoded(row) for row in rows)
            else:
                rows = self.db.execute(f"""SELECT * FROM telemetry WHERE {where} AND record_id>?
                    ORDER BY record_id {order} LIMIT ?""", params)
                result.extend(dict(row) for row in rows)
        return result


@contextmanager
def snapshot(db, settings):
    state = db.execute("SELECT * FROM history_state").fetchone()
    if not state or not state["archived_through"]:
        yield HistorySnapshot(db, None, 0)
        return
    with postgres(settings.timescale_dsn) as pg:
        pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        _remote_state(pg, state)
        yield HistorySnapshot(db, pg, state["archived_through"])
