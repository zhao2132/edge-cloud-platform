"""Durable command queue / 领取一次、记录回执、暂停结果不明的测点。"""

from datetime import datetime, timedelta, timezone
import json
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, Query, Request, Response

from app.access import Principal, require_principal, unauthorized
from app.command_models import CommandClaim, CommandCreate, CommandResult, CommandView, PointCommandState, ReleaseUnknown, same_value
from app.database import connect
from app.models import DeviceId
from app.resource_scope import normalize_filter, point_filter, require_access

RESULT_TIMEOUT_SECONDS = 60


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def encoded(model) -> str:
    return json.dumps(model.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False)


def cancel_pending_for_invalid_keys(connection, now: datetime) -> None:
    """Call inside a write transaction shared with revocation or atomic claim."""
    # Revocation wins if both revocation and expiry have occurred. Never touch
    # claimed/unknown commands: their device-side outcome must still be reported.
    connection.execute(
        """UPDATE commands SET status = 'CANCELLED', cancellation_reason = 'KEY_REVOKED'
           WHERE status = 'PENDING' AND created_by_key_id IN (
               SELECT key_id FROM api_keys WHERE revoked_at IS NOT NULL
           )"""
    )
    connection.execute(
        """UPDATE commands SET status = 'CANCELLED', cancellation_reason = 'KEY_EXPIRED'
           WHERE status = 'PENDING' AND created_by_key_id IN (
               SELECT key_id FROM api_keys
               WHERE expires_at IS NOT NULL AND expires_at <= ?
           )""", (now.isoformat(),),
    )


def refresh_timeouts(connection, now: datetime) -> None:
    cancel_pending_for_invalid_keys(connection, now)
    timestamp = now.isoformat()
    connection.execute(
        "UPDATE commands SET status = 'EXPIRED' WHERE status = 'PENDING' AND expires_at <= ?", (timestamp,),
    )
    # A lost reply does not prove failure, and must never cause a second dispatch.
    connection.execute(
        "UPDATE commands SET status = 'UNKNOWN' WHERE status = 'CLAIMED' AND result_due_at <= ?", (timestamp,),
    )


def require_existing_node(connection, node_id: str) -> None:
    if connection.execute("SELECT 1 FROM nodes WHERE node_id = ?", (node_id,)).fetchone() is None:
        raise HTTPException(404, "Node not found")


def require_command(connection, node_id: str, command_id: str):
    row = connection.execute(
        "SELECT * FROM commands WHERE node_id = ? AND command_id = ?", (node_id, command_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Command not found")
    return row


def command_fields(row) -> dict:
    fields = dict(row)
    fields.pop("created_by_key_id", None)  # Internal ownership is not an API credential identifier.
    # Keep unchanged legacy replies consumable by strict older bridge models.
    if fields.get("cancellation_reason") is None:
        fields.pop("cancellation_reason", None)
    fields.update(json.loads(fields.pop("request_json")))
    result_json = fields.pop("result_json")
    fields["result"] = json.loads(result_json) if result_json else None
    return fields


def command_view(row) -> CommandView:
    return CommandView(**command_fields(row))


def record_release(connection, node_id: str, command_id: str, body: ReleaseUnknown, *, username: str | None) -> None:
    """Acknowledge an idle target once, inside the caller's write transaction."""
    now = utc_now()
    refresh_timeouts(connection, now)
    row = require_command(connection, node_id, command_id)
    if row["released_at"] is not None:
        if row["release_note"] != body.note:
            raise HTTPException(409, "A different release acknowledgement already exists")
        return
    if row["status"] != "UNKNOWN":
        raise HTTPException(409, "Only UNKNOWN commands require manual release")
    connection.execute(
        "UPDATE commands SET released_at = ?, release_note = ? WHERE command_id = ?",
        (now.isoformat(), body.note, command_id),
    )
    connection.execute(
        "INSERT INTO command_release_actors(command_id, source, username) VALUES (?, ?, ?)",
        (command_id, "browser" if username is not None else "admin_api", username),
    )


def require_active_creator(connection, principal: Principal, now: datetime) -> None:
    """Close the dependency-check / transaction gap before creating a command."""
    if principal.key_id is None:
        return
    row = connection.execute("SELECT revoked_at, expires_at FROM api_keys WHERE key_id = ?",
                             (principal.key_id,)).fetchone()
    if (row is None or row["revoked_at"] is not None
            or (row["expires_at"] is not None and datetime.fromisoformat(row["expires_at"]) <= now)):
        raise unauthorized()


def install_command_routes(application, require_admin, require_node) -> None:
    @application.post(
        "/api/nodes/{node_id}/commands", response_model=CommandView, status_code=201,
        response_model_exclude_unset=True,
        tags=["Commands / 指令管理"],
    )
    def create_command(node_id: UUID, body: CommandCreate, request: Request, response: Response,
                       principal: Annotated[Principal, Depends(require_principal)]):
        identity = str(node_id)
        require_access(principal, identity, body.collector_id, body.tag_id, write=True)
        payload = encoded(body)
        with connect(request.app.state.settings.database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = utc_now()
            require_active_creator(connection, principal, now)
            require_existing_node(connection, identity)
            refresh_timeouts(connection, now)
            old = connection.execute("SELECT * FROM commands WHERE command_id = ?", (str(body.command_id),)).fetchone()
            if old is not None:
                original = CommandCreate.model_validate_json(old["request_json"])
                # JSON encoders may serialize the same numeric write as 30 or 30.0.
                if (old["node_id"] != identity or not same_value(original.value, body.value)
                        or original.model_dump(exclude={"value"}) != body.model_dump(exclude={"value"})):
                    raise HTTPException(409, "Command ID already belongs to a different request")
                response.status_code = 200
                return command_view(old)
            connection.execute(
                """INSERT INTO commands(command_id, node_id, collector_id, tag_id, request_json,
                   status, created_at, expires_at, created_by_key_id)
                   VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)""",
                (str(body.command_id), identity, body.collector_id, body.tag_id, payload,
                 now.isoformat(), (now + timedelta(seconds=body.ttl_seconds)).isoformat(), principal.key_id),
            )
            row = require_command(connection, identity, str(body.command_id))
        return command_view(row)

    @application.get(
        "/api/nodes/{node_id}/commands", response_model=list[CommandView],
        response_model_exclude_unset=True,
        tags=["Commands / 指令管理"],
    )
    def list_commands(node_id: UUID, request: Request,
                      principal: Annotated[Principal, Depends(require_principal)],
                      limit: Annotated[int, Query(ge=1, le=100)] = 20):
        scope_sql, scope_values = point_filter(principal, node_id)
        with connect(request.app.state.settings.database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_existing_node(connection, str(node_id))
            refresh_timeouts(connection, utc_now())
            rows = connection.execute(
                f"SELECT * FROM commands WHERE node_id = ? AND ({scope_sql}) "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                [str(node_id), *scope_values, limit],
            ).fetchall()
        return [command_view(row) for row in rows]

    @application.get(
        "/api/v1/nodes/{node_id}/devices/{device_id}/points/{point_id}/command-state",
        response_model=PointCommandState, response_model_exclude_unset=True, tags=["Commands / 指令管理"],
    )
    def point_command_state(node_id: UUID, device_id: DeviceId, point_id: DeviceId,
                            request: Request, response: Response,
                            principal: Annotated[Principal, Depends(require_principal)]):
        device_id, point_id = normalize_filter(device_id, point_id)
        target = (str(node_id), device_id, point_id)
        require_access(principal, *target)
        with connect(request.app.state.settings.database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_existing_node(connection, str(node_id))
            refresh_timeouts(connection, utc_now())
            # An unresolved write can be older than the recent history window.
            blocker = connection.execute("""
                SELECT command_id FROM commands WHERE node_id = ? AND collector_id = ? AND tag_id = ?
                AND status = 'UNKNOWN' AND released_at IS NULL ORDER BY created_at, rowid LIMIT 1
            """, target).fetchone()
            rows = connection.execute("""
                SELECT * FROM commands WHERE node_id = ? AND collector_id = ? AND tag_id = ?
                ORDER BY created_at DESC, rowid DESC LIMIT 10
            """, target).fetchall()
        response.headers["Cache-Control"] = "no-store"
        return PointCommandState(can_write=principal.permits(*target, write=True),
                                 blocked_by=blocker["command_id"] if blocker else None,
                                 commands=[command_view(row) for row in rows])

    @application.get(
        "/api/nodes/{node_id}/commands/{command_id}", response_model=CommandView,
        response_model_exclude_unset=True,
        tags=["Commands / 指令管理"],
    )
    def get_command(node_id: UUID, command_id: UUID, request: Request,
                    principal: Annotated[Principal, Depends(require_principal)]):
        require_access(principal, node_id)
        with connect(request.app.state.settings.database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            refresh_timeouts(connection, utc_now())
            row = require_command(connection, str(node_id), str(command_id))
            require_access(principal, node_id, row["collector_id"], row["tag_id"])
        return command_view(row)

    @application.post(
        "/api/nodes/{node_id}/commands/claim", response_model=CommandClaim,
        response_model_exclude_unset=True,
        tags=["Node commands / 节点领取指令"],
    )
    def claim_command(request: Request, identity: Annotated[str, Depends(require_node)]):
        with connect(request.app.state.settings.database_path) as connection:
            # Selection and transition share one write transaction, including concurrent callers.
            connection.execute("BEGIN IMMEDIATE")
            now = utc_now()
            refresh_timeouts(connection, now)
            row = connection.execute(
                """SELECT candidate.* FROM commands AS candidate
                   WHERE candidate.node_id = ? AND candidate.status = 'PENDING'
                   AND NOT EXISTS (
                       SELECT 1 FROM commands AS blocker
                       WHERE blocker.node_id = candidate.node_id
                         AND blocker.collector_id = candidate.collector_id AND blocker.tag_id = candidate.tag_id
                         AND blocker.status IN ('CLAIMED', 'UNKNOWN') AND blocker.released_at IS NULL
                   ) ORDER BY candidate.created_at, candidate.rowid LIMIT 1""", (identity,),
            ).fetchone()
            if row is None:
                return CommandClaim(command=None)
            connection.execute(
                """UPDATE commands SET status = 'CLAIMED', claimed_at = ?, result_due_at = ?
                   WHERE command_id = ? AND status = 'PENDING'""",
                (now.isoformat(), (now + timedelta(seconds=RESULT_TIMEOUT_SECONDS)).isoformat(), row["command_id"]),
            )
            result = require_command(connection, identity, row["command_id"])
        return CommandClaim(command=command_view(result))

    @application.post(
        "/api/nodes/{node_id}/commands/{command_id}/result", response_model=CommandView,
        response_model_exclude_unset=True,
        tags=["Node commands / 节点领取指令"],
    )
    def report_result(command_id: UUID, body: CommandResult, request: Request,
                      identity: Annotated[str, Depends(require_node)]):
        payload = encoded(body)
        with connect(request.app.state.settings.database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = utc_now()
            refresh_timeouts(connection, now)
            row = require_command(connection, identity, str(command_id))
            if row["result_json"] is not None:
                if row["result_json"] != payload:
                    raise HTTPException(409, "A different result has already been recorded")
                return command_view(row)
            if row["status"] not in {"CLAIMED", "UNKNOWN"} or row["claimed_at"] is None:
                raise HTTPException(409, "Command must have been claimed before reporting a result")
            original = CommandCreate.model_validate_json(row["request_json"])
            if body.status == "SUCCEEDED" and not same_value(original.value, body.observed_value):
                raise HTTPException(409, "Successful readback must match the requested value")
            connection.execute(
                """UPDATE commands SET status = ?, result_json = ?, result_received_at = ?
                   WHERE command_id = ?""", (body.status, payload, now.isoformat(), str(command_id)),
            )
            result = require_command(connection, identity, str(command_id))
        return command_view(result)

    @application.post(
        "/api/nodes/{node_id}/commands/{command_id}/release", response_model=CommandView,
        response_model_exclude_unset=True,
        dependencies=[Depends(require_admin)], tags=["Commands / 指令管理"],
    )
    def release_unknown(node_id: UUID, command_id: UUID, body: ReleaseUnknown, request: Request):
        with connect(request.app.state.settings.database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            record_release(connection, str(node_id), str(command_id), body, username=None)
            result = require_command(connection, str(node_id), str(command_id))
        return command_view(result)
