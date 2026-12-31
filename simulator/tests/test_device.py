import copy
from datetime import timedelta
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from simulator.node import Device, NodeClient, ProtocolError, now, timestamp


class SimulatedCloud:
    def __init__(self, command):
        self.command = command
        self.results = []
        self.readings = []
        self.lose_reply = False
        self.claims = 0

    def post(self, route, body, expected=200):
        if route.endswith("/heartbeat"):
            return {}
        if route.endswith("/telemetry"):
            self.readings.append(body)
            return dict(body, node_id=self.command["node_id"], type="telemetry",
                        event_id=str(len(self.readings)), received_at=timestamp(now()))
        if route.endswith("/claim"):
            self.claims += 1
            return {"command": self.command if self.claims == 1 else None}
        if route.endswith("/result"):
            self.results.append(copy.deepcopy(body))
            if self.lose_reply:
                raise ProtocolError("lost result response")
            return dict(self.command, status=body["status"], result=body)
        raise AssertionError(route)


class DeviceTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "device.sqlite3"
        self.node = str(uuid4())
        self.origin = "http://127.0.0.1:18000"
        self.device = Device(self.path, self.origin, self.node)
        self.addCleanup(lambda: self.device.close())

    def command(self, **fields):
        t = now()
        command = dict(kind="write_tag", node_id=self.node, collector_id="101", tag_id="1001",
                       command_id=str(uuid4()), status="CLAIMED", result=None,
                       expires_at=timestamp(t + timedelta(minutes=1)), claimed_at=timestamp(t),
                       result_due_at=timestamp(t + timedelta(seconds=30)), value=30)
        return {**command, **fields}

    def test_lost_result_replays_identical_receipt_after_restart_before_new_claim(self):
        cloud = SimulatedCloud(self.command())
        cloud.lose_reply = True
        with self.assertRaises(ProtocolError):
            self.device.cycle(cloud)
        self.assertEqual(cloud.readings[0]["value"], 30)
        self.device.close()
        self.device = Device(self.path, self.origin, self.node)
        with self.assertRaises(ProtocolError):
            self.device.cycle(cloud)
        self.assertEqual(cloud.claims, 1)
        cloud.lose_reply = False
        self.device.cycle(cloud)
        self.assertEqual(cloud.claims, 2)
        self.assertEqual(len(cloud.results), 3)
        self.assertEqual(cloud.results, [cloud.results[0]] * 3)
        self.assertEqual(cloud.results[0]["code"], "READBACK_MATCHED")

    def test_register_update_rolls_back_if_receipt_commit_fails(self):
        self.device.db.execute("""CREATE TRIGGER fault BEFORE INSERT ON receipts
                                  BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        with self.assertRaises(sqlite3.DatabaseError):
            self.device.execute(self.command(value=60))
        self.assertEqual(self.device.temperature(), 26.5)
        self.assertEqual(self.device.db.execute("SELECT count(*) FROM receipts").fetchone()[0], 0)

    def test_repeated_claim_preserves_newer_value_and_old_receipt(self):
        first = self.command(value=30)
        self.device.execute(first)
        self.device.execute(self.command(value=31))
        self.device.execute(first)
        self.assertEqual(self.device.temperature(), 31)
        with self.assertRaises(ProtocolError):
            self.device.execute({**first, "value": 32})
        self.assertEqual(self.device.temperature(), 31)

    def test_only_allowed_current_numeric_temperature_commands_apply(self):
        cases = [
            (dict(value=True), "VALUE_NOT_ALLOWED"), (dict(value=126), "VALUE_NOT_ALLOWED"),
            (dict(value="34"), "VALUE_NOT_ALLOWED"), (dict(tag_id="1002"), "TARGET_NOT_ALLOWED"),
            (dict(result_due_at=timestamp(now() - timedelta(seconds=1))), "COMMAND_EXPIRED"),
            (dict(expires_at=timestamp(now() - timedelta(seconds=1))), "COMMAND_EXPIRED"),
        ]
        for fields, code in cases:
            with self.subTest(fields=fields):
                cloud = SimulatedCloud(self.command(**fields))
                self.device.cycle(cloud)
                self.assertEqual(cloud.results[0]["status"], "FAILED")
                self.assertEqual(cloud.results[0]["code"], code)
                self.assertEqual(self.device.temperature(), 26.5)
        with self.assertRaises(ProtocolError):
            self.device.execute(self.command(node_id=str(uuid4())))
        with self.assertRaises(ValueError):
            Device(self.path, self.origin, str(uuid4()))

    def test_simulator_enforces_credential_transport_origin(self):
        for url in ("http://factory.example", "http://localhost.example", "https://user:secret@example.com",
                    "https://example.com/?key=x", "https://example.com/subpath"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                NodeClient(url, self.node, "example")
        for url in (self.origin, "http://[::1]", "https://cloud.example"):
            self.assertEqual(NodeClient(url, self.node, "example").node_id, self.node)
