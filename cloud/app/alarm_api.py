"""High-temperature rules, incidents and a resumable transition feed."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, StrictFloat, StrictInt, model_validator

from app import alarm_store
from app.access import Principal, require_admin, require_principal
from app.database import connect
from app.models import DeviceId, Unit
from app.resource_scope import normalize_filter, point_filter, require_access


Status = Literal["ACTIVE", "RESOLVED"]
CurrentPrincipal = Annotated[Principal, Depends(require_principal)]
PageSize = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str, Query(pattern=r"^[0-9]{1,19}$")]


class RuleSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    high: StrictInt | StrictFloat
    recovery: StrictInt | StrictFloat
    unit: Unit

    @model_validator(mode="after")
    def check_recovery(self):
        if self.recovery >= self.high:
            raise ValueError("recovery must be lower than high")
        return self


class RuleView(RuleSettings):
    node_id: UUID
    device_id: DeviceId
    point_id: DeviceId


class IncidentView(RuleView):
    incident_id: str
    status: Status
    opened_at: AwareDatetime
    opened_value: float | int
    resolved_at: AwareDatetime | None
    resolved_value: float | int | None


class TransitionView(RuleView):
    transition_id: str
    incident_id: str
    status: Status
    observed_at: AwareDatetime
    value: float | int


def require_node_exists(db, node_id):
    if db.execute("SELECT 1 FROM nodes WHERE node_id = ?", (str(node_id),)).fetchone() is None:
        raise HTTPException(404, "Node not found")


def authorized_points(db, principal, node_id, device_id, point_id):
    device_id, point_id = normalize_filter(device_id, point_id)
    clause, args = point_filter(principal, node_id)
    if device_id is not None:
        require_access(principal, node_id, device_id, point_id)
        clause += " AND collector_id = ? AND tag_id = ?"
        args.extend((device_id, point_id))
    require_node_exists(db, node_id)
    return clause, args


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


def install_alarm_views(router: APIRouter, read_principal, write_admin) -> None:
    """The consumer API and browser management use different credentials for the same operations."""
    @router.put("/alarm-rules/{device_id}/{point_id}", response_model=RuleView,
                dependencies=[Depends(write_admin)])
    def configure(node_id: UUID, device_id: DeviceId, point_id: DeviceId, body: RuleSettings, request: Request):
        device_id, point_id = normalize_filter(device_id, point_id)
        with connect(request.app.state.settings.database_path) as db:
            db.execute("BEGIN IMMEDIATE")
            require_node_exists(db, node_id)
            try:
                return alarm_store.set_rule(db, str(node_id), device_id, point_id, **body.model_dump())
            except alarm_store.ActiveIncidentConflict as error:
                raise HTTPException(409, "Rule has an active incident") from error

    @router.get("/alarm-rules", response_model=list[RuleView])
    def rules(node_id: UUID, request: Request, principal: Annotated[Principal, Depends(read_principal)],
              limit: PageSize = 50,
              device_id: DeviceId | None = None, point_id: DeviceId | None = None):
        with connect(request.app.state.settings.database_path) as db:
            clause, args = authorized_points(db, principal, node_id, device_id, point_id)
            return alarm_store.list_rules(db, str(node_id), clause, args, limit=limit)

    @router.get("/alarms", response_model=list[IncidentView])
    def incidents(node_id: UUID, request: Request, principal: Annotated[Principal, Depends(read_principal)],
                  limit: PageSize = 50,
                  status: Status | None = None, device_id: DeviceId | None = None, point_id: DeviceId | None = None):
        with connect(request.app.state.settings.database_path) as db:
            clause, args = authorized_points(db, principal, node_id, device_id, point_id)
            return alarm_store.list_incidents(db, str(node_id), clause, args, status=status, limit=limit)


def install_alarm_routes(application: FastAPI) -> None:
    router = APIRouter(prefix="/api/v1/nodes/{node_id}", tags=["Alarms / 告警"],
                       dependencies=[Depends(no_store)])
    install_alarm_views(router, require_principal, require_admin)

    @router.get("/alarm-events", response_model=list[TransitionView])
    def transitions(node_id: UUID, request: Request, principal: CurrentPrincipal, after: Cursor = "0",
                    limit: PageSize = 100, device_id: DeviceId | None = None, point_id: DeviceId | None = None):
        cursor = int(after)
        if cursor > 2**63 - 1:
            raise HTTPException(422, "Cursor exceeds the supported record ID range")
        with connect(request.app.state.settings.database_path) as db:
            clause, args = authorized_points(db, principal, node_id, device_id, point_id)
            return alarm_store.list_transitions(db, str(node_id), clause, args, after=cursor, limit=limit)

    application.include_router(router)
