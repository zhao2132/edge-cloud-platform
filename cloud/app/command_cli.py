"""Administrator command CLI / 创建、查询指令及人工确认解除暂停。"""

import argparse
import json
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid4

from pydantic import ValidationError

from app.command_models import CommandCreate, ReleaseUnknown
from app.config import Settings


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloud-url", default="http://127.0.0.1:8000")
    parser.add_argument("--node-id", type=UUID, required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create", help="Create one write command / 创建写指令")
    create.add_argument("--collector-id", required=True)
    create.add_argument("--tag-id", required=True)
    create.add_argument("--value", required=True, help="JSON scalar, e.g. 30.0, true, or a quoted string")
    create.add_argument("--ttl", type=int, default=60)
    create.add_argument("--command-id", type=UUID, default=None)
    actions.add_parser("list", help="List recent commands / 查询最近指令")
    show = actions.add_parser("show", help="Inspect one command / 查询单条指令")
    show.add_argument("command_id", type=UUID)
    release = actions.add_parser("release", help="Manual acknowledgement; never retries / 人工解除暂停，不重试旧指令")
    release.add_argument("command_id", type=UUID)
    release.add_argument("--confirm-no-execution-in-progress", action="store_true", required=True,
                         help="Stop old workers and check no pending execution remains / 先停止旧工作进程并确认无未完成或挂起写入")
    release.add_argument("--note", required=True)
    args = parser.parse_args()
    try:
        url = urlsplit(args.cloud_url)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username
                or url.password or url.query or url.fragment or any(c.isspace() for c in args.cloud_url)):
            raise ValueError("Invalid cloud base URL")
        _ = url.port
        route = f"/api/nodes/{args.node_id}/commands"
        body, method = None, "GET"
        if args.action == "create":
            command = CommandCreate(
                command_id=args.command_id or uuid4(), collector_id=args.collector_id, tag_id=args.tag_id,
                value=json.loads(args.value), ttl_seconds=args.ttl,
            )
            body, method = command.model_dump(mode="json"), "POST"
            print(f"Command ID / 指令编号: {command.command_id}", flush=True)
            print("If the response is lost, reuse this ID / 响应丢失时请保留并复用此编号。", flush=True)
        elif args.action == "show":
            route += f"/{args.command_id}"
        elif args.action == "release":
            route += f"/{args.command_id}/release"
            body = ReleaseUnknown(
                confirmed_no_execution_in_progress=args.confirm_no_execution_in_progress, note=args.note,
            ).model_dump(mode="json")
            method = "POST"
        request = Request(
            args.cloud_url.rstrip("/") + route, method=method,
            headers={"Authorization": "Bearer " + Settings.from_env().admin_token, "Content-Type": "application/json"},
            data=json.dumps(body, allow_nan=False).encode() if body is not None else None,
        )
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            print(json.dumps(json.load(response), ensure_ascii=False, indent=2))
        return 0
    except HTTPError as error:
        print(f"Cloud HTTP {error.code} / 云端拒绝或未能处理请求。")
    except (URLError, OSError, HTTPException):
        print("Connection failed; outcome may be unknown / 连接失败，请按同一指令编号查询状态。")
    except (ValidationError, ValueError):
        print("Invalid arguments/configuration / 请检查参数格式和本机管理员配置。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
