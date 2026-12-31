"""Same-origin, session-authenticated operations for the management website."""
from collections import deque
from ipaddress import ip_address
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app import browser_accounts as accounts, commands_api
from app.access import Principal, Role, require_admin
from app.alarm_api import authorized_points, install_alarm_views, no_store
from app.command_models import CommandView, ReleaseUnknown
from app.database import connect
from app.file_delivery import install_file_views
from app.keys_api import install_key_views
from app.models import DeviceId, NodeView
from app.resource_scope import normalize_filter
from app.timeseries import history_status


PREFIX = "/api/management"
COOKIE = "edge_management_session"


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=256)


class SessionView(BaseModel):
    username: str
    role: Role
    csrf_token: str


class HistoryStorageView(BaseModel):
    backend: Literal["sqlite", "timescaledb"]
    available: bool
    pending: int
    capacity: int | None
    archived_through: str | None


class PointView(BaseModel):
    device_id: DeviceId
    point_id: DeviceId
    name: str | None
    unit: str | None


class ReviewedCommand(CommandView):
    released_by: str | None
    release_source: Literal["browser", "admin_api"] | None


class ReviewPage(BaseModel):
    items: list[ReviewedCommand]
    next_cursor: UUID | None


REVIEW_QUERY = """SELECT c.*, a.username AS released_by, a.source AS release_source
    FROM commands AS c LEFT JOIN command_release_actors AS a ON a.command_id = c.command_id"""


def is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host or "").is_loopback
    except ValueError:
        return False


def require_transport(request: Request):
    if request.url.scheme == "https":
        return
    peer = request.client.host if request.client else None
    if request.url.scheme != "http" or not is_loopback(peer) or not is_loopback(request.url.hostname):
        raise HTTPException(403, "Management requires HTTPS or a local loopback connection")


def require_origin(request: Request):
    """Browser mutations must originate from this exact scheme, host and port."""
    try:
        origin = urlsplit(request.headers.get("origin", ""))
        url = request.url
        default_port = 443 if url.scheme == "https" else 80
        expected_port = default_port if url.port is None else url.port
        origin_port = default_port if origin.port is None else origin.port
        if (origin.scheme == url.scheme and origin.hostname == url.hostname
                and origin_port == expected_port
                and origin.username is None and origin.password is None
                and not (origin.path or origin.query or origin.fragment)):
            return
    except ValueError:
        pass
    raise HTTPException(403, "Same-origin request required")


class LoginAttempts:
    """Bound the number of pending and failed password verifications per minute."""
    def __init__(self):
        self.attempts = deque()
        self.lock = Lock()

    def reserve(self, peer):
        with self.lock:
            now = monotonic()
            while self.attempts and self.attempts[0][0] <= now - 60:
                self.attempts.popleft()
            if len(self.attempts) >= 64 or sum(item[1] == peer for item in self.attempts) >= 8:
                raise HTTPException(429, "Too many login attempts", headers={"Retry-After": "60"})
            entry = (now, peer, object())
            self.attempts.append(entry)
            return entry

    def succeeded(self, entry):
        with self.lock:
            if entry in self.attempts:
                self.attempts.remove(entry)


def browser_session(request: Request) -> accounts.BrowserSession:
    session = accounts.lookup_session(request.app.state.settings.database_path, request.cookies.get(COOKIE))
    if session is None:
        raise HTTPException(401, "Sign in to the management website")
    return session


Session = Annotated[accounts.BrowserSession, Depends(browser_session)]


def read_principal(session: Session) -> Principal:
    return session.principal


def read_admin(session: Session):
    require_admin(session.principal)


def write_session(request: Request, session: Session, _: Annotated[None, Depends(require_origin)]):
    if not accounts.check_csrf(session, request.headers.get("x-csrf-token")):
        raise HTTPException(403, "Invalid session verification token")
    return session


def write_admin(session: Annotated[accounts.BrowserSession, Depends(write_session)]):
    require_admin(session.principal)
    return session


def session_view(session: accounts.BrowserSession) -> SessionView:
    return SessionView(username=session.username, role=session.principal.role, csrf_token=session.csrf_token)


def install_management_routes(application: FastAPI, node_view) -> None:
    router = APIRouter(prefix=PREFIX, tags=["Management / 网页管理"],
                       dependencies=[Depends(require_transport), Depends(no_store)])
    login_attempts = LoginAttempts()
    password_slots = BoundedSemaphore(4)

    @router.post("/login", response_model=SessionView, dependencies=[Depends(require_origin)])
    def sign_in(body: LoginBody, request: Request, response: Response):
        db_path = request.app.state.settings.database_path
        if not password_slots.acquire(blocking=False):
            raise HTTPException(429, "Login is busy", headers={"Retry-After": "1"})
        try:
            entry = login_attempts.reserve(request.client.host if request.client else None)
            session = accounts.login(db_path, body.username, body.password.get_secret_value())
        finally:
            password_slots.release()
        if session is None:
            raise HTTPException(401, "Incorrect username or password")
        login_attempts.succeeded(entry)
        previous = request.cookies.get(COOKIE)
        if previous:
            accounts.revoke_session(db_path, previous)
        response.set_cookie(COOKIE, session.token, max_age=accounts.SESSION_SECONDS, path=PREFIX,
                            secure=request.url.scheme == "https", httponly=True, samesite="strict")
        return session_view(session)

    @router.get("/me", response_model=SessionView)
    def who_am_i(session: Session):
        return session_view(session)

    @router.get("/history-storage", response_model=HistoryStorageView, dependencies=[Depends(read_admin)])
    def history_storage(request: Request):
        return history_status(request.app.state.settings)

    @router.post("/logout", status_code=204)
    def sign_out(request: Request, response: Response,
                 session: Annotated[accounts.BrowserSession, Depends(write_session)]):
        accounts.revoke_session(request.app.state.settings.database_path, session.token)
        response.delete_cookie(COOKIE, path=PREFIX, secure=request.url.scheme == "https",
                               httponly=True, samesite="strict")

    @router.get("/nodes", response_model=list[NodeView])
    def nodes(request: Request, principal: Annotated[Principal, Depends(read_principal)]):
        settings = request.app.state.settings
        with connect(settings.database_path) as db:
            rows = db.execute("SELECT * FROM nodes ORDER BY created_at, node_id")
            return [node_view(row, settings) for row in rows if principal.permits(row["node_id"])]

    targets = APIRouter(prefix="/nodes/{node_id}")

    @targets.get("/unknown-commands", response_model=ReviewPage, response_model_exclude_unset=True,
                 dependencies=[Depends(read_admin)])
    def review_commands(node_id: UUID, request: Request,
                        view: Literal["pending", "released"] = "pending",
                        limit: Annotated[int, Query(ge=1, le=100)] = 25, after: UUID | None = None,
                        device_id: DeviceId | None = None, point_id: DeviceId | None = None):
        device_id, point_id = normalize_filter(device_id, point_id)
        node = str(node_id)
        conditions = ["c.node_id = ?"]
        args = [node]
        if view == "pending":
            conditions.append("c.status = 'UNKNOWN' AND c.released_at IS NULL")
            column, direction, comparison = "created_at", "ASC", ">"
        else:
            conditions.append("c.released_at IS NOT NULL")
            column, direction, comparison = "released_at", "DESC", "<"
        if device_id is not None:
            conditions.append("c.collector_id = ? AND c.tag_id = ?")
            args.extend((device_id, point_id))
        with connect(request.app.state.settings.database_path) as db:
            if view == "pending":
                db.execute("BEGIN IMMEDIATE")
                commands_api.refresh_timeouts(db, commands_api.utc_now())
            else:
                db.execute("BEGIN")
            commands_api.require_existing_node(db, node)
            if after is not None:
                # The sort key remains available when the pending item on the previous
                # page has been resolved or manually released in the meantime.
                anchor = db.execute(f"SELECT {column} FROM commands WHERE node_id = ? AND command_id = ?",
                                    (node, str(after))).fetchone()
                if anchor is None or anchor[0] is None:
                    raise HTTPException(422, "Invalid command review cursor")
                conditions.append(f"(c.{column}, c.command_id) {comparison} (?, ?)")
                args.extend((anchor[0], str(after)))
            rows = db.execute(
                f"{REVIEW_QUERY} WHERE {' AND '.join(conditions)} "
                f"ORDER BY c.{column} {direction}, c.command_id {direction} LIMIT ?",
                [*args, limit + 1],
            ).fetchall()
        return ReviewPage(items=[ReviewedCommand(**commands_api.command_fields(row)) for row in rows[:limit]],
                          next_cursor=rows[limit - 1]["command_id"] if len(rows) > limit else None)

    @targets.post("/commands/{command_id}/release", response_model=ReviewedCommand, response_model_exclude_unset=True)
    def release_command(node_id: UUID, command_id: UUID, body: ReleaseUnknown, request: Request,
                        session: Annotated[accounts.BrowserSession, Depends(write_admin)]):
        with connect(request.app.state.settings.database_path) as db:
            db.execute("BEGIN IMMEDIATE")
            active = accounts.lookup_session_in(db, session.token)
            if active is None:
                raise HTTPException(401, "Sign in to the management website")
            require_admin(active.principal)
            commands_api.record_release(db, str(node_id), str(command_id), body, username=active.username)
            row = db.execute(f"{REVIEW_QUERY} WHERE c.command_id = ?", (str(command_id),)).fetchone()
            return ReviewedCommand(**commands_api.command_fields(row))

    @targets.get("/points", response_model=list[PointView])
    def points(node_id: UUID, request: Request, principal: Annotated[Principal, Depends(read_principal)]):
        with connect(request.app.state.settings.database_path) as db:
            scope, args = authorized_points(db, principal, node_id, None, None)
            node = str(node_id)
            # List all observed or configured points; a busy point cannot crowd out an idle one.
            rows = db.execute(f"""
                WITH candidates AS (
                    SELECT collector_id, tag_id, record_id, name, unit FROM telemetry
                    WHERE node_id=? AND ({scope})
                    UNION ALL
                    SELECT collector_id, tag_id, record_id, name, unit FROM history_points
                    WHERE node_id=? AND ({scope})
                ), latest AS (
                    SELECT collector_id, tag_id, name, unit FROM (
                        SELECT *, ROW_NUMBER() OVER (
                            PARTITION BY collector_id,tag_id ORDER BY record_id DESC) AS rank
                        FROM candidates
                    ) WHERE rank=1
                ), known AS (
                    SELECT collector_id, tag_id FROM latest UNION
                    SELECT collector_id, tag_id FROM alarm_rules WHERE node_id=? AND ({scope})
                )
                SELECT k.collector_id AS device_id, k.tag_id AS point_id, l.name,
                       COALESCE(l.unit, r.unit) AS unit
                FROM known k LEFT JOIN latest l USING(collector_id, tag_id)
                LEFT JOIN alarm_rules r ON r.node_id=? AND r.collector_id=k.collector_id AND r.tag_id=k.tag_id
                ORDER BY length(k.collector_id), k.collector_id, length(k.tag_id), k.tag_id
                """, (node, *args, node, *args, node, *args, node))
            return [dict(row) for row in rows]

    install_key_views(router, read_admin, write_admin)
    install_alarm_views(targets, read_principal, write_admin)
    install_file_views(targets, read_admin, write_admin)
    router.include_router(targets)
    application.include_router(router)
