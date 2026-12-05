"""API key lifecycle / 管理员创建、查看、撤销接入密钥；权限通过轮换变更。"""

from datetime import timezone
import json
import secrets
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.access import Grant, require_admin, token_digest, utc_now
from app.commands_api import cancel_pending_for_invalid_keys
from app.database import connect
from app.models import Name


class KeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    name: Name
    role: Literal["viewer", "operator"]
    grants: list[Grant] = Field(min_length=1, max_length=256)
    expires_at: AwareDatetime | None = None

    @field_validator("expires_at")
    @classmethod
    def future_expiry(cls, value):
        if value is not None:
            value = value.astimezone(timezone.utc)
            if value <= utc_now():
                raise ValueError("Expiry must be in the future.")
        return value

    @model_validator(mode="after")
    def valid_grants(self):
        targets = {(item.node_id, item.collector_id, item.tag_id) for item in self.grants}
        if len(targets) != len(self.grants):
            raise ValueError("Duplicate grants are not allowed.")
        if self.role == "viewer" and any(item.can_write for item in self.grants):
            raise ValueError("Viewer keys cannot have write grants.")
        return self


class KeyView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key_id: UUID
    name: str
    role: Literal["viewer", "operator"]
    grants: list[Grant]
    created_at: AwareDatetime
    expires_at: AwareDatetime | None
    revoked_at: AwareDatetime | None


class KeyCreated(KeyView):
    api_key: str = Field(repr=False)


def key_view(row) -> KeyView:
    return KeyView(key_id=row["key_id"], name=row["name"], role=row["role"],
                   grants=json.loads(row["grants_json"]), created_at=row["created_at"],
                   expires_at=row["expires_at"], revoked_at=row["revoked_at"])


def install_key_views(router: APIRouter, read_admin, write_admin) -> None:
    """Share lifecycle semantics between bearer credentials and browser sessions."""
    @router.post("/api-keys", response_model=KeyCreated, status_code=201,
                 dependencies=[Depends(write_admin)])
    def create_key(body: KeyCreate, request: Request, response: Response):
        key_id, raw_key = str(uuid4()), "enk_" + secrets.token_urlsafe(32)
        now = utc_now()
        with connect(request.app.state.settings.database_path) as connection:
            for node_id in {str(item.node_id) for item in body.grants}:
                if connection.execute("SELECT 1 FROM nodes WHERE node_id = ?", (node_id,)).fetchone() is None:
                    raise HTTPException(404, "Grant node not found")
            connection.execute("""INSERT INTO api_keys
                (key_id, name, role, token_hash, grants_json, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (key_id, body.name, body.role, token_digest(raw_key),
                 json.dumps([item.model_dump(mode="json") for item in body.grants]), now.isoformat(),
                 body.expires_at.isoformat() if body.expires_at is not None else None))
            row = connection.execute("SELECT * FROM api_keys WHERE key_id = ?", (key_id,)).fetchone()
        response.headers["Cache-Control"] = "no-store"
        return KeyCreated(**key_view(row).model_dump(), api_key=raw_key)

    @router.get("/api-keys", response_model=list[KeyView], dependencies=[Depends(read_admin)])
    def list_keys(request: Request, response: Response):
        with connect(request.app.state.settings.database_path) as connection:
            rows = connection.execute("SELECT * FROM api_keys ORDER BY created_at, key_id").fetchall()
        response.headers["Cache-Control"] = "no-store"
        return [key_view(row) for row in rows]

    @router.post("/api-keys/{key_id}/revoke", response_model=KeyView, dependencies=[Depends(write_admin)])
    def revoke_key(key_id: UUID, request: Request, response: Response):
        with connect(request.app.state.settings.database_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM api_keys WHERE key_id = ?", (str(key_id),)).fetchone()
            if row is None:
                raise HTTPException(404, "API key not found")
            if row["revoked_at"] is None:
                connection.execute("UPDATE api_keys SET revoked_at = ? WHERE key_id = ?",
                                   (utc_now().isoformat(), str(key_id)))
                row = connection.execute("SELECT * FROM api_keys WHERE key_id = ?", (str(key_id),)).fetchone()
            cancel_pending_for_invalid_keys(connection, utc_now())
        response.headers["Cache-Control"] = "no-store"
        return key_view(row)


def install_key_routes(application: FastAPI) -> None:
    router = APIRouter(prefix="/api", tags=["API keys / 接入密钥"])
    install_key_views(router, require_admin, require_admin)
    application.include_router(router)
