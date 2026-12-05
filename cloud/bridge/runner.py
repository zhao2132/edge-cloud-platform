"""Poll current tag snapshots / 周期读取当前值，不承诺完整历史或断网补传。"""

from dataclasses import dataclass, field
from http.client import HTTPException

from bluebird_sdk import BlueBirdError
from pydantic import ValidationError

from app.models import TelemetryView
from bridge.config import BridgeConfig, BridgeError
from bridge.mapping import to_telemetry
from bridge.transport import cloud_request


@dataclass
class PollResult:
    uploaded: int = 0
    errors: list[str] = field(default_factory=list)


def poll_once(config: BridgeConfig, client, send=cloud_request) -> PollResult:
    result = PollResult()
    for target in config.targets:
        label = f"{target.collector_id}/{target.tag_id}"
        try:
            try:
                payload = client.get_tag_value(int(target.collector_id), int(target.tag_id))
            except BlueBirdError as error:
                raise BridgeError(f"BlueBird read failed (HTTP {error.status}) / 边缘读取失败。") from error
            except (OSError, HTTPException, ValueError) as error:
                raise BridgeError("BlueBird unavailable / 边缘连接失败或返回无效内容。") from error
            sample = to_telemetry(payload, target, config.source_timezone)
            returned = send(
                config.cloud_url, config.cloud_node_token.get_secret_value(),
                f"/api/nodes/{config.cloud_node_id}/telemetry", sample.model_dump(mode="json"),
                timeout=config.timeout_seconds,
            )
            try:
                stored = TelemetryView.model_validate(returned)
            except ValidationError as error:
                raise BridgeError("Invalid cloud acknowledgement / 云端未返回有效的保存结果。") from error
            if (stored.node_id != config.cloud_node_id or type(stored.value) is not type(sample.value)
                    or stored.model_dump(include=set(type(sample).model_fields)) != sample.model_dump()):
                raise BridgeError("Cloud acknowledgement mismatch / 云端保存结果与上传内容不一致。")
            result.uploaded += 1
        except BridgeError as error:
            result.errors.append(f"{label}: {error}")
    return result
