"""Bridge the board's local serial protocol to the authenticated cloud APIs."""

from contextlib import closing, contextmanager
import sqlite3

from bridge.journal import CommandJournal
from bridge.worker import CommandCycleResult, outcome, run_locked_cycle
from cloud.edge_outbox import TelemetryOutbox
from simulator.node import ProtocolError, now, publish, timestamp
from .board import BoardError


DEVICE = "301"
FAN = "1002"


def execute(board, command):
    if (command.collector_id, command.tag_id) != (DEVICE, FAN):
        return outcome("FAILED", "TARGET_NOT_ALLOWED")
    if type(command.value) is not bool:
        return outcome("FAILED", "VALUE_NOT_ALLOWED")
    if command.result_due_at is None or now() >= min(command.expires_at, command.result_due_at):
        return outcome("FAILED", "COMMAND_EXPIRED")
    try:
        board.set_fan(command.value)
    except BoardError:
        return outcome("UNKNOWN", "WRITE_OUTCOME_UNKNOWN")
    try:
        observed = board.read().fan
    except BoardError:
        return outcome("UNKNOWN", "READBACK_UNCONFIRMED")
    if observed is not command.value:
        return outcome("UNKNOWN", "READBACK_UNCONFIRMED", observed)
    return outcome("SUCCEEDED", "READBACK_MATCHED", observed)


def readings(state):
    observed = timestamp(now())
    points = (("1001", "Temperature", state.temperature, "°C"),
              (FAN, "cooling_fan", state.fan, None), ("1003", "fan_speed", state.rpm, "rpm"))
    return [dict(spec_version="1.0", device_id=DEVICE, point_id=point, name=name, value=value,
                 unit=unit, quality="NORMAL", observed_at=observed) for point, name, value, unit in points]


@contextmanager
def gateway_state(path, cloud):
    # Hold the lock for this board's lifetime so another worker cannot recover a live write.
    journal = CommandJournal(path, cloud.node_id)
    with journal.exclusive(), closing(sqlite3.connect(path)) as db:
        yield journal, TelemetryOutbox(db, cloud.origin, cloud.node_id, "esp32c3-cooling")


def cycle(cloud, board, journal, outbox):
    try:
        cloud.post(f"/api/nodes/{cloud.node_id}/heartbeat", {})
    except ProtocolError:
        outbox.enqueue(readings(board.read(advance=True)))
        raise
    # A delayed command acknowledgement must not stop cooling telemetry or
    # alarm recovery when the ingestion endpoint itself is still healthy.
    try:
        run_locked_cycle(journal, cloud.post, lambda command: execute(board, command), CommandCycleResult())
    finally:
        state = board.read(advance=True)
        publish(cloud, outbox, readings(state))
    return state
