"""Shared command delivery for gateways. Device I/O is supplied by each adapter."""

from dataclasses import dataclass, field
from datetime import datetime, timezone

from pydantic import ValidationError

from app.command_models import CommandClaim, CommandResult, CommandView
from bridge.config import BridgeError
from bridge.journal import immutable_command


@dataclass
class CommandCycleResult:
    executed: int = 0
    reported: int = 0
    errors: list[str] = field(default_factory=list)


def outcome(status, code, observed_value=None):
    return CommandResult(status=status, code=code, observed_value=observed_value,
                         finished_at=datetime.now(timezone.utc))


def run_locked_cycle(journal, request, execute, summary):
    """Caller holds journal.exclusive() through recovery, execution and receipt persistence."""
    route = f"/api/nodes/{journal.node_id}/commands"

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

    journal.recover_interrupted()
    flush_results()
    try:
        claimed = CommandClaim.model_validate(request(route + "/claim", {})).command
    except ValidationError as error:
        raise BridgeError("Invalid command claim / 云端指令领取格式不正确。") from error
    if claimed is None:
        return
    if (str(claimed.node_id) != journal.node_id or claimed.status != "CLAIMED"
            or claimed.claimed_at is None or claimed.result_due_at is None or claimed.result is not None):
        raise BridgeError("Invalid claimed command identity/state / 指令归属或领取状态不正确。")
    if journal.reserve(claimed):
        result = execute(claimed)
        # Even if this commit fails, STARTED survives and becomes UNKNOWN next time.
        journal.finish(claimed.command_id, result)
        summary.executed += 1
    flush_results()
