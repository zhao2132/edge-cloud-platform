"""Command contracts / 指令格式、状态和回执约定。"""

from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator

from app.models import DeviceId, Name, ScalarValue

CommandStatus = Literal["PENDING", "CLAIMED", "SUCCEEDED", "FAILED", "UNKNOWN", "EXPIRED", "CANCELLED"]
ResultCode = Literal[
    "READBACK_MATCHED", "TARGET_NOT_ALLOWED", "VALUE_NOT_ALLOWED", "COMMAND_EXPIRED",
    "WRITE_REJECTED", "WRITE_OUTCOME_UNKNOWN", "READBACK_UNCONFIRMED", "EXECUTION_INTERRUPTED",
]


class CommandCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)
    command_id: UUID
    kind: Literal["write_tag"] = "write_tag"
    collector_id: DeviceId
    tag_id: DeviceId
    value: ScalarValue
    ttl_seconds: StrictInt = Field(default=60, ge=5, le=3600)

    @field_validator("collector_id", "tag_id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        if int(value) > 2**64 - 1:
            raise ValueError("Identifier exceeds uint64.")
        return str(int(value))

    @field_validator("value")
    @classmethod
    def bounded_text(cls, value):
        if isinstance(value, str) and len(value) > 1024:
            raise ValueError("Text value exceeds 1024 characters.")
        return value


class CommandResult(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)
    status: Literal["SUCCEEDED", "FAILED", "UNKNOWN"]
    code: ResultCode
    observed_value: ScalarValue | None = None
    finished_at: AwareDatetime

    @field_validator("observed_value")
    @classmethod
    def bounded_text(cls, value):
        return CommandCreate.bounded_text(value)

    @field_validator("finished_at")
    @classmethod
    def utc_time(cls, value):
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def consistent_result(self):
        codes = {
            "SUCCEEDED": {"READBACK_MATCHED"},
            "FAILED": {"TARGET_NOT_ALLOWED", "VALUE_NOT_ALLOWED", "COMMAND_EXPIRED", "WRITE_REJECTED"},
            "UNKNOWN": {"WRITE_OUTCOME_UNKNOWN", "READBACK_UNCONFIRMED", "EXECUTION_INTERRUPTED"},
        }
        if self.code not in codes[self.status]:
            raise ValueError("Result status and code disagree.")
        if self.status == "SUCCEEDED" and self.observed_value is None:
            raise ValueError("Success requires a matching readback value.")
        return self


class ReleaseUnknown(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    confirmed_no_execution_in_progress: StrictBool = Field(
        description="Stop old workers and confirm no in-flight or suspended execution remains before release."
    )
    note: Name

    @field_validator("confirmed_no_execution_in_progress")
    @classmethod
    def must_confirm(cls, value):
        if value is not True:
            raise ValueError("Confirm no old execution remains before releasing this target.")
        return value


class CommandView(CommandCreate):
    node_id: UUID
    status: CommandStatus
    created_at: AwareDatetime
    expires_at: AwareDatetime
    claimed_at: AwareDatetime | None
    result_due_at: AwareDatetime | None
    result: CommandResult | None
    result_received_at: AwareDatetime | None
    released_at: AwareDatetime | None
    release_note: str | None
    cancellation_reason: Literal["KEY_REVOKED", "KEY_EXPIRED"] | None = None


class CommandClaim(BaseModel):
    command: CommandView | None


class PointCommandState(BaseModel):
    can_write: bool
    blocked_by: UUID | None
    commands: list[CommandView]


def same_value(expected: ScalarValue, observed: ScalarValue) -> bool:
    """JSON numbers may round-trip as int or float; bool and strings stay distinct."""
    if type(expected) in (int, float) and type(observed) in (int, float):
        return expected == observed
    return type(expected) is type(observed) and expected == observed
