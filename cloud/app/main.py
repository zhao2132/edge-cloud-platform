"""HTTP endpoints / 节点注册、鉴权、心跳和采集数据上报。"""

import hashlib
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings
from app.access import Principal, initialize_access, require_admin, require_principal
from app.alarm_api import install_alarm_routes
from app.alarm_store import initialize_alarms
from app.browser_accounts import initialize_accounts
from app.contract import install_contract_routes
from app.keys_api import install_key_routes
from app.management import install_management_routes
from app.monitor import install_monitor_routes
from app.realtime import install_realtime_routes
from app.telemetry_store import advance_last_seen, query_readings
from app.telemetry_writer import TelemetryUnavailable, TelemetryWriter
from app.timeseries import history_service
from app.commands_api import install_command_routes
from app.database import connect, initialize
from app.file_delivery import initialize_files, install_file_routes
from app.models import (
    DeviceId,
    HeartbeatResult,
    NodeCreate,
    NodeCreated,
    NodeView,
    TelemetryCreate,
    TelemetryView,
)

bearer = HTTPBearer(auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def token_digest(token: str) -> str:
    # Random tokens, not passwords / 这里保存高熵随机令牌的摘要，不是用户密码。
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def unauthorized() -> HTTPException:
    return HTTPException(401, "Invalid or missing token", headers={"WWW-Authenticate": "Bearer"})


def require_node(node_id: UUID, request: Request, credentials: Credentials) -> str:
    if credentials is None:
        raise unauthorized()
    with connect(request.app.state.settings.database_path) as connection:
        row = connection.execute(
            "SELECT token_hash FROM nodes WHERE node_id = ?", (str(node_id),)
        ).fetchone()
    expected = row["token_hash"] if row else "0" * 64
    valid = secrets.compare_digest(token_digest(credentials.credentials), expected)
    if row is None or not valid:
        raise unauthorized()
    return str(node_id)


def node_view(row, settings: Settings) -> NodeView:
    last_seen = datetime.fromisoformat(row["last_seen_at"]) if row["last_seen_at"] else None
    return NodeView(
        node_id=row["node_id"],
        name=row["name"],
        created_at=row["created_at"],
        last_seen_at=last_seen,
        is_online=last_seen is not None
        and last_seen >= utc_now() - timedelta(seconds=settings.offline_after_seconds),
    )


def telemetry_view(row) -> TelemetryView:
    data = dict(row)
    data.pop("sample_id", None)
    data["value"] = json.loads(data.pop("value_json"))
    return TelemetryView(**data)


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        application.state.settings = settings or Settings.from_env()
        initialize_access(application.state.settings.database_path)
        initialize(application.state.settings.database_path)
        initialize_files(application.state.settings.database_path)
        initialize_alarms(application.state.settings.database_path)
        initialize_accounts(application.state.settings.database_path)
        config = application.state.settings
        with history_service(config), TelemetryWriter(config.database_path) as writer:
            application.state.telemetry_writer = writer
            yield

    application = FastAPI(
        title="Edge Node Cloud / 边缘节点管理云端",
        version="0.10.0",
        description="Protocol v1, scoped consumer keys, live subscriptions, and conservative command delivery.",
        lifespan=lifespan,
    )

    @application.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Do not echo raw input (including NaN or secrets) in validation errors.
        return JSONResponse(
            status_code=422,
            content={"detail": [
                {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
                for error in exc.errors()
            ]},
        )

    @application.exception_handler(TelemetryUnavailable)
    async def telemetry_unavailable(request: Request, exc: TelemetryUnavailable):
        return JSONResponse(status_code=503, content={"detail": "Telemetry storage temporarily unavailable"})

    @application.get("/health", tags=["Health / 健康检查"])
    def health(request: Request):
        with connect(request.app.state.settings.database_path) as connection:
            connection.execute("SELECT 1").fetchone()
        return {"status": "ok"}

    @application.post(
        "/api/nodes", response_model=NodeCreated, status_code=201,
        dependencies=[Depends(require_admin)], tags=["Admin / 管理员"],
    )
    def register_node(body: NodeCreate, request: Request, response: Response):
        node_id, node_token = str(uuid4()), secrets.token_urlsafe(32)
        created_at = utc_now().isoformat()
        with connect(request.app.state.settings.database_path) as connection:
            connection.execute(
                "INSERT INTO nodes(node_id, name, token_hash, created_at) VALUES (?, ?, ?, ?)",
                (node_id, body.name, token_digest(node_token), created_at),
            )
        response.headers["Cache-Control"] = "no-store"
        return NodeCreated(
            node_id=node_id, name=body.name, created_at=created_at,
            last_seen_at=None, is_online=False, node_token=node_token,
        )

    @application.get(
        "/api/nodes", response_model=list[NodeView], tags=["Consumers / 数据消费"],
    )
    def list_nodes(request: Request, principal: Annotated[Principal, Depends(require_principal)]):
        config = request.app.state.settings
        with connect(config.database_path) as connection:
            rows = connection.execute("SELECT * FROM nodes ORDER BY created_at, node_id").fetchall()
        return [node_view(row, config) for row in rows if principal.permits(row['node_id'])]

    @application.post(
        "/api/nodes/{node_id}/heartbeat", response_model=HeartbeatResult,
        tags=["Node / 边缘节点"],
    )
    def heartbeat(request: Request, identity: Annotated[str, Depends(require_node)]):
        now = utc_now()
        with connect(request.app.state.settings.database_path) as connection:
            advance_last_seen(connection, identity, now.isoformat())
        return HeartbeatResult(node_id=identity, last_seen_at=now)

    @application.post(
        "/api/nodes/{node_id}/telemetry", response_model=TelemetryView, status_code=201,
        response_model_exclude_none=True,
        tags=["Node / 边缘节点"],
    )
    def upload_telemetry(
        body: TelemetryCreate, request: Request, identity: Annotated[str, Depends(require_node)]
    ):
        return telemetry_view(request.app.state.telemetry_writer.store(identity, body))

    @application.get(
        "/api/nodes/{node_id}/telemetry", response_model=list[TelemetryView],
        response_model_exclude_none=True,
        tags=["Consumers / 数据消费"],
    )
    def list_telemetry(node_id: UUID, request: Request,
                       principal: Annotated[Principal, Depends(require_principal)],
                       limit: Annotated[int, Query(ge=1, le=100)] = 20,
                       collector_id: DeviceId | None = None, tag_id: DeviceId | None = None):
        return [telemetry_view(row) for row in query_readings(
            request.app.state.settings, principal, node_id, limit, collector_id, tag_id)]

    install_command_routes(application, require_admin, require_node)
    install_file_routes(application, require_node)
    install_alarm_routes(application)
    install_key_routes(application)
    install_contract_routes(application, require_node)
    install_realtime_routes(application)
    install_management_routes(application, node_view)
    install_monitor_routes(application, Path(__file__).resolve().parents[2])
    return application


app = create_app()
