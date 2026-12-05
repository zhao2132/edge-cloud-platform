"""Consumer authorization / 接入方角色与节点、测点授权，不接受边缘令牌。"""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import secrets
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, StrictBool, field_validator, model_validator

from app.config import Settings
from app.database import connect
from app.models import DeviceId

Role = Literal["admin", "viewer", "operator"]
bearer = HTTPBearer(auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def token_digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def unauthorized() -> HTTPException:
    return HTTPException(401, "Invalid or missing token", headers={"WWW-Authenticate": "Bearer"})


class Grant(BaseModel):
    """Both point identifiers absent means all points of this one node."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    node_id: UUID
    collector_id: DeviceId | None = None
    tag_id: DeviceId | None = None
    can_write: StrictBool = False

    @field_validator("collector_id", "tag_id")
    @classmethod
    def canonical_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.isascii() or not value.isdecimal() or len(value) > 20:
            raise ValueError("Identifier must be a decimal uint64 string.")
        if int(value) > 2**64 - 1:
            raise ValueError("Identifier exceeds uint64.")
        return str(int(value))

    @model_validator(mode="after")
    def complete_target(self):
        if (self.collector_id is None) != (self.tag_id is None):
            raise ValueError("Specify both collector_id and tag_id, or neither for a node grant.")
        return self


@dataclass(frozen=True)
class Principal:
    role: Role
    key_id: str | None
    grants: tuple[Grant, ...] = ()

    def permits(self, node_id, collector_id=None, tag_id=None, *, write=False) -> bool:
        """No target ids asks whether at least one point of a node is visible."""
        if (collector_id is None) != (tag_id is None):
            return False
        if self.role == "admin":
            return True
        if write and self.role != "operator":
            return False
        try:
            node = UUID(str(node_id))
            collector = None if collector_id is None else Grant.canonical_id(str(collector_id))
            tag = None if tag_id is None else Grant.canonical_id(str(tag_id))
        except (ValueError, TypeError):
            return False
        for grant in self.grants:
            if grant.node_id != node or (write and not grant.can_write):
                continue
            if collector is None or grant.collector_id is None:
                return True
            if (grant.collector_id, grant.tag_id) == (collector, tag):
                return True
        return False


def initialize_access(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS api_keys (
            key_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('viewer', 'operator')),
            token_hash TEXT NOT NULL UNIQUE,
            grants_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            revoked_at TEXT
        )""")


def authenticate_token(settings: Settings, raw: str | None) -> Principal:
    """Re-read expiry/revocation on every request and every protected WS delivery."""
    if not isinstance(raw, str) or not raw:
        raise unauthorized()
    try:
        if len(raw) > 4096:
            raise unauthorized()
        digest = token_digest(raw)
    except UnicodeError:
        raise unauthorized() from None
    if secrets.compare_digest(digest, token_digest(settings.admin_token)):
        return Principal(role="admin", key_id=None)
    with connect(settings.database_path) as connection:
        row = connection.execute("SELECT * FROM api_keys WHERE token_hash = ?", (digest,)).fetchone()
    if row is None or row["revoked_at"] is not None:
        raise unauthorized()
    if row["expires_at"] is not None and datetime.fromisoformat(row["expires_at"]) <= utc_now():
        raise unauthorized()
    return Principal(role=row["role"], key_id=row["key_id"],
                     grants=tuple(Grant.model_validate(item) for item in json.loads(row["grants_json"])))


def require_principal(request: Request, credentials: Credentials) -> Principal:
    return authenticate_token(request.app.state.settings, credentials.credentials if credentials else None)


def require_admin(principal: Annotated[Principal, Depends(require_principal)]) -> Principal:
    if principal.role != "admin":
        raise HTTPException(403, "Administrator permission required")
    return principal
