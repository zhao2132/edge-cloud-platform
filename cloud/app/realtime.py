"""Authorized live telemetry / 有界实时订阅，不提供断线历史补齐。"""

import asyncio
import anyio
from dataclasses import dataclass, field
import json
import sqlite3
from threading import Lock
from typing import Literal
from uuid import UUID

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

from app.access import authenticate_token
from app.contract import event_from_row
from app.database import connect
from app.models import DeviceId

AUTH_TIMEOUT_SECONDS = 5.0
SEND_TIMEOUT_SECONDS = 2.0
POLL_SECONDS = 0.2
MAX_CONNECTIONS = 64
MAX_CONNECTIONS_PER_KEY = 4
MAX_BACKLOG = 256
BATCH_SIZE = 64
MAX_CONTROL_MESSAGES = 20
CONTROL_WINDOW_SECONDS = 10.0


class StreamFailure(Exception):
    def __init__(self, code: str, message: str, close_code: int = 1008):
        self.code, self.message, self.close_code = code, message, close_code


class Authenticate(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    type: Literal["authenticate"]
    api_key: SecretStr = Field(min_length=32, max_length=256)


class StreamTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    node_id: UUID
    device_id: DeviceId
    point_id: DeviceId

    @field_validator("device_id", "point_id")
    @classmethod
    def uint64_id(cls, value):
        if int(value) > 2**64 - 1:
            raise ValueError("Identifier exceeds uint64")
        return str(int(value))


class Subscribe(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    type: Literal["subscribe"]
    targets: list[StreamTarget] = Field(min_length=1, max_length=20)

    @field_validator("targets")
    @classmethod
    def unique_targets(cls, values):
        if len({(t.node_id, t.device_id, t.point_id) for t in values}) != len(values):
            raise ValueError("Duplicate subscription target")
        return values


@dataclass
class StreamConnections:
    """Per-process limits / 必须使用单服务进程部署本阶段版本。"""
    total: int = 0
    identities: dict[str, int] = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)

    def reserve(self):
        with self.lock:
            if self.total >= MAX_CONNECTIONS:
                raise StreamFailure("CONNECTION_LIMIT", "Live connection limit reached.", 1013)
            self.total += 1

    def bind(self, identity):
        with self.lock:
            count = self.identities.get(identity, 0)
            if count >= MAX_CONNECTIONS_PER_KEY:
                raise StreamFailure("CONNECTION_LIMIT", "Credential connection limit reached.", 1013)
            self.identities[identity] = count + 1

    def release(self, identity):
        with self.lock:
            self.total -= 1
            if identity is not None:
                count = self.identities[identity] - 1
                if count:
                    self.identities[identity] = count
                else:
                    del self.identities[identity]


async def receive_object(socket: WebSocket, maximum: int):
    packet = await socket.receive()
    if packet["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(packet.get("code", 1000))
    text = packet.get("text")
    if text is None:
        raise StreamFailure("INVALID_MESSAGE", "Only JSON text messages are supported.", 1003)
    if len(text.encode("utf-8")) > maximum:
        raise StreamFailure("MESSAGE_TOO_LARGE", "Message exceeds the size limit.", 1009)
    try:
        body = json.loads(text)
        if not isinstance(body, dict):
            raise ValueError()
        return body
    except (ValueError, RecursionError) as error:
        raise StreamFailure("INVALID_MESSAGE", "Expected a JSON object.") from error


async def authorize(settings, token, targets=()):
    try:
        principal = await asyncio.to_thread(authenticate_token, settings, token)
    except HTTPException as error:
        raise StreamFailure("AUTHENTICATION_FAILED", "Credential is invalid, expired or revoked.") from error
    if any(not principal.permits(str(t.node_id), t.device_id, t.point_id) for t in targets):
        raise StreamFailure("ACCESS_DENIED", "Subscription contains an unauthorized target.")
    return principal


def current_cursor(path):
    with connect(path) as database:
        return database.execute("SELECT COALESCE(MAX(record_id), 0) FROM telemetry").fetchone()[0]


def live_batch(path, targets, cursor):
    # Snapshot both the watermark and rows: unrelated traffic must not make
    # idle subscriptions repeatedly scan all intervening unauthorized records.
    with connect(path) as database:
        database.execute("BEGIN")
        frontier = database.execute("SELECT trimmed_through FROM history_state").fetchone()
        if frontier and cursor < frontier[0]:
            raise StreamFailure("STREAM_GAP", "Live cache expired; catch up via history.", 1013)
        high = database.execute("SELECT COALESCE(MAX(record_id), 0) FROM telemetry").fetchone()[0]
        clauses = " OR ".join("(node_id=? AND collector_id=? AND tag_id=?)" for _ in targets)
        parameters = [cursor, high]
        for target in targets:
            parameters.extend((str(target.node_id), target.device_id, target.point_id))
        rows = database.execute(
            f"SELECT * FROM telemetry WHERE record_id>? AND record_id<=? AND ({clauses}) "
            "ORDER BY record_id LIMIT ?", (*parameters, MAX_BACKLOG + 1),
        ).fetchall()
    if len(rows) > MAX_BACKLOG:
        raise StreamFailure("STREAM_GAP", "Consumer fell behind; reconnect for a new live stream.", 1013)
    selected = rows[:BATCH_SIZE]
    next_cursor = selected[-1]["record_id"] if len(rows) > BATCH_SIZE else high
    return [event_from_row(row) for row in selected], next_cursor


def install_realtime_routes(application):
    connections = StreamConnections()
    application.state.stream_connections = connections

    @application.websocket("/api/v1/stream")
    async def stream(socket: WebSocket):
        settings = socket.app.state.settings
        origin = socket.headers.get("origin")
        # Keys never belong in URL query strings; do not echo rejected input.
        if socket.query_params or (origin is not None and origin not in settings.stream_allowed_origins):
            await socket.close(code=1008, reason="Origin or URL is not allowed.")
            return
        reserved, identity = False, None
        send_lock = asyncio.Lock()

        async def send(message):
            try:
                async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                    async with send_lock:
                        await socket.send_json(message)
            except TimeoutError as error:
                raise StreamFailure("SLOW_CONSUMER", "Sending timed out; reconnect for a new live stream.", 1013) from error

        try:
            connections.reserve()
            reserved = True
            await socket.accept()
            try:
                async with asyncio.timeout(AUTH_TIMEOUT_SECONDS):
                    auth = Authenticate.model_validate(await receive_object(socket, 4096))
                    token = auth.api_key.get_secret_value()
                    principal = await authorize(settings, token)
                candidate = principal.key_id or "bootstrap-admin"
                connections.bind(candidate)
                identity = candidate
                async with asyncio.timeout(AUTH_TIMEOUT_SECONDS):
                    subscription = Subscribe.model_validate(await receive_object(socket, 8192))
                    await authorize(settings, token, subscription.targets)
            except TimeoutError as error:
                raise StreamFailure("HANDSHAKE_TIMEOUT", "Authentication and subscription must complete promptly.") from error
            except ValidationError as error:
                raise StreamFailure("INVALID_MESSAGE", "Invalid authentication or subscription message.") from error

            cursor = await asyncio.to_thread(current_cursor, settings.database_path)
            await authorize(settings, token, subscription.targets)
            await send({"type": "subscribed", "spec_version": "1.0", "mode": "live",
                        "targets": [target.model_dump(mode="json") for target in subscription.targets]})

            async def publish():
                nonlocal cursor
                while True:
                    await authorize(settings, token, subscription.targets)
                    events, next_cursor = await asyncio.to_thread(
                        live_batch, settings.database_path, subscription.targets, cursor,
                    )
                    for event in events:
                        # Recheck before every send, including a long-running batch.
                        await authorize(settings, token, subscription.targets)
                        await send(event)
                    cursor = next_cursor
                    await asyncio.sleep(POLL_SECONDS)

            async def receive_controls():
                loop = asyncio.get_running_loop()
                window, count = loop.time(), 0
                while True:
                    message = await receive_object(socket, 256)
                    now = loop.time()
                    if now - window >= CONTROL_WINDOW_SECONDS:
                        window, count = now, 0
                    count += 1
                    if count > MAX_CONTROL_MESSAGES:
                        raise StreamFailure("RATE_LIMIT", "Too many control messages.")
                    if message != {"type": "ping"}:
                        raise StreamFailure("INVALID_MESSAGE", "Only ping is supported after subscribing.")
                    await authorize(settings, token, subscription.targets)
                    await send({"type": "pong"})

            # Structured lifetime: an ASGI cancellation or either worker ending
            # cancels its sibling and joins it before releasing the connection.
            failure = None
            async with anyio.create_task_group() as workers:
                async def supervise(worker):
                    nonlocal failure
                    try:
                        await worker()
                    except (StreamFailure, WebSocketDisconnect, OSError, sqlite3.Error) as error:
                        if failure is None:
                            failure = error
                    finally:
                        workers.cancel_scope.cancel()

                workers.start_soon(supervise, publish)
                workers.start_soon(supervise, receive_controls)
            if failure is not None:
                raise failure
        except StreamFailure as error:
            # A stalled transport may not accept even the error; closing still
            # has a time bound and never stalls unrelated subscribers.
            try:
                if reserved:
                    await send({"type": "error", "code": error.code, "message": error.message})
            except (StreamFailure, WebSocketDisconnect, RuntimeError, OSError):
                pass
            # Even if the peer cannot receive the error frame, still attempt
            # a bounded close instead of leaving its transport open.
            try:
                async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                    await socket.close(code=error.close_code, reason=error.code)
            except (TimeoutError, WebSocketDisconnect, RuntimeError, OSError):
                pass
        except sqlite3.Error:
            try:
                async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                    await socket.close(code=1011, reason="STORAGE_UNAVAILABLE")
            except (TimeoutError, WebSocketDisconnect, RuntimeError, OSError):
                pass
        except (WebSocketDisconnect, OSError):
            pass
        finally:
            # No await here: even cancellation during a handshake reclaims quota.
            if reserved:
                connections.release(identity)
