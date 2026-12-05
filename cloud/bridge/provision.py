"""One-time node provisioning / 管理员一次性配置，运行适配器时无需管理员令牌。"""

import argparse
import json
import os
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values
from pydantic import ValidationError

from app.models import NodeCreate, NodeCreated
from bridge.config import ROOT, BridgeConfig, BridgeError, TagTarget, load_credentials
from bridge.transport import cloud_request


def provision(config: BridgeConfig, name: str, admin_token: str, output: Path, send=cloud_request) -> None:
    body = NodeCreate(name=name).model_dump()
    if not admin_token:
        raise BridgeError("Missing cloud administrator token / 请先配置云端管理员令牌。")
    # Reserve the file before registering, so repeated runs cannot overwrite credentials.
    try:
        descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as error:
        raise BridgeError("Config already exists / 已有配置不会被覆盖，也不会重复注册节点。") from error
    registered = False
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            returned = send(config.cloud_url, admin_token, "/api/nodes", body, timeout=config.timeout_seconds)
            node = NodeCreated.model_validate(returned)
            registered = True
            data = config.model_dump(mode="json")
            data["cloud_node_id"] = str(node.node_id)
            data["cloud_node_token"] = node.node_token
            BridgeConfig.model_validate(data)
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except (BridgeError, OSError, ValueError):
        # Only remove the new empty/incomplete file created by this invocation.
        output.unlink(missing_ok=True)
        if registered:
            raise BridgeError("Node registered but config save failed / 节点已注册但本机配置保存失败。") from None
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--bluebird-url", default="http://127.0.0.1:9166")
    parser.add_argument("--cloud-url", default="http://127.0.0.1:8000")
    parser.add_argument("--credentials-file", required=True, type=Path)
    parser.add_argument("--tag", required=True, action="append", help="collector_id:tag_id; repeat for multiple tags")
    parser.add_argument("--source-timezone", default=None)
    parser.add_argument("--output", type=Path, default=ROOT / ".bridge.json")
    args = parser.parse_args()
    try:
        targets = []
        for value in args.tag:
            collector_id, tag_id = value.split(":")
            targets.append(TagTarget(collector_id=collector_id, tag_id=tag_id))
        config = BridgeConfig(
            bluebird_url=args.bluebird_url, cloud_url=args.cloud_url,
            bluebird_credentials_file=args.credentials_file.resolve(),
            cloud_node_id=UUID(int=0), cloud_node_token="pending-registration-token-" + "0" * 32,
            targets=targets, source_timezone=args.source_timezone,
        )
        load_credentials(config.bluebird_credentials_file)
        env = {**dotenv_values(ROOT / ".env"), **os.environ}
        provision(config, args.name, env.get("CLOUD_ADMIN_TOKEN") or "", args.output.resolve())
        print("Node provisioned; credentials saved locally / 节点已注册，凭据仅保存到本机配置。")
        return 0
    except BridgeError as error:
        print(str(error))
    except (ValidationError, ValueError, OSError):
        print("Provisioning failed / 请检查参数、云端地址和本机文件权限。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
