"""Persist polled snapshots before sending them through the shared v1 outbox."""

from contextlib import closing
from dataclasses import dataclass, field
from http.client import HTTPException
import sqlite3

from bluebird_sdk import BlueBirdError

from edge_outbox import DeliveryError, TelemetryOutbox
from bridge.config import ROOT, BridgeConfig, BridgeError
from bridge.mapping import to_telemetry
from bridge.transport import cloud_request


@dataclass
class PollResult:
    uploaded: int = 0
    pending: int = 0
    errors: list[str] = field(default_factory=list)


def poll_once(config: BridgeConfig, client, send=cloud_request) -> PollResult:
    result = PollResult()
    readings = []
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
            body = sample.model_dump(mode="json", exclude={"collector_id", "tag_id"})
            readings.append(dict(body, spec_version="1.0", device_id=sample.collector_id,
                                 point_id=sample.tag_id))
        except BridgeError as error:
            result.errors.append(f"{label}: {error}")

    def upload(route, body):
        return send(config.cloud_url, config.cloud_node_token.get_secret_value(), route, body,
                    timeout=config.timeout_seconds)

    path = config.outbox_path or ROOT / "data" / f"telemetry-{config.cloud_node_id}.sqlite3"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            outbox = TelemetryOutbox(db, config.cloud_url, config.cloud_node_id, config.bluebird_url)
            try:
                # Drain older samples even if every source read failed this cycle.
                outbox.forward(readings, upload)
            except (BridgeError, DeliveryError) as error:
                result.errors.append(str(error))
            result.uploaded = outbox.delivered
            result.pending = outbox.pending
    except (OSError, sqlite3.Error, ValueError) as error:
        raise BridgeError("Check telemetry outbox storage and identity / 请检查本地遥测队列及节点归属。") from error
    return result
