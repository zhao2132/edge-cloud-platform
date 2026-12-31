"""Shared file locations and safe credential handling for local containers."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
from uuid import UUID


ORIGIN = "http://127.0.0.1:18080"
STATE = Path("/state")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class DeploymentError(RuntimeError):
    """Safe to display without exposing credentials or response bodies."""


@dataclass(frozen=True)
class Paths:
    state: Path = STATE

    @property
    def database(self):
        return self.state / "cloud" / "cloud.sqlite3"

    @property
    def admin_token(self):
        return self.state / "cloud-secret" / "admin-token"

    @property
    def access(self):
        return self.state / "demo-access" / "access.json"

    @property
    def pump_state(self):
        return self.state / "pump-state" / "device.sqlite3"

    @property
    def bike_state(self):
        return self.state / "bike-state" / "device.sqlite3"

    def node(self, kind):
        if kind not in {"pump", "bike"}:
            raise ValueError("Unknown simulated edge type.")
        return self.state / (kind + "-credentials") / "node.json"


def private_write(path, data, *, create=False):
    """Write a private file atomically, or publish only if the name is absent."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkstemp uses mode 0600 even if the process umask permits broader access.
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
        # Keep directory-entry durability consistent with the file on Linux.
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_private(path):
    """Reject unsafe permissions as well as oversized or nonregular files."""
    if path.is_symlink() or not path.is_file():
        raise DeploymentError(f"Missing or invalid credential file: {path.name}.")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise DeploymentError(f"Credential file {path.name} must have mode 0600.")
    with path.open("rb") as stream:
        data = stream.read(16385)
    if len(data) > 16384:
        raise DeploymentError(f"Invalid credential file: {path.name}.")
    return data


def read_json(path):
    try:
        value = json.loads(read_private(path))
    except (ValueError, UnicodeError, RecursionError):
        raise DeploymentError(f"Invalid credential file: {path.name}.") from None
    if not isinstance(value, dict):
        raise DeploymentError(f"Invalid credential file: {path.name}.")
    return value


def write_json(path, value, *, create=False):
    private_write(path, (json.dumps(value, indent=2) + "\n").encode("utf-8"), create=create)


def read_admin_token(paths):
    try:
        token = read_private(paths.admin_token).decode("ascii").strip()
    except UnicodeError:
        raise DeploymentError("Invalid cloud admin token file.") from None
    if not TOKEN.fullmatch(token):
        raise DeploymentError("Invalid cloud admin token file.")
    return token


def ensure_admin_token(paths):
    """Never silently rotate a credential for an existing cloud database."""
    if not paths.admin_token.exists():
        if paths.database.exists():
            raise DeploymentError("Cloud database exists but admin token is missing; restore its secret volume.")
        try:
            private_write(paths.admin_token, (secrets.token_urlsafe(32) + "\n").encode("ascii"), create=True)
        except FileExistsError:
            # A simultaneous initial start may have published the same file.
            pass
    return read_admin_token(paths)


def canonical_node_id(value):
    try:
        return str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        raise DeploymentError("Invalid saved node identity.") from None


def validate_node(value):
    if value.get("version") != 1:
        raise DeploymentError("Unsupported node credential version.")
    token = value.get("node_token")
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise DeploymentError("Invalid saved node token.")
    canonical_node_id(value.get("node_id"))
    if "alarm_initialized" in value and type(value["alarm_initialized"]) is not bool:
        raise DeploymentError("Invalid saved alarm initialization state.")
    return value
