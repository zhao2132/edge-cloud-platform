"""Durable v1 telemetry delivery shared by the edge processes. Standard library only."""

from datetime import datetime
import json
from uuid import uuid4


class DeliveryError(RuntimeError):
    """Safe to log without exposing the reading or the credential."""


class OutboxFull(DeliveryError):
    """The existing backlog is intact, but a new batch could not be stored."""


class TelemetryOutbox:
    """One producer per state file. Never hold a database lock during HTTP."""

    def __init__(self, db, origin, node_id, source, *, capacity=100_000):
        self.db = db
        self.node_id = str(node_id)
        self.capacity = capacity
        self.delivered = 0
        self.route = f"/api/v1/nodes/{self.node_id}/telemetry"
        identity = (origin, self.node_id, source)
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS outbox_identity (
                id INTEGER PRIMARY KEY CHECK(id=1), origin TEXT NOT NULL,
                node_id TEXT NOT NULL, source TEXT NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO outbox_identity VALUES (1,?,?,?)", identity)
            saved = db.execute("SELECT origin,node_id,source FROM outbox_identity WHERE id=1").fetchone()
            if tuple(saved) != identity:
                raise ValueError("Outbox belongs to a different cloud, node or source")
            db.execute("""CREATE TABLE IF NOT EXISTS telemetry_outbox (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)""")

    @property
    def pending(self):
        return self.db.execute("SELECT COUNT(*) FROM telemetry_outbox").fetchone()[0]

    def enqueue(self, readings):
        """Persist the complete sampling cycle with one stable ID per observation."""
        payloads = [(json.dumps(dict(reading, sample_id=str(uuid4())), allow_nan=False,
                                ensure_ascii=False),) for reading in readings]
        if not payloads:
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.pending + len(payloads) > self.capacity:
                raise OutboxFull("Telemetry queue full. New batch rejected, existing readings retained.")
            self.db.executemany("INSERT INTO telemetry_outbox(payload) VALUES (?)", payloads)

    def forward(self, readings, send):
        """Prefer storing first. A full queue must still be able to drain after reconnection."""
        try:
            self.enqueue(readings)
        except OutboxFull as full:
            try:
                sent = self.drain(send)
            except Exception as error:
                raise full from error
            self.enqueue(readings)
            return sent
        return self.drain(send)

    def drain(self, send, *, limit=32):
        """Commit each deletion only after a matching cloud receipt. Stop at the first error."""
        rows = self.db.execute("""SELECT sequence,payload FROM telemetry_outbox
            ORDER BY sequence LIMIT ?""", (limit,)).fetchall()
        for sequence, payload in rows:
            sample = json.loads(payload)
            ack = send(self.route, sample)
            if not self._matches(sample, ack):
                raise DeliveryError("Invalid telemetry acknowledgement. Reading retained.")
            with self.db:
                self.db.execute("DELETE FROM telemetry_outbox WHERE sequence=?", (sequence,))
            self.delivered += 1
        return len(rows)

    def _matches(self, sample, ack):
        if not isinstance(ack, dict):
            return False
        try:
            received = datetime.fromisoformat(ack["received_at"])
            event = ack["event_id"]
            return (received.utcoffset() is not None and isinstance(event, str)
                    and event.isascii() and event.isdecimal() and 0 < len(event) <= 19 and int(event) > 0
                    and ack["type"] == "telemetry" and ack["node_id"] == self.node_id
                    and ack.get("unit") == sample.get("unit")
                    and all(type(ack[key]) is type(value) and ack[key] == value
                            for key, value in sample.items()))
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
