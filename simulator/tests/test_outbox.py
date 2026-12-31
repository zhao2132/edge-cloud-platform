"""Local queue durability, capacity, ordering and acknowledgement checks."""

from contextlib import closing
import json
import sqlite3
from uuid import uuid4
from unittest.mock import Mock

import pytest

from cloud.edge_outbox import DeliveryError, OutboxFull, TelemetryOutbox
from simulator.bike import cycle_once, readings
from simulator.node import ProtocolError


ORIGIN = "http://127.0.0.1:18080"
NODE = str(uuid4())


@pytest.fixture
def queue(tmp_path):
    with closing(sqlite3.connect(tmp_path / "outbox.sqlite3")) as db:
        yield TelemetryOutbox(db, ORIGIN, NODE, "bike", capacity=4)


def ack(body):
    return dict(body, node_id=NODE, type="telemetry", event_id="1", received_at="2026-12-08T10:00:00Z")


def pending(queue):
    return [json.loads(row[0]) for row in queue.db.execute(
        "SELECT payload FROM telemetry_outbox ORDER BY sequence")]


@pytest.mark.parametrize("field,value", [
    ("sample_id", str(uuid4())), ("node_id", str(uuid4())), ("device_id", "102"), ("point_id", "1001"),
    ("quality", "ERROR"), ("value", 1), ("unit", "%"), ("event_id", "0"), ("event_id", True),
    ("event_id", "001"), ("event_id", "9223372036854775808"),
    ("received_at", "no timezone"), ("type", "wrong"), ("observed_at", "2000-01-01T10:00:00Z"),
])
def test_bad_ack_keeps_unconfirmed_sample_and_stops_in_order(queue, field, value):
    queue.enqueue(readings(0) + readings(1))
    before = pending(queue)
    attempts = []

    def send(route, body):
        assert route == f"/api/v1/nodes/{NODE}/telemetry"
        assert not queue.db.in_transaction
        attempts.append(body)
        return ack(body) if len(attempts) == 1 else {**ack(body), field: value}

    with pytest.raises(DeliveryError):
        queue.drain(send)
    assert attempts == before[:2]
    assert pending(queue) == before[1:]
    assert queue.drain(lambda route, body: ack(body), limit=2) == 2
    assert pending(queue) == before[3:]


def test_full_queue_rejects_whole_batch_and_recovers_when_cloud_returns(queue):
    queue.enqueue(readings(0) + readings(1))
    original = pending(queue)
    with pytest.raises(OutboxFull):
        queue.enqueue(readings(2))
    assert pending(queue) == original
    delivered = []

    def send(route, body):
        delivered.append(body)
        return ack(body)

    assert queue.forward(readings(3), send) == 4
    assert delivered == original and queue.pending == 2
    assert queue.drain(send) == 2 and queue.pending == 0


def test_sampling_transaction_rolls_back_whole_cycle_on_local_error(queue):
    queue.db.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON telemetry_outbox
        WHEN (SELECT COUNT(*) FROM telemetry_outbox) > 0
        BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        queue.enqueue(readings(0))
    assert queue.pending == 0


def test_queue_cannot_be_reused_for_another_node_cloud_or_source(queue):
    queue.enqueue(readings(0))
    before = pending(queue)
    for identity in ((ORIGIN, str(uuid4()), "bike"), ("https://elsewhere.test", NODE, "bike"),
                     (ORIGIN, NODE, "pump")):
        with pytest.raises(ValueError):
            TelemetryOutbox(queue.db, *identity)
    assert pending(queue) == before


def test_telemetry_backpressure_keeps_bicycle_delivery_available(queue):
    cloud, prompt = Mock(node_id=NODE), Mock()
    cloud.post.side_effect = [{}, ProtocolError("telemetry unavailable")]
    with pytest.raises(ProtocolError, match="telemetry unavailable"):
        cycle_once(cloud, queue, 0, prompt)
    assert queue.pending == 2
    prompt.sync.assert_called_once_with(cloud)
