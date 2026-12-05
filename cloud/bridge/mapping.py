"""Translate the teacher's TagValue contract into cloud telemetry."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.models import TelemetryCreate
from bridge.config import BridgeError, TagTarget


def fields(value: object) -> dict:
    if not isinstance(value, dict):
        raise BridgeError("Invalid BlueBird response / 边缘返回格式不正确。")
    result = {key.casefold(): item for key, item in value.items()}
    if len(result) != len(value):
        raise BridgeError("Ambiguous BlueBird fields / 边缘返回了重名字段。")
    return result


def source_time(value: object, source_timezone: str | None) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("Expected an ISO timestamp.")
    timestamp = datetime.fromisoformat(value)
    if timestamp.year == 1:
        raise BridgeError("Uninitialized sample / 测点尚未产生有效时间戳。")
    if timestamp.tzinfo is None:
        if source_timezone is None:
            raise BridgeError("Missing timezone / 无时区的测点时间需要配置 source_timezone。")
        zone = ZoneInfo(source_timezone)
        candidates = set()
        for fold in (0, 1):
            candidate = timestamp.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            if candidate.astimezone(zone).replace(tzinfo=None) == timestamp:
                candidates.add(candidate)
        if len(candidates) != 1:
            raise BridgeError("Ambiguous local time / 夏令时边界需要边缘提供明确的时区偏移。")
        return candidates.pop()
    return timestamp.astimezone(timezone.utc)


def decimal_id(value: object) -> str:
    # Python int preserves all uint64 bits. Never accept floats or bool as IDs.
    if type(value) is int or isinstance(value, str):
        return str(value)
    raise ValueError("Expected an integer or decimal string identifier.")


def to_telemetry(payload: object, target: TagTarget, source_timezone: str | None = None) -> TelemetryCreate:
    envelope = fields(payload)
    if envelope.get("success") is not True or envelope.get("code") != 200:
        raise BridgeError("BlueBird rejected the read / 边缘接口报告读取失败。")
    data = fields(envelope.get("data"))
    try:
        state, quality = data.get("state"), data.get("quality")
        if quality is None or quality == "":
            quality = state
        if state is not None and state != quality:
            raise ValueError("Conflicting quality and state.")
        record = TelemetryCreate(
            collector_id=decimal_id(data["collectorid"]),
            tag_id=decimal_id(data["tagid"]), name=data["name"], value=data["value"],
            quality=quality, observed_at=source_time(data["timestamp"], source_timezone),
        )
    except (ValueError, KeyError, TypeError, OverflowError) as error:
        raise BridgeError("Invalid tag sample / 测点编号、数值、质量或时间格式不符合约定。") from error
    if (record.collector_id, record.tag_id) != (target.collector_id, target.tag_id):
        raise BridgeError("Tag identity mismatch / 返回的采集器或测点编号与请求不一致。")
    return record
