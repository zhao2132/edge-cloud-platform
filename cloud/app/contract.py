"""Project protocol v1 / 项目公共数据契约，不宣称行业协议认证。"""
import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, UUID4, field_validator

from app.access import Principal, require_principal
from app.command_models import CommandCreate, CommandResult
from app.models import DeviceId, Name, Quality, ScalarValue, TelemetryCreate, Unit, as_utc
from app.points import PointView, point_catalog
from app.telemetry_store import SampleConflict, query_history, query_readings


class TelemetryV1(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    spec_version: Literal['1.0']
    device_id: DeviceId
    point_id: DeviceId
    name: Name
    value: ScalarValue
    quality: Quality
    unit: Unit | None = None
    observed_at: AwareDatetime

    @field_validator('device_id', 'point_id')
    @classmethod
    def identifier(cls, value):
        return TelemetryCreate.validate_device_id(value)

    @field_validator('value')
    @classmethod
    def bounded_value(cls, value):
        return TelemetryCreate.limit_text_value(value)

    @field_validator('observed_at')
    @classmethod
    def utc(cls, value):
        return as_utc(value)

    def legacy(self):
        body = self.model_dump(exclude={'spec_version', 'device_id', 'point_id', 'sample_id'})
        return TelemetryCreate(collector_id=self.device_id, tag_id=self.point_id, **body)


class TelemetryUpload(TelemetryV1):
    sample_id: UUID4 | None = None


class TelemetryEvent(TelemetryV1):
    type: Literal['telemetry'] = 'telemetry'
    event_id: str
    node_id: UUID
    received_at: AwareDatetime


class TelemetryAck(TelemetryEvent):
    sample_id: UUID4 | None = None


class HistoryPage(BaseModel):
    events: list[TelemetryEvent]
    next_cursor: str
    through: str
    has_more: bool


Cursor = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,19}$")]


def cursor_number(value: str) -> int:
    number = int(value)
    if number > 2**63 - 1:
        raise HTTPException(422, 'Cursor exceeds the supported record ID range')
    return number


def event_from_row(row) -> dict:
    return TelemetryEvent(
        spec_version='1.0', event_id=str(row['record_id']), node_id=row['node_id'],
        device_id=row['collector_id'], point_id=row['tag_id'], name=row['name'],
        value=json.loads(row['value_json']), quality=row['quality'], unit=row['unit'],
        observed_at=row['observed_at'], received_at=row['received_at'],
    ).model_dump(mode='json')


def install_contract_routes(application, require_node):
    @application.get('/api/v1/protocol', tags=['Protocol / 接入规范'])
    def protocol():
        return {
            'spec_version': '1.0',
            'identity': 'Node identity is authenticated from the URL and node credential, never a payload claim.',
            'identifiers': 'device_id/point_id are uint64 decimal strings; adapters map vendor identifiers.',
            'units': 'Optional source unit label; no automatic conversion.',
            'quality': {'NORMAL': 'valid sample', 'ERROR': 'source reports error', 'LOST': 'source reports lost data'},
            'event_id': 'Server record ID as string; unique within this cloud database, not an edge deduplication key.',
            'sample_id': 'Optional UUIDv4 per node and observation. Retry the same payload and ID for the original 201 acknowledgement. Different content returns 409. Omit for append-only writes.',
            'delivery': 'Live stream of committed records only; reconnect does not replay missed records.',
            'ingestion': 'POST /api/v1/nodes/{node_id}/telemetry',
            'points': 'GET /api/v1/nodes/{node_id}/points (authorized observed or configured points)',
            'recent_order': 'Default event_id descending. For one point, order_by=observed_at sorts by observation time then event_id, newest first.',
            'bike_prompt': '/api/v1/nodes/{node_id}/files/bike-prompt (admin delivery and node polling)',
            'history': 'GET /api/v1/nodes/{node_id}/telemetry (latest 1..100 authorized records)',
            'history_pages': {
                'method': 'GET', 'path': '/api/v1/nodes/{node_id}/telemetry/history',
                'cursor': 'after exclusive, through inclusive; omit through to capture the latest authorized ID.',
                'ordering': 'Ascending event_id; keep through and filters fixed until has_more is false.',
                'filters': 'Optional device_id and point_id pair, observed_from inclusive, observed_before exclusive.',
                'limit': {'minimum': 1, 'maximum': 1000, 'default': 100},
                'checkpoint': 'Use next_cursor; final page advances to through. Omit through in the next catch-up.',
            },
            'heartbeat': 'POST /api/nodes/{node_id}/heartbeat',
            'commands': 'POST /api/nodes/{node_id}/commands; claim/result use node credentials.',
            'command_mapping': 'For write_tag, collector_id maps to device_id and tag_id maps to point_id.',
            'command_semantics': 'No automatic rewrite after UNKNOWN; only administrator may release a blocked target.',
            'command_state': {'method': 'GET', 'path': '/api/v1/nodes/{node_id}/devices/{device_id}/points/{point_id}/command-state'},
            'stream': {'url': '/api/v1/stream', 'authentication': {'type': 'authenticate', 'api_key': '<consumer-key>'},
                       'subscription': {'type': 'subscribe', 'targets': [
                           {'node_id': '<uuid>', 'device_id': '101', 'point_id': '1001'}]},
                       'mode': 'live', 'transport': 'WSS outside a trusted local development environment'},
            'schemas': {'telemetry': TelemetryUpload.model_json_schema(), 'event': TelemetryEvent.model_json_schema(),
                        'acknowledgement': TelemetryAck.model_json_schema(),
                        'command': CommandCreate.model_json_schema(), 'result': CommandResult.model_json_schema(),
                        'history_page': HistoryPage.model_json_schema()},
        }

    @application.post('/api/v1/nodes/{node_id}/telemetry', status_code=201,
                      response_model=TelemetryAck, response_model_exclude_unset=True,
                      responses={409: {'description': 'Sample ID reused with different content'}},
                      tags=['Protocol / 接入规范'])
    def upload(body: TelemetryUpload, request: Request, identity: Annotated[str, Depends(require_node)]):
        try:
            row = request.app.state.telemetry_writer.store(identity, body.legacy(), sample_id=body.sample_id)
        except SampleConflict:
            raise HTTPException(409, 'Sample ID reused with different content') from None
        event = event_from_row(row)
        if body.sample_id is not None:
            event['sample_id'] = row['sample_id']
        return event

    @application.get('/api/v1/nodes/{node_id}/points', response_model=list[PointView],
                     tags=['Consumers / 数据消费'])
    def points(node_id: UUID, request: Request, response: Response,
               principal: Annotated[Principal, Depends(require_principal)]):
        response.headers['Cache-Control'] = 'no-store'
        return point_catalog(request.app.state.settings.database_path, principal, node_id)

    @application.get('/api/v1/nodes/{node_id}/telemetry', response_model=list[TelemetryEvent],
                     tags=['Consumers / 数据消费'])
    def readings(node_id: UUID, request: Request, principal: Annotated[Principal, Depends(require_principal)],
                 limit: Annotated[int, Query(ge=1, le=100)] = 20,
                 device_id: DeviceId | None = None, point_id: DeviceId | None = None,
                 order_by: Literal['event_id', 'observed_at'] = 'event_id'):
        return [event_from_row(row) for row in query_readings(
            request.app.state.settings, principal, node_id, limit, device_id, point_id,
            by_observation=order_by == 'observed_at')]

    @application.get('/api/v1/nodes/{node_id}/telemetry/history', response_model=HistoryPage,
                     tags=['Consumers / 数据消费'])
    def history(node_id: UUID, request: Request, response: Response,
                principal: Annotated[Principal, Depends(require_principal)],
                after: Cursor = '0', through: Cursor | None = None,
                limit: Annotated[int, Query(ge=1, le=1000)] = 100,
                device_id: DeviceId | None = None, point_id: DeviceId | None = None,
                observed_from: AwareDatetime | None = None, observed_before: AwareDatetime | None = None):
        rows, next_cursor, upper, has_more = query_history(
            request.app.state.settings, principal, node_id, limit,
            cursor_number(after), cursor_number(through) if through is not None else None,
            device_id, point_id, observed_from, observed_before)
        response.headers['Cache-Control'] = 'no-store'
        return HistoryPage(events=[event_from_row(row) for row in rows], next_cursor=str(next_cursor),
                           through=str(upper), has_more=has_more)
