"""Conservative command execution / 不自动重写，先保存结果再补报。"""

from datetime import datetime, timezone

from app.command_models import CommandResult, CommandView, same_value
from bridge.config import BridgeConfig, BridgeError, TagTarget
from bridge.journal import CommandJournal
from bridge.mapping import fields, to_telemetry
from bridge.transport import cloud_request
from bridge.worker import CommandCycleResult, outcome, run_locked_cycle


def execute_once(config: BridgeConfig, command: CommandView, writer) -> CommandResult:
    allowed = next((item for item in config.write_targets
                    if (item.collector_id, item.tag_id) == (command.collector_id, command.tag_id)), None)
    if allowed is None:
        return outcome("FAILED", "TARGET_NOT_ALLOWED")
    if not allowed.permits(command.value):
        return outcome("FAILED", "VALUE_NOT_ALLOWED")
    # A paused worker must not begin an old write after the cloud already timed out.
    if (command.result_due_at is None
            or datetime.now(timezone.utc) >= min(command.expires_at, command.result_due_at)):
        return outcome("FAILED", "COMMAND_EXPIRED")
    try:
        reply = fields(writer.set_tag_value(int(command.collector_id), int(command.tag_id), command.value))
        if reply.get("success") is not True or reply.get("code") != 200:
            return outcome("UNKNOWN", "WRITE_OUTCOME_UNKNOWN")
        if reply.get("data") is False:
            return outcome("FAILED", "WRITE_REJECTED")
        if reply.get("data") is not True:
            return outcome("UNKNOWN", "WRITE_OUTCOME_UNKNOWN")
    except Exception:
        # An exception after invocation cannot establish whether a write occurred.
        return outcome("UNKNOWN", "WRITE_OUTCOME_UNKNOWN")
    try:
        readback = to_telemetry(
            writer.get_tag_value(int(command.collector_id), int(command.tag_id)),
            TagTarget(collector_id=command.collector_id, tag_id=command.tag_id), config.source_timezone,
        )
        if readback.quality == "NORMAL" and same_value(command.value, readback.value):
            return outcome("SUCCEEDED", "READBACK_MATCHED", readback.value)
        return outcome("UNKNOWN", "READBACK_UNCONFIRMED", readback.value)
    except Exception:
        return outcome("UNKNOWN", "READBACK_UNCONFIRMED")


def command_cycle(config: BridgeConfig, writer, send=cloud_request, journal_factory=CommandJournal) -> CommandCycleResult:
    summary = CommandCycleResult()
    if not config.enable_commands:
        return summary
    try:
        journal = journal_factory(config.journal_path, config.cloud_node_id)

        def request(path, body):
            return send(config.cloud_url, config.cloud_node_token.get_secret_value(), path, body,
                        timeout=config.timeout_seconds, expected_status=200)

        with journal.exclusive():
            run_locked_cycle(journal, request, lambda command: execute_once(config, command, writer), summary)
    except BridgeError as error:
        summary.errors.append(str(error))
    return summary
