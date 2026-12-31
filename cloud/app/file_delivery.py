"""Small, versioned, per-node downloads. Only the bicycle prompt slot is enabled."""
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from starlette.concurrency import run_in_threadpool

from app import browser_accounts
from app.access import require_admin, utc_now
from app.commands_api import require_existing_node
from app.database import connect
from app.prompt_audio import MAX_BYTES, inspect_wav


SLOT = "/files/bike-prompt"
BASE = "/api/v1/nodes/{node_id}"
FIELDS = """node_id, delivery_id, version, sha256, size, duration_ms, status, code,
            created_at, claimed_at, finished_at, attempts, created_by"""
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Installed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: StrictInt = Field(ge=1, le=2**53 - 1)
    sha256: Digest
    plays: StrictInt = Field(ge=0, le=2**53 - 1)


class Poll(BaseModel):
    model_config = ConfigDict(extra="forbid")
    installed: Installed | None


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: StrictInt = Field(ge=1, le=2**53 - 1)
    sha256: Digest
    code: Literal["VERIFIED", "HASH_MISMATCH", "INVALID_AUDIO", "STALE_VERSION"]


def initialize_files(path):
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS prompt_nodes (
            node_id TEXT PRIMARY KEY REFERENCES nodes(node_id),
            version INTEGER, sha256 TEXT, plays INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS prompt_files (
            node_id TEXT NOT NULL REFERENCES prompt_nodes(node_id), delivery_id TEXT NOT NULL,
            version INTEGER NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
            duration_ms INTEGER NOT NULL, payload BLOB,
            status TEXT NOT NULL CHECK(status IN ('PENDING','CLAIMED','APPLIED','FAILED','CANCELLED')),
            code TEXT, created_at TEXT NOT NULL, claimed_at TEXT, finished_at TEXT,
            attempts INTEGER NOT NULL DEFAULT 0, created_by TEXT NOT NULL,
            PRIMARY KEY(node_id, delivery_id), UNIQUE(node_id, version))""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS prompt_one_open ON prompt_files(node_id)
            WHERE status IN ('PENDING','CLAIMED')""")


def get_delivery(db, node, delivery):
    row = db.execute(f"SELECT {FIELDS} FROM prompt_files WHERE node_id=? AND delivery_id=?",
                     (node, delivery)).fetchone()
    if row is None:
        raise HTTPException(404, "File delivery not found")
    return dict(row)


def assert_writer(db, actor):
    if not isinstance(actor, browser_accounts.BrowserSession):
        return "admin_api"
    current = browser_accounts.lookup_session_in(db, actor.token)
    if current is None:
        raise HTTPException(401, "Session expired")
    require_admin(current.principal)
    return current.username


def queue_file(path, actor, node, delivery, data):
    try:
        duration = inspect_wav(data)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    digest = sha256(data).hexdigest()
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        author = assert_writer(db, actor)
        require_existing_node(db, node)
        if not db.execute("SELECT 1 FROM prompt_nodes WHERE node_id=?", (node,)).fetchone():
            raise HTTPException(409, "Node has not advertised the bicycle prompt slot")
        previous = db.execute("SELECT sha256 FROM prompt_files WHERE node_id=? AND delivery_id=?",
                              (node, delivery)).fetchone()
        if previous:
            if previous[0] != digest:
                raise HTTPException(409, "Delivery ID already used for different content")
            return get_delivery(db, node, delivery)
        if db.execute("""SELECT 1 FROM prompt_files WHERE node_id=?
                         AND status IN ('PENDING','CLAIMED')""", (node,)).fetchone():
            raise HTTPException(409, "Another delivery is in progress")
        version = db.execute("SELECT COALESCE(MAX(version),0)+1 FROM prompt_files WHERE node_id=?",
                             (node,)).fetchone()[0]
        db.execute("""INSERT INTO prompt_files
            (node_id, delivery_id, version, sha256, size, duration_ms, payload, status, created_at, created_by)
            VALUES (?,?,?,?,?,?,?,'PENDING',?,?)""",
            (node, delivery, version, digest, len(data), duration, data, utc_now().isoformat(), author))
        # Retain recent audio and the last good version even after a series of failed uploads.
        db.execute("""UPDATE prompt_files SET payload=NULL WHERE node_id=? AND version<=?
            AND payload IS NOT NULL AND version<>(
                SELECT COALESCE(MAX(version),0) FROM prompt_files WHERE node_id=? AND status='APPLIED')""",
            (node, version - 10, node))
        return get_delivery(db, node, delivery)


def audio_response(db, node, delivery, *, claimed_only=False):
    row = db.execute("SELECT status,payload FROM prompt_files WHERE node_id=? AND delivery_id=?",
                     (node, delivery)).fetchone()
    if not row or row["payload"] is None or (claimed_only and row["status"] != "CLAIMED"):
        raise HTTPException(404, "Audio unavailable")
    return Response(row["payload"], media_type="audio/wav", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": 'attachment; filename="bike-prompt.wav"',
    })


def install_file_views(router, read_admin, write_admin):
    @router.get(SLOT, dependencies=[Depends(read_admin)])
    def history(node_id: UUID, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        node = str(node_id)
        with connect(request.app.state.settings.database_path) as db:
            db.execute("BEGIN")
            require_existing_node(db, node)
            state = db.execute("SELECT version,sha256,plays FROM prompt_nodes WHERE node_id=?",
                               (node,)).fetchone()
            rows = db.execute(f"""SELECT {FIELDS} FROM prompt_files WHERE node_id=?
                ORDER BY version DESC LIMIT 10""", (node,))
            return {"supported": state is not None, "installed": dict(state) if state and state[0] else None,
                    "items": [dict(row) for row in rows]}

    @router.put(SLOT + "/{delivery_id}", openapi_extra={"requestBody": {
        "required": True, "content": {"audio/wav": {"schema": {"type": "string", "format": "binary"}}}}})
    async def upload(node_id: UUID, delivery_id: UUID, request: Request, response: Response,
                     actor=Depends(write_admin)):
        response.headers["Cache-Control"] = "no-store"
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "audio/wav":
            raise HTTPException(415, "Expected audio/wav")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, "Prompt exceeds 512 KiB")
            data.extend(chunk)
        return await run_in_threadpool(queue_file, request.app.state.settings.database_path, actor,
                                       str(node_id), str(delivery_id), bytes(data))

    @router.get(SLOT + "/{delivery_id}/preview", dependencies=[Depends(read_admin)])
    def preview(node_id: UUID, delivery_id: UUID, request: Request):
        with connect(request.app.state.settings.database_path) as db:
            return audio_response(db, str(node_id), str(delivery_id))

    @router.post(SLOT + "/{delivery_id}/cancel")
    def cancel(node_id: UUID, delivery_id: UUID, request: Request, actor=Depends(write_admin)):
        node, delivery = str(node_id), str(delivery_id)
        with connect(request.app.state.settings.database_path) as db:
            db.execute("BEGIN IMMEDIATE")
            assert_writer(db, actor)
            row = get_delivery(db, node, delivery)
            if row["status"] == "CANCELLED":
                return row
            if row["status"] != "PENDING":
                raise HTTPException(409, "Only unclaimed deliveries can be cancelled")
            db.execute("""UPDATE prompt_files SET status='CANCELLED',finished_at=?
                WHERE node_id=? AND delivery_id=?""", (utc_now().isoformat(), node, delivery))
            return get_delivery(db, node, delivery)


def install_file_routes(application, require_node):
    router = APIRouter(prefix=BASE, tags=["File delivery / 文件下发"])
    install_file_views(router, require_admin, require_admin)

    @router.post(SLOT + "/claim")
    def claim(body: Poll, request: Request, response: Response, node: str = Depends(require_node)):
        response.headers["Cache-Control"] = "no-store"
        state = body.installed
        with connect(request.app.state.settings.database_path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO prompt_nodes VALUES (?,?,?,?) ON CONFLICT(node_id) DO UPDATE SET
                version=excluded.version, sha256=excluded.sha256, plays=excluded.plays
                WHERE version IS NOT excluded.version OR sha256 IS NOT excluded.sha256 OR plays IS NOT excluded.plays""",
                (node, state.version if state else None, state.sha256 if state else None,
                 state.plays if state else None))
            row = db.execute("""SELECT delivery_id FROM prompt_files WHERE node_id=?
                                AND status IN ('PENDING','CLAIMED')""", (node,)).fetchone()
            if not row:
                return {"delivery": None}
            db.execute("""UPDATE prompt_files SET status='CLAIMED',attempts=attempts+1,
                claimed_at=COALESCE(claimed_at,?) WHERE node_id=? AND delivery_id=?""",
                (utc_now().isoformat(), node, row[0]))
            item = get_delivery(db, node, row[0])
            return {"delivery": {key: item[key] for key in
                                 ("node_id", "delivery_id", "version", "sha256", "size", "status")}}

    @router.get(SLOT + "/{delivery_id}/content")
    def download(delivery_id: UUID, request: Request, node: str = Depends(require_node)):
        with connect(request.app.state.settings.database_path) as db:
            return audio_response(db, node, str(delivery_id), claimed_only=True)

    @router.post(SLOT + "/{delivery_id}/result")
    def result(delivery_id: UUID, body: Receipt, request: Request, node: str = Depends(require_node)):
        delivery = str(delivery_id)
        with connect(request.app.state.settings.database_path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = get_delivery(db, node, delivery)
            if row["version"] != body.version or row["sha256"] != body.sha256:
                raise HTTPException(409, "Receipt does not match this delivery")
            if row["status"] in ("APPLIED", "FAILED") and row["code"] == body.code:
                return row
            if row["status"] != "CLAIMED":
                raise HTTPException(409, "Delivery is not awaiting a receipt")
            status = "APPLIED" if body.code == "VERIFIED" else "FAILED"
            db.execute("""UPDATE prompt_files SET status=?,code=?,finished_at=?
                WHERE node_id=? AND delivery_id=?""",
                (status, body.code, utc_now().isoformat(), node, delivery))
            if status == "APPLIED":
                db.execute("UPDATE prompt_nodes SET version=?,sha256=?,plays=0 WHERE node_id=?",
                           (body.version, body.sha256, node))
            return get_delivery(db, node, delivery)

    application.include_router(router)
