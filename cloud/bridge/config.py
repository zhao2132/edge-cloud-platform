"""Local bridge configuration / 边缘侧本机配置，不读取云端管理员令牌。"""

import json
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, StrictFloat, StrictInt, field_validator, model_validator

from app.models import DeviceId

ROOT = Path(__file__).resolve().parents[1]


class BridgeError(RuntimeError):
    """A safe diagnostic message; never include server bodies or credentials."""


class TagTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    collector_id: DeviceId
    tag_id: DeviceId

    @field_validator("collector_id", "tag_id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        if int(value) > 2**64 - 1:
            raise ValueError("Identifier exceeds uint64.")
        return str(int(value))


class WriteTarget(TagTarget):
    """Explicit write policy / 读取列表不会自动获得写入权限。"""
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, allow_inf_nan=False)
    value_type: Literal["number", "integer", "boolean", "string"]
    minimum: StrictInt | StrictFloat | None = None
    maximum: StrictInt | StrictFloat | None = None

    @model_validator(mode="after")
    def explicit_numeric_limits(self):
        if self.value_type in {"number", "integer"}:
            if self.minimum is None or self.maximum is None or self.minimum > self.maximum:
                raise ValueError("Numeric write targets require explicit valid minimum and maximum.")
        elif self.minimum is not None or self.maximum is not None:
            raise ValueError("Only numeric write targets accept limits.")
        return self

    def permits(self, value) -> bool:
        if self.value_type == "boolean":
            return type(value) is bool
        if self.value_type == "string":
            return type(value) is str and len(value) <= 1024
        accepted_types = (int,) if self.value_type == "integer" else (int, float)
        return type(value) in accepted_types and self.minimum <= value <= self.maximum


class BridgeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    bluebird_url: str
    bluebird_credentials_file: Path
    cloud_url: str
    cloud_node_id: UUID
    cloud_node_token: SecretStr = Field(repr=False, min_length=32)
    targets: list[TagTarget] = Field(min_length=1, max_length=10)
    source_timezone: str | None = None
    poll_seconds: float = Field(default=5, ge=1, le=60, allow_inf_nan=False)
    timeout_seconds: float = Field(default=5, gt=0, le=10, allow_inf_nan=False)
    enable_commands: StrictBool = False
    write_targets: list[WriteTarget] = Field(default_factory=list, max_length=10)
    journal_path: Path = ROOT / "data" / "command-journal.sqlite3"
    outbox_path: Path | None = None

    @field_validator("bluebird_url", "cloud_url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or any(char.isspace() for char in value)):
            raise ValueError("Use an HTTP(S) base URL without credentials, query or fragment.")
        _ = parsed.port  # Validate the optional port as well.
        return value.rstrip("/")

    @field_validator("targets")
    @classmethod
    def unique_targets(cls, values: list[TagTarget]) -> list[TagTarget]:
        if len({(item.collector_id, item.tag_id) for item in values}) != len(values):
            raise ValueError("Duplicate tag targets.")
        return values

    @field_validator("write_targets")
    @classmethod
    def unique_write_targets(cls, values):
        return cls.unique_targets(values)

    @model_validator(mode="after")
    def explicit_write_enablement(self):
        if self.enable_commands and not self.write_targets:
            raise ValueError("Command execution requires an explicit write allowlist.")
        return self

    @field_validator("source_timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (KeyError, ValueError) as error:
                raise ValueError("Unknown source timezone.") from error
        return value

    @classmethod
    def load(cls, path: Path) -> "BridgeConfig":
        try:
            config = cls.model_validate_json(path.read_text(encoding="utf-8"))
            if not config.bluebird_credentials_file.is_absolute():
                config.bluebird_credentials_file = (path.parent / config.bluebird_credentials_file).resolve()
            if not config.journal_path.is_absolute():
                config.journal_path = (path.parent / config.journal_path).resolve()
            if config.outbox_path is not None and not config.outbox_path.is_absolute():
                config.outbox_path = (path.parent / config.outbox_path).resolve()
            return config
        except (OSError, ValueError) as error:
            raise BridgeError("Cannot load bridge config / 请检查本机桥接配置和字段。") from error


def load_credentials(path: Path) -> tuple[str, str]:
    """Read the existing instance credentials locally; never send them to cloud."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict):
            raise ValueError()
        values = {key.casefold(): value for key, value in payload.items()}
        instance_id, secret_key = values["instanceid"], values["secretkey"]
        if not all(isinstance(value, str) and value.strip() for value in (instance_id, secret_key)):
            raise ValueError()
        return instance_id, secret_key
    except (OSError, ValueError, KeyError) as error:
        raise BridgeError("Cannot load BlueBird credentials / 无法读取本机 BlueBird 凭据。") from error
