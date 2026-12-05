"""Authenticated HTTP / 使用独立凭据访问边缘和云端，拒绝重定向。"""

import json
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from bluebird_sdk import BlueBirdClient

from bridge.config import BridgeConfig, BridgeError, load_credentials


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_request(request, timeout):
    return build_opener(NoRedirect()).open(request, timeout=timeout)


def edge_client(config: BridgeConfig) -> BlueBirdClient:
    instance_id, secret_key = load_credentials(config.bluebird_credentials_file)
    return BlueBirdClient(
        config.bluebird_url, instance_id, secret_key, scopes=("read",),
        timeout_seconds=config.timeout_seconds, retry_count=0, opener=open_request,
    )


def command_client(config: BridgeConfig) -> BlueBirdClient:
    if not config.enable_commands:
        raise BridgeError("Command execution disabled / 未启用指令执行。")
    instance_id, secret_key = load_credentials(config.bluebird_credentials_file)
    return BlueBirdClient(
        config.bluebird_url, instance_id, secret_key, scopes=("read", "write"),
        timeout_seconds=config.timeout_seconds, retry_count=0, opener=open_request,
    )


def cloud_request(base_url: str, token: str, path: str, body: dict, *, timeout: float = 5,
                  expected_status: int = 201, opener=open_request) -> dict:
    request = Request(
        base_url.rstrip("/") + path, method="POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        data=json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8"),
    )
    try:
        with opener(request, timeout=timeout) as response:
            if response.status != expected_status:
                raise BridgeError("Unexpected cloud status / 云端未确认此次操作。")
            result = json.load(response)
            if not isinstance(result, dict):
                raise BridgeError("Invalid cloud response / 云端返回格式不正确。")
            return result
    except HTTPError as error:
        raise BridgeError(f"Cloud HTTP {error.code} / 云端拒绝或未能处理请求。") from error
    except (URLError, OSError, HTTPException, ValueError) as error:
        raise BridgeError("Cloud unavailable / 云端连接失败或返回无效内容。") from error
