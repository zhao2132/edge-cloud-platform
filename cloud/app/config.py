"""Local configuration / 本机配置，不把真实令牌写进源码。"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    admin_token: str = field(repr=False)
    database_path: Path = ROOT / "data" / "cloud.sqlite3"
    offline_after_seconds: int = 90
    stream_allowed_origins: tuple[str, ...] = ('http://127.0.0.1:18000', 'http://localhost:18000')
    timescale_dsn: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if len(self.admin_token) < 32:
            raise ValueError(
                "CLOUD_ADMIN_TOKEN must have at least 32 characters. "
                "Run: python scripts/init_local.py"
            )
        if self.offline_after_seconds < 1:
            raise ValueError("CLOUD_OFFLINE_AFTER_SECONDS must be positive.")
        if self.timescale_dsn is not None and not self.timescale_dsn.strip():
            raise ValueError("CLOUD_TIMESCALE_DSN must be set or omitted.")

    @classmethod
    def from_env(cls) -> "Settings":
        # Environment variables override .env / 系统环境变量优先于本机 .env。
        values = {**dotenv_values(ROOT / ".env"), **os.environ}
        db_path = Path(values.get("CLOUD_DB_PATH") or "data/cloud.sqlite3")
        if not db_path.is_absolute():
            db_path = ROOT / db_path
        return cls(
            admin_token=values.get("CLOUD_ADMIN_TOKEN") or "",
            database_path=db_path,
            timescale_dsn=values.get("CLOUD_TIMESCALE_DSN"),
            offline_after_seconds=int(values.get("CLOUD_OFFLINE_AFTER_SECONDS") or "90"),
            stream_allowed_origins=tuple(origin.strip() for origin in
                values.get('CLOUD_STREAM_ALLOWED_ORIGINS', 'http://127.0.0.1:18000,http://localhost:18000').split(',')
                if origin.strip()),
        )
