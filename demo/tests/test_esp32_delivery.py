"""Exercise a real loopback cloud and the same serial worker used by QEMU."""

import secrets
from unittest.mock import Mock
from uuid import uuid4

import pytest

from demo.run import cloud, request, running_demo
from demo.verify_esp32 import verify
from simulator.esp32.board import open_board
from simulator.esp32.gateway import cycle, gateway_state
from simulator.node import NodeClient, ProtocolError


def test_station_loop_with_host_firmware_and_real_cloud(tmp_path):
    with running_demo(tmp_path, interval=.15, management=True, esp32="host-test") as (demo, workers):
        assert demo.esp32_operator_key not in repr(demo)
        opened, closed = verify(demo, workers)
        assert opened > 30 and closed <= 28
    assert all(worker.poll() is not None for worker in workers)


@pytest.fixture
def station(tmp_path):
    admin = secrets.token_urlsafe(32)
    with cloud(tmp_path, 0, admin) as port, open_board(qemu=False) as board:
        node = request(port, "/api/nodes", admin, {"name": "isolated-station"})
        client = NodeClient(f"http://127.0.0.1:{port}", node["node_id"], node["node_token"])

        def api(route, body=None):
            return request(port, route.replace("{node}", client.node_id), admin, body)

        yield client, Mock(wraps=board), api, tmp_path / "esp32.sqlite3"


def fan_command(api, value=True):
    command = api("/api/nodes/{node}/commands", dict(command_id=str(uuid4()), collector_id="301",
                                                     tag_id="1002", value=value))
    return "/api/nodes/{node}/commands/" + command["command_id"]


def test_lost_cloud_receipt_and_offline_samples_survive_restart(station, monkeypatch):
    client, board, api, state = station
    target = fan_command(api)
    post = client.post

    def interrupted(path, body, expected=200):
        if path.endswith("/result"):
            post(path, body, expected)
            raise ProtocolError("lost acknowledgement after cloud commit")
        if path.endswith("/telemetry"):
            raise ProtocolError("connection still offline")
        return post(path, body, expected)

    with gateway_state(state, client) as (journal, queue), monkeypatch.context() as fault:
        fault.setattr(client, "post", interrupted)
        with pytest.raises(ProtocolError):
            cycle(client, board, journal, queue)
        assert queue.pending == 3 and len(journal.pending_results()) == 1
        fault.setattr(client, "post", Mock(side_effect=ProtocolError("offline")))
        with pytest.raises(ProtocolError):
            cycle(client, board, journal, queue)
        assert queue.pending == 6
    with gateway_state(state, client) as (journal, queue):
        cycle(client, board, journal, queue)
        assert queue.pending == 0 and journal.pending_results() == []
    board.set_fan.assert_called_once_with(True)
    assert api(target)["status"] == "SUCCEEDED"
    events = api("/api/v1/nodes/{node}/telemetry/history")["events"]
    assert len(events) == 9
    assert [event["value"] for event in events if event["point_id"] == "1003"] == [600, 1200, 1800]


def test_receipt_outage_does_not_suppress_live_cooling_samples(station, monkeypatch):
    client, board, api, state = station
    target = fan_command(api)
    post = client.post

    def delayed(path, body, expected=200):
        if path.endswith("/result"):
            raise ProtocolError("receipt service offline")
        return post(path, body, expected)

    with gateway_state(state, client) as (journal, queue):
        with monkeypatch.context() as fault:
            fault.setattr(client, "post", delayed)
            for _ in range(2):
                with pytest.raises(ProtocolError, match="receipt service"):
                    cycle(client, board, journal, queue)
            assert queue.pending == 0 and len(journal.pending_results()) == 1
            assert api(target)["status"] == "CLAIMED"
            assert len(api("/api/v1/nodes/{node}/telemetry/history")["events"]) == 6
        cycle(client, board, journal, queue)
        assert journal.pending_results() == [] and api(target)["status"] == "SUCCEEDED"
        board.set_fan.assert_called_once_with(True)


def test_crash_after_board_write_blocks_later_commands_without_rewriting(station, monkeypatch):
    client, board, api, state = station
    first = fan_command(api)
    with gateway_state(state, client) as (journal, queue):
        monkeypatch.setattr(journal, "finish", Mock(side_effect=InterruptedError("simulated crash")))
        with pytest.raises(InterruptedError):
            cycle(client, board, journal, queue)
    second = fan_command(api, False)
    with gateway_state(state, client) as (journal, queue):
        cycle(client, board, journal, queue)
        cycle(client, board, journal, queue)
    assert api(first)["status"] == "UNKNOWN"
    assert api(first)["result"]["code"] == "EXECUTION_INTERRUPTED"
    assert api(second)["status"] == "PENDING"
    board.set_fan.assert_called_once_with(True)
