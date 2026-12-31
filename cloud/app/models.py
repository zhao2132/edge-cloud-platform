"""API contracts / 接口的数据格式与输入校验。"""

from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
)

def as_utc(value: datetime) -> datetime:
    try:
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("Timestamp must be representable in UTC.") from None


def valid_text(value: str) -> str:
    try:
        value.encode('utf-8')
    except UnicodeError:
        raise ValueError('Text must be valid Unicode') from None
    return value


Name = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=100), AfterValidator(valid_text)]
DeviceId = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9]{1,20}$")]
ScalarValue = StrictBool | StrictInt | StrictFloat | Annotated[StrictStr, AfterValidator(valid_text)]
Quality = Literal["NORMAL", "ERROR", "LOST"]
Unit = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=32), AfterValidator(valid_text)]


class NodeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name


class NodeView(BaseModel):
    node_id: UUID
    name: str
    created_at: datetime
    last_seen_at: datetime | None
    is_online: bool


class NodeCreated(NodeView):
    # Returned once at registration / 注册时仅返回一次原始节点令牌。
    node_token: str


class HeartbeatResult(BaseModel):
    node_id: UUID
    last_seen_at: datetime


class TelemetryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    collector_id: DeviceId
    tag_id: DeviceId
    name: Name
    value: ScalarValue
    quality: Quality
    observed_at: AwareDatetime
    unit: Unit | None = None

    @field_validator("collector_id", "tag_id")
    @classmethod
    def validate_device_id(cls, value: str) -> str:
        if int(value) > (2**64 - 1):
            raise ValueError("Device ID must fit an unsigned 64-bit integer.")
        return str(int(value))

    @field_validator("value")
    @classmethod
    def limit_text_value(cls, value: ScalarValue) -> ScalarValue:
        if isinstance(value, str) and len(value) > 1024:
            raise ValueError("Text values must not exceed 1024 characters.")
        return value

    @field_validator("observed_at")
    @classmethod
    def normalize_time(cls, value: datetime) -> datetime:
        return as_utc(value)


class TelemetryView(TelemetryCreate):
    record_id: int
    node_id: UUID
    received_at: datetime
