"""Conservative command execution / 不自动重写，先保存结果再补报。"""

from dataclasses import dataclass, field
from datetime import datetime, timezone

from pydantic import ValidationError

from app.command_models import CommandClaim, CommandResult, CommandView, same_value
from bridge.config import BridgeConfig, BridgeError, TagTarget
from bridge.journal import CommandJournal, immutable_command
from bridge.mapping import fields, to_telemetry
from bridge.transport import cloud_request


@dataclass
class CommandCycleResult:
    executed: int = 0
    reported: int = 0
    errors: list[str] = field(default_factory=list)


def outcome(status, code, observed_value=None):
    return CommandResult(status=status, code=code, observed_value=observed_value,
                         finished_at=datetime.now(timezone.utc))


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
        route = f"/api/nodes/{config.cloud_node_id}/commands"

        def request(path, body):
            return send(config.cloud_url, config.cloud_node_token.get_secret_value(), path, body,
                        timeout=config.timeout_seconds, expected_status=200)

        def flush_results():
            for saved_command, result in journal.pending_results():
                response = request(route + f"/{saved_command.command_id}/result", result.model_dump(mode="json"))
                try:
                    acknowledged = CommandView.model_validate(response)
                except ValidationError as error:
                    raise BridgeError("Invalid command acknowledgement / 云端指令回执格式不正确。") from error
                if (immutable_command(saved_command) != immutable_command(acknowledged)
                        or acknowledged.result is None
                        or acknowledged.result.model_dump_json() != result.model_dump_json()
                        or acknowledged.status != result.status):
                    raise BridgeError("Command acknowledgement mismatch / 云端指令确认与本地结果不一致。")
                journal.acknowledge(saved_command.command_id)
                summary.reported += 1

        with journal.exclusive():
            journal.recover_interrupted()
            flush_results()  # Any failure stops the cycle before requesting new work.
            try:
                claimed = CommandClaim.model_validate(request(route + "/claim", {})).command
            except ValidationError as error:
                raise BridgeError("Invalid command claim / 云端指令领取格式不正确。") from error
            if claimed is None:
                return summary
            if (claimed.node_id != config.cloud_node_id or claimed.status != "CLAIMED"
                    or claimed.claimed_at is None or claimed.result_due_at is None or claimed.result is not None):
                raise BridgeError("Invalid claimed command identity/state / 指令归属或领取状态不正确。")
            if journal.reserve(claimed):
                result = execute_once(config, claimed, writer)
                # Even if this commit fails, STARTED survives and becomes UNKNOWN next time.
                journal.finish(claimed.command_id, result)
                summary.executed += 1
            flush_results()
    except BridgeError as error:
        summary.errors.append(str(error))
    return summary
