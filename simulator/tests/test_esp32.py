"""Firmware, serial framing and safety checks independent of optional QEMU downloads."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from simulator.esp32.board import BoardError, SensorState, SerialBoard, open_board
from simulator.esp32.firmware import CoolingStation
from simulator.esp32.gateway import execute
from simulator.node import now


def command(**changes):
    deadline = now() + timedelta(minutes=1)
    fields = dict(collector_id="301", tag_id="1002", value=True, expires_at=deadline, result_due_at=deadline)
    return SimpleNamespace(**{**fields, **changes})


def test_firmware_keeps_reads_passive_and_speed_separate_from_switch():
    with open_board(qemu=False) as board:
        assert board.read() == SensorState(26.5, False, 0)
        warmed = [board.read(advance=True) for _ in range(6)]
        assert warmed[-1].temperature > 30 and warmed[-1].rpm == 0
        board.set_fan(True)
        assert board.read() == SensorState(warmed[-1].temperature, True, 0)
        cooling = [board.read(advance=True) for _ in range(8)]
        assert [sample.rpm for sample in cooling[:4]] == [600, 1200, 1800, 2400]
        assert cooling[-1].temperature <= 28
        board.set_fan(False)
        assert not board.read().fan and board.read().rpm == 2400
        assert [board.read(advance=True).rpm for _ in range(4)] == [1800, 1200, 600, 0]


@pytest.mark.parametrize("frame", ["", "E2 1 FAN 1", "E1 x FAN 1", "E1 1 FAN true", "E1 2 FAN 1 extra",
                                    "E1 3 TEMP 40", "E1 4 FAN 2", "E1 5 SAMPLE 1"])
def test_malformed_requests_leave_the_board_unchanged(frame):
    station = CoolingStation()
    assert station.handle(frame).endswith("ERROR")
    assert station.handle("E1 10 READ") == "E1 10 STATE 265 0 0"


@pytest.mark.parametrize("frame", [b"E1 0 STATE 265 1 600\n", b"E1 1 STATE 999 0 0\n",
                                    b"E1 1 STATE 265 true 600\n", b"E1 1 STATE 265 1 3000\n",
                                    b"E1 1 OK\n", b"E1 1 STATE 265 1 600 extra\n", b"x" * 64])
def test_stale_or_malformed_readback_is_never_accepted(frame):
    process = Mock()
    process.stdin.write.side_effect = len
    board = SerialBoard(process)
    board.buffer.extend(frame)
    with pytest.raises(BoardError):
        board.read()
    process.stdin.write.assert_called_once_with(b"E1 1 READ\n")


@pytest.mark.parametrize("changes,code", [
    ({"collector_id": "101"}, "TARGET_NOT_ALLOWED"), ({"tag_id": "1001"}, "TARGET_NOT_ALLOWED"),
    ({"tag_id": "1003"}, "TARGET_NOT_ALLOWED"), ({"value": 1}, "VALUE_NOT_ALLOWED"),
    ({"value": "true"}, "VALUE_NOT_ALLOWED"), ({"expires_at": now() - timedelta(seconds=1)}, "COMMAND_EXPIRED"),
    ({"result_due_at": now() - timedelta(seconds=1)}, "COMMAND_EXPIRED"),
])
def test_invalid_or_stale_command_never_reaches_serial_port(changes, code):
    board = Mock()
    result = execute(board, command(**changes))
    assert (result.status, result.code) == ("FAILED", code)
    assert not board.mock_calls


@pytest.mark.parametrize("failure,code", [("write", "WRITE_OUTCOME_UNKNOWN"),
                                           ("read", "READBACK_UNCONFIRMED"),
                                           ("mismatch", "READBACK_UNCONFIRMED")])
def test_uncertain_writes_are_not_retried(failure, code):
    board = Mock()
    if failure == "write":
        board.set_fan.side_effect = BoardError("timeout")
    elif failure == "read":
        board.read.side_effect = BoardError("timeout")
    else:
        board.read.return_value = SensorState(32, False, 0)
    result = execute(board, command())
    assert (result.status, result.code) == ("UNKNOWN", code)
    board.set_fan.assert_called_once_with(True)
