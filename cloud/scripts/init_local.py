"""Generate local configuration once / 生成本机配置，保留已有配置。"""

import os
import secrets
from pathlib import Path

target = Path(__file__).resolve().parents[1] / ".env"
try:
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    print("Existing .env kept / 已有 .env 保持不变。")
else:
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(
            f"CLOUD_ADMIN_TOKEN={secrets.token_urlsafe(32)}\n"
            "CLOUD_DB_PATH=data/cloud.sqlite3\n"
            "CLOUD_OFFLINE_AFTER_SECONDS=90\n"
        )
    print("Created .env with a random admin token / 已生成本机随机管理员令牌。")
