"""Command worker recovery / 验证崩溃、断网和并发时不会自动重写。"""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest
pytest.importorskip("bluebird_sdk", reason="Optional BlueBird SDK is supplied separately")

from pydantic import ValidationError

from app.command_models import CommandResult, CommandView
from bridge.commands import command_cycle, outcome
from bridge.config import BridgeConfig, BridgeError, WriteTarget
from bridge.journal import CommandJournal
from bridge.transport import command_client, edge_client


@pytest.fixture
def config(tmp_path):
    return BridgeConfig(
        bluebird_url="http://edge.test", bluebird_credentials_file=tmp_path / "credentials.json",
        cloud_url="http://cloud.test", cloud_node_id=uuid4(), cloud_node_token="test-node-" + "n" * 32,
        targets=[{"collector_id": "101", "tag_id": "1001"}], enable_commands=True,
        write_targets=[{"collector_id": "101", "tag_id": "1001", "value_type": "number",
                        "minimum": 0, "maximum": 100}], journal_path=tmp_path / "journal.sqlite3",
    )


def command(config, **changes):
    now = datetime.now(timezone.utc)
    data = dict(command_id=uuid4(), node_id=config.cloud_node_id, kind="write_tag", collector_id="101",
                tag_id="1001", value=30.0, ttl_seconds=60, status="CLAIMED", created_at=now,
                expires_at=now + timedelta(seconds=60), claimed_at=now,
                result_due_at=now + timedelta(seconds=60), result=None, result_received_at=None,
                released_at=None, release_note=None)
    data.update(changes)
    return CommandView(**data)


class Writer:
    def __init__(self):
        self.writes = []
        self.value = 26.5
        self.write_error = None
        self.read_error = None
        self.reply = {"success": True, "code": 200, "data": True}
        self.read_override = None
        self.quality = "NORMAL"

    def set_tag_value(self, collector_id, tag_id, value):
        self.writes.append((collector_id, tag_id, value))
        self.value = value
        if self.write_error:
            raise self.write_error
        return self.reply

    def get_tag_value(self, collector_id, tag_id):
        if self.read_error:
            raise self.read_error
        return {"success": True, "code": 200, "data": {
            "collectorId": collector_id, "tagId": tag_id, "name": "temperature",
            "value": self.value if self.read_override is None else self.read_override,
            "timeStamp": datetime.now(timezone.utc).isoformat(), "quality": self.quality, "state": self.quality,
        }}


class Cloud:
    def __init__(self, config, commands):
        self.config = config
        self.queue = list(commands)
        self.commands = {str(item.command_id): item for item in commands}
        self.claims = 0
        self.reports = []
        self.report_failures = 0
        self.bad_ack = False

    def __call__(self, url, token, path, body, **kwargs):
        assert token == self.config.cloud_node_token.get_secret_value()
        assert kwargs["expected_status"] == 200
        if path.endswith("/claim"):
            self.claims += 1
            return {"command": self.queue.pop(0).model_dump(mode="json") if self.queue else None}
        command_id = path.split("/")[-2]
        result = CommandResult.model_validate(body)
        self.reports.append(result)
        if self.report_failures:
            self.report_failures -= 1
            raise BridgeError("Cloud unavailable")
        acknowledged = self.commands[command_id].model_copy(update={
            "status": result.status, "result": result, "result_received_at": datetime.now(timezone.utc),
        }).model_dump(mode="json")
        if self.bad_ack:
            acknowledged["command_id"] = str(uuid4())
        return acknowledged


def test_defaults_do_not_grant_command_permission(config):
    old = config.model_dump()
    for key in ("enable_commands", "write_targets", "journal_path"):
        old.pop(key)
    legacy = BridgeConfig.model_validate(old)
    assert legacy.enable_commands is False and legacy.write_targets == []

    def never(*args, **kwargs):
        pytest.fail("Disabled commands must not access cloud, journal or devices.")
    result = command_cycle(legacy, None, send=never, journal_factory=never)
    assert result.executed == result.reported == 0 and not result.errors


@pytest.mark.parametrize("changes", [
    {"enable_commands": True, "write_targets": []}, {"enable_commands": "true"},
    {"write_targets": [{"collector_id": "101", "tag_id": "1001", "value_type": "number"}]},
    {"write_targets": [{"collector_id": "101", "tag_id": "1001", "value_type": "number",
                        "minimum": float("inf"), "maximum": 100}]},
])
def test_invalid_write_configuration_is_rejected(config, changes):
    values = config.model_dump()
    values.update(changes)
    with pytest.raises(ValidationError):
        BridgeConfig.model_validate(values)


def test_relative_journal_path_is_resolved_against_config_directory(config, tmp_path):
    values = config.model_dump(mode="json")
    values["cloud_node_token"] = config.cloud_node_token.get_secret_value()
    values["journal_path"] = "local/journal.sqlite3"
    path = tmp_path / "config.json"
    path.write_text(json.dumps(values))
    assert BridgeConfig.load(path).journal_path == tmp_path / "local/journal.sqlite3"


def test_read_client_remains_read_only_and_writer_has_no_retries(config):
    config.bluebird_credentials_file.write_text(json.dumps({"InstanceId": "test", "SecretKey": "test-secret"}))
    assert edge_client(config).scopes == ["read"]
    writer = command_client(config)
    assert writer.scopes == ["read", "write"] and writer.retry_count == 0
    config.enable_commands = False
    with pytest.raises(BridgeError):
        command_client(config)


def test_success_persists_before_reporting_and_never_repeats_same_command(config):
    cmd = command(config)
    cloud, writer = Cloud(config, [cmd, cmd]), Writer()
    first = command_cycle(config, writer, cloud)
    second = command_cycle(config, writer, cloud)
    assert first.executed == first.reported == 1 and not first.errors
    assert second.executed == 0 and not second.errors
    assert len(writer.writes) == 1
    assert cloud.reports[0].status == "SUCCEEDED" and cloud.reports[0].observed_value == 30.0
    if os.name == "posix":
        assert config.journal_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("changes,code", [
    ({"tag_id": "2002"}, "TARGET_NOT_ALLOWED"),
    ({"value": 101}, "VALUE_NOT_ALLOWED"), ({"value": -1}, "VALUE_NOT_ALLOWED"),
    ({"value": True}, "VALUE_NOT_ALLOWED"), ({"value": "30"}, "VALUE_NOT_ALLOWED"),
    ({"expires_at": datetime(2000, 1, 1, tzinfo=timezone.utc)}, "COMMAND_EXPIRED"),
    ({"result_due_at": datetime(2000, 1, 1, tzinfo=timezone.utc)}, "COMMAND_EXPIRED"),
])
def test_rejected_command_is_reported_without_any_device_write(config, changes, code):
    cmd = command(config, **changes)
    writer, cloud = Writer(), Cloud(config, [cmd])
    result = command_cycle(config, writer, cloud)
    assert not result.errors and writer.writes == []
    assert cloud.reports[0].status == "FAILED" and cloud.reports[0].code == code


@pytest.mark.parametrize("value_type,value,allowed", [
    ("integer", 30, True), ("integer", 30.0, False), ("integer", True, False),
    ("number", 30.0, True), ("number", "30", False),
    ("boolean", True, True), ("boolean", 1, False),
    ("string", "ready", True), ("string", 1, False),
])
def test_explicit_write_types_preserve_bool_and_string_boundaries(value_type, value, allowed):
    args = dict(collector_id="101", tag_id="1001", value_type=value_type)
    if value_type in {"integer", "number"}:
        args.update(minimum=0, maximum=100)
    assert WriteTarget(**args).permits(value) is allowed


def test_journal_failure_prevents_write_and_new_claim(config):
    writer = Writer()
    def fail(*args):
        raise BridgeError("Cannot initialize journal")
    def never(*args, **kwargs):
        pytest.fail("Must not claim without durable journal.")
    result = command_cycle(config, writer, never, journal_factory=fail)
    assert result.errors and writer.writes == []


def test_reservation_failure_prevents_device_write(config):
    class FailingReserve(CommandJournal):
        def reserve(self, command):
            raise BridgeError("Disk full before reservation")
    cmd, writer = command(config), Writer()
    result = command_cycle(config, writer, Cloud(config, [cmd]), journal_factory=FailingReserve)
    assert result.errors and writer.writes == []


@pytest.mark.parametrize("write_happened", [False, True])
def test_restart_with_started_record_reports_unknown_without_reexecution(config, write_happened):
    cmd = command(config)
    journal = CommandJournal(config.journal_path, config.cloud_node_id)
    assert journal.reserve(cmd)
    writer = Writer()
    if write_happened:
        writer.set_tag_value(101, 1001, 30.0)
    cloud = Cloud(config, [cmd])
    cloud.queue.clear()
    result = command_cycle(config, writer, cloud)
    assert result.reported == 1 and not result.errors
    assert len(writer.writes) == int(write_happened)
    assert cloud.reports[0].status == "UNKNOWN" and cloud.reports[0].code == "EXECUTION_INTERRUPTED"


def test_crash_after_write_before_result_commit_does_not_repeat(config):
    class ProcessCrash(BaseException):
        pass
    class CrashOnFinish(CommandJournal):
        def finish(self, *args):
            raise ProcessCrash()
    cmd, writer = command(config), Writer()
    cloud = Cloud(config, [cmd])
    with pytest.raises(ProcessCrash):
        command_cycle(config, writer, cloud, journal_factory=CrashOnFinish)
    assert len(writer.writes) == 1 and not cloud.reports
    recovered = command_cycle(config, writer, cloud)
    assert recovered.reported == 1 and len(writer.writes) == 1
    assert cloud.reports[0].code == "EXECUTION_INTERRUPTED"


def test_result_delivery_failure_retries_only_result_and_blocks_new_claim(config):
    cmd, writer = command(config), Writer()
    cloud = Cloud(config, [cmd])
    cloud.report_failures = 2
    first = command_cycle(config, writer, cloud)
    second = command_cycle(config, writer, cloud)
    assert first.errors and second.errors
    assert cloud.claims == 1 and len(writer.writes) == 1
    third = command_cycle(config, writer, cloud)
    assert not third.errors and third.reported == 1 and len(writer.writes) == 1
    assert cloud.reports[0].model_dump_json() == cloud.reports[1].model_dump_json() == cloud.reports[2].model_dump_json()


def test_same_id_different_payload_is_refused(config):
    cmd, writer = command(config), Writer()
    altered = cmd.model_copy(update={"value": 31.0})
    cloud = Cloud(config, [cmd, altered])
    cloud.commands[str(cmd.command_id)] = cmd
    assert not command_cycle(config, writer, cloud).errors
    result = command_cycle(config, writer, cloud)
    assert result.errors and len(writer.writes) == 1


@pytest.mark.parametrize("failure,code", [
    ("write", "WRITE_OUTCOME_UNKNOWN"), ("read", "READBACK_UNCONFIRMED"),
    ("mismatch", "READBACK_UNCONFIRMED"), ("bad_quality", "READBACK_UNCONFIRMED"),
])
def test_ambiguous_execution_is_unknown_and_not_automatically_written_again(config, failure, code):
    cmd, writer = command(config), Writer()
    if failure == "write": writer.write_error = TimeoutError("secret must not appear")
    if failure == "read": writer.read_error = TimeoutError("secret must not appear")
    if failure == "mismatch": writer.read_override = 29.0
    if failure == "bad_quality": writer.quality = "ERROR"
    cloud = Cloud(config, [cmd, cmd])
    assert not command_cycle(config, writer, cloud).errors
    assert not command_cycle(config, writer, cloud).errors
    assert len(writer.writes) == 1 and cloud.reports[0].code == code
    assert cloud.reports[0].status == "UNKNOWN"
    assert "secret" not in cloud.reports[0].model_dump_json()


@pytest.mark.parametrize("reply,status,code", [
    ({"success": True, "code": 200, "data": False}, "FAILED", "WRITE_REJECTED"),
    ({"success": False, "code": 200, "data": True}, "UNKNOWN", "WRITE_OUTCOME_UNKNOWN"),
    ({"success": True, "code": 200, "data": 1}, "UNKNOWN", "WRITE_OUTCOME_UNKNOWN"),
])
def test_write_acknowledgement_requires_exact_boolean(config, reply, status, code):
    cmd, writer = command(config), Writer()
    writer.reply = reply
    cloud = Cloud(config, [cmd])
    assert not command_cycle(config, writer, cloud).errors
    assert (cloud.reports[0].status, cloud.reports[0].code) == (status, code)


def test_invalid_cloud_result_ack_is_not_marked_reported(config):
    cmd, writer = command(config), Writer()
    cloud = Cloud(config, [cmd])
    cloud.bad_ack = True
    assert command_cycle(config, writer, cloud).errors
    journal = CommandJournal(config.journal_path, config.cloud_node_id)
    assert len(journal.pending_results()) == 1
    cloud.bad_ack = False
    assert command_cycle(config, writer, cloud).reported == 1
    assert len(writer.writes) == 1


def test_corrupt_journal_refuses_claim_or_write(config):
    config.journal_path.write_bytes(b"not a sqlite database")
    writer = Writer()
    def never(*args, **kwargs):
        pytest.fail("Corrupt journal must stop before claim.")
    assert command_cycle(config, writer, never).errors
    assert writer.writes == []


@pytest.mark.skipif(os.name != "posix", reason="Linux/WSL cross-process file locking")
def test_another_process_cannot_execute_while_worker_owns_lock(config, tmp_path):
    journal = CommandJournal(config.journal_path, config.cloud_node_id)
    script = tmp_path / "lock_probe.py"
    script.write_text(
        "import sys\nfrom pathlib import Path\nfrom bridge.journal import CommandJournal\n"
        "from bridge.config import BridgeError\n"
        "journal=CommandJournal(Path(sys.argv[1]),sys.argv[2])\n"
        "try:\n    with journal.exclusive():\n        raise SystemExit(3)\n"
        "except BridgeError:\n    raise SystemExit(0)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    with journal.exclusive():
        result = subprocess.run([sys.executable, str(script), str(config.journal_path), str(config.cloud_node_id)],
                                env=env, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr.decode()
    with journal.exclusive():
        pass
