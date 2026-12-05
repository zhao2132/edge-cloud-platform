"""HTTP demo of a simulated edge node / 用模拟数据验证云端，不连接真实设备。"""

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import dotenv_values


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")
    env = {**dotenv_values(Path(__file__).resolve().parents[1] / ".env"), **os.environ}
    admin_token = env.get("CLOUD_ADMIN_TOKEN")
    if not admin_token:
        raise SystemExit("Run python scripts/init_local.py first / 请先生成本机配置。")

    def call(method: str, route: str, token: str | None = None, body=None):
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        request = Request(base_url + route, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=10) as response:
                return json.load(response)
        except HTTPError as error:
            raise SystemExit(f"HTTP {error.code}: {error.read().decode('utf-8')}") from error
        except URLError as error:
            raise SystemExit(f"Cannot reach cloud / 无法连接云端: {error.reason}") from error

    if call("GET", "/health") != {"status": "ok"}:
        raise SystemExit("Cloud health check failed.")
    print("1. Cloud is healthy / 云端已启动")
    # Admin provisions credentials; the simulated node only uses its node token below.
    node = call("POST", "/api/nodes", admin_token, {"name": "demo-edge / 模拟边缘节点"})
    node_id, node_token = node["node_id"], node["node_token"]
    print(f"2. Registered node / 已注册节点: {node_id}")
    route = f"/api/nodes/{node_id}"
    call("POST", route + "/heartbeat", node_token)
    print("3. Heartbeat accepted / 心跳已确认")
    readings = [26.5, 26.8, 27.1]
    for value in readings:
        call("POST", route + "/telemetry", node_token, {
            "collector_id": "101", "tag_id": "1001", "name": "temperature / 温度",
            "value": value, "quality": "NORMAL",
            "observed_at": datetime.now(timezone.utc).isoformat(),
        })
    records = call("GET", route + "/telemetry", admin_token)
    if [item["value"] for item in records] != list(reversed(readings)):
        raise SystemExit("Telemetry verification failed / 数据回读不一致。")
    online = next(item for item in call("GET", "/api/nodes", admin_token) if item["node_id"] == node_id)
    if not online["is_online"]:
        raise SystemExit("Node should be online / 节点在线状态不正确。")
    print(f"4. Stored and read back / 已入库并回读: {[item['value'] for item in records]}")
    print("5. Node is online / 节点在线")
    print("Simulation passed; no physical device connected / 模拟联调通过，未连接真实设备。")


if __name__ == "__main__":
    main()
