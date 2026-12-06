# 云边接入协议 · Edge–cloud protocol 1.0

本项目定义的应用协议（application protocol）让不同来源的边缘节点上报同一种遥测数据，让外部系统按测点订阅，让具备写权限的调用者获得设备执行回执。节点通过出站连接上报、领取指令和返回结果，云端无需主动连接工厂内网。

Edge nodes initiate outbound connections to upload readings, claim commands and report outcomes. A consumer subscribes to a point regardless of the edge implementation that produced it.

## 版本与身份 · Version and identity

接入方先读取 `GET /api/v1/protocol`，核对 `spec_version` 为字符串 `"1.0"`。该端点提供遥测、事件、指令和回执的 JSON Schema；运行中服务的 `/openapi.json` 提供完整 HTTP 路径。v1 遥测请求只发送已定义字段，未知版本或额外字段会得到 HTTP 422。请求使用 UTF-8 JSON，远程连接使用 HTTPS / WSS。下文的 `{node}` 是已注册节点的 UUID。

| 身份 / Identity | 获取凭证与使用范围 |
| --- | --- |
| 管理员 / Administrator | 使用管理员凭证调用 `POST /api/nodes` 并提交 `{"name":"Pump station"}`，从 201 响应取出 `node_id` 及一次性显示的 `node_token`，私下交付给该节点。可在网页管理端给消费系统签发 API Key。 |
| 边缘节点 / Edge node | 将自己的 `node_token` 放入 HTTP 头 `Authorization: Bearer <node_token>`。服务按 URL 和令牌核验节点身份。节点可发心跳、上报数据、领取它的指令、回报结果。 |
| 外部消费系统 / Consumer | HTTP 使用 `Authorization: Bearer <api_key>`。观察者（viewer）可读取和订阅授权资源。操作员（operator）还可写入明确授予 `can_write` 的目标。HTTP 401 表示凭证缺失或无效，403 表示权限不足。 |

Fetch `GET /api/v1/protocol` to discover the supported version and JSON schemas. For version 1.0 send UTF-8 JSON with the documented request fields. Use HTTPS and WSS for remote connections. An administrator registers each node and provisions its returned UUID and one-time node token. The node authenticates with that token in the HTTP Bearer header. A consumer uses a separate scoped API key. Viewer grants permit reads and subscriptions. An operator needs an explicit write grant to issue a command.

## 边缘上报 · Telemetry upload

每个适配器（adapter）为设备和测点分配稳定的十进制字符串 ID，范围为无符号 64 位整数。同一个 ID 可以出现在不同节点；完整地址是 `(node_id, device_id, point_id)`。字符串可避免经过 JavaScript 时丢失大整数精度。观察时间 `observed_at` 由边缘填写，使用带时区的时间戳；云端返回 UTC。

定期 `POST /api/nodes/{node}/heartbeat` 维护在线状态。将下面的请求体发送至 `POST /api/v1/nodes/{node}/telemetry`，每个请求提交一个读数。

<!-- example: telemetry -->
```json
{
  "spec_version": "1.0",
  "device_id": "101",
  "point_id": "1001",
  "name": "pump_temperature",
  "value": 26.5,
  "quality": "NORMAL",
  "unit": "°C",
  "observed_at": "2026-11-25T10:15:00+08:00"
}
```

`value` 支持布尔值、有限数值和文本。`quality` 取 `NORMAL`（有效）、`ERROR`（来源报错）、`LOST`（来源报告数据丢失）。`unit` 为可选的原始单位，数值按原单位保存。

成功返回 HTTP 201 和事件对象。除了上报字段，还有 `type: "telemetry"`、`node_id`、服务端接收时间 `received_at` 和服务端分配的十进制字符串 `event_id`。每一次成功上报都产生新记录；若请求已落库而响应丢失，重发会产生第二条记录。`event_id` 在本云数据库内标识记录，可用于合并历史与实时结果。

Send heartbeats to the heartbeat route and POST one sample per telemetry request. Device and point IDs are stable decimal uint64 strings, scoped to the node. Send a timezone-aware observation time, a Boolean, finite number or text value, and source quality (`NORMAL`, `ERROR` or `LOST`). The optional unit labels the original value. A 201 response adds a database-local string event ID, node ID, event type and server receipt time. Resending an upload can create another record.

HTTP 201 仅在遥测记录及相关告警事务成功提交后返回。云端可能合并多个独立请求的数据库提交；每个事件仍有独立编号。写入队列满或存储暂不可用时返回 HTTP 503。客户端需要区分失败与结果未知，尤其是连接中断或超时；协议不保证重发去重。

HTTP 201 is returned after the telemetry and corresponding alarm changes are committed. The server may group independent requests in a storage transaction; each event retains its own ID. Queue saturation or temporary storage unavailability may return HTTP 503. Clients should distinguish a rejected request from an unknown outcome after a timeout or disconnect. Upload retries are not deduplicated by this protocol.

## 消费端 · History and live subscription

`GET /api/v1/nodes/{node}/telemetry?device_id=101&point_id=1001&limit=20` 返回按入库顺序从新到旧的授权记录。`limit` 范围是 1–100，默认为 20。省略设备和测点两个参数可查询该节点可见的记录。

连接 `/api/v1/stream`，依次发送以下两个 JSON 文本帧。将 `<api_key>` 和 `<node_id>` 替换为当前值。第一帧之后直接发第二帧，服务器在接受订阅后才确认。浏览器来源需列入服务的 `CLOUD_STREAM_ALLOWED_ORIGINS`。

<!-- example: authenticate -->
```json
{"type":"authenticate","api_key":"<api_key>"}
```

<!-- example: subscribe -->
```json
{"type":"subscribe","targets":[{"node_id":"<node_id>","device_id":"101","point_id":"1001"}]}
```

每条连接订阅 1–20 个不重复的明确测点。收到 `{"type":"subscribed", ...}` 后，新提交的事件按入库顺序发送，与 HTTP 上报的事件结构相同。连接内支持 `{"type":"ping"}`，服务回 `{"type":"pong"}`。更换测点需建立新订阅。密钥过期或撤销后，服务结束订阅。消费者应处理错误帧及连接关闭，包括慢消费者的 `STREAM_GAP`。重新连接会从新的订阅时刻开始；历史接口只能取近期记录，存在超过窗口的缺口。告警状态转换另有按游标续读的接口。[消费端 SDK 与告警订阅](../sdk/README.md)

The history endpoint returns the latest 1–100 authorized records, newest commit first. On the WebSocket send both frames in order, substituting the API key and node UUID. Wait for `subscribed` before relying on delivery. Each subscription names 1–20 distinct points and receives newly committed events in commit order. Reconnect to change targets or after a `STREAM_GAP`. Recent history can cover a short interruption; the telemetry stream has no resume cursor.

## 云到设备 · Command and receipt

指令服务沿用 `/api/nodes` 路径。请求中的 `collector_id` 对应遥测的 `device_id`，`tag_id` 对应 `point_id`。调用方为每次业务操作生成并保存独立的 UUID。以下示例中的 UUID 仅代表一次操作。

<!-- example: command -->
```json
{
  "command_id": "18fd8315-8817-4a76-8abe-4a24acfbdf61",
  "kind": "write_tag",
  "collector_id": "101",
  "tag_id": "1001",
  "value": 30.0,
  "ttl_seconds": 60
}
```

1. 调用方发送 `POST /api/nodes/{node}/commands`。HTTP 201 和 `PENDING` 表示进入队列。相同 UUID、目标和请求内容重复提交会返回已有记录（200）；冲突请求返回 409。响应丢失时先 `GET /api/nodes/{node}/commands/{command_id}` 查询。TTL（领取期限）范围 5–3600 秒。
2. 节点轮询 `POST /api/nodes/{node}/commands/claim`。响应 `{"command":null}` 表示暂无可领取指令，否则返回一条已领取（`CLAIMED`）的指令。节点先校验本地允许写入的目标、值和执行期限，再持久记录执行意图、写一次、读回。云端的写授权和边缘允许写入的范围需同时满足。
3. 节点把下例回执发到 `POST /api/nodes/{node}/commands/{command_id}/result`。`SUCCEEDED` 要求实际读回值匹配；确定未写成用 `FAILED`，结果无法确认用 `UNKNOWN`。网络恢复时可补报同一份已保存的回执。不同回执覆盖已有回执会返回 409。

<!-- example: result -->
```json
{
  "status": "SUCCEEDED",
  "code": "READBACK_MATCHED",
  "observed_value": 30.0,
  "finished_at": "2026-11-25T02:16:00Z"
}
```

未领取指令超时变为 `EXPIRED`，创建它的密钥撤销或过期会使尚待领取的指令变为 `CANCELLED`。已领取且到 `result_due_at` 仍无回执的指令进入 `UNKNOWN`，同一测点后续指令暂停领取。保留已发写入的执行记录；网络恢复后优先补报已知结果。需要人工解除时，管理员核实旧执行已经停止，调用 `POST /api/nodes/{node}/commands/{command_id}/release` 并提供 `confirmed_no_execution_in_progress: true` 和 `note`。解除允许未来指令继续，原指令保留其结果状态。

按点查询使用 `GET /api/v1/nodes/{node}/devices/{device_id}/points/{point_id}/command-state`。返回调用者是否有写权限 `can_write`、暂停该测点的 `UNKNOWN` 指令 UUID（`blocked_by`，无则为 `null`），以及由新到旧最近 10 条以内的 `commands`。`can_write` 描述云端授权；能否实际执行还取决于节点、阻塞状态和边缘写入策略。

Persist the caller-generated command UUID before submitting the write. Map the telemetry device and point to `collector_id` and `tag_id`. Query the same UUID after a lost response. The edge claims one queued write, checks its local policy and expiry, durably records its intent, executes once and reads back the point. Report success only for a matching observed value. Persist the receipt for identical resubmission after a lost acknowledgement. An unconfirmed execution blocks future claims on the point. An administrator can release the block after confirming the earlier execution has stopped. Revocation or expiry of the issuing key cancels its unclaimed writes. Query the point's `command-state` for its write grant, unresolved blocker and ten most recent commands.

## 适配与验证 · Adapter conformance

独立模拟节点直接发送 v1 遥测；BlueBird 桥接程序（bridge）将采集器和标签映射为相同的设备／测点地址，使用已有遥测入口，云端将其转换为同一种 v1 事件。消费方可以用同一订阅格式处理两个来源。接入另一类设备时，先约定稳定 ID、值类型、单位和质量含义；支持控制的设备还要实现持久回执、读回和不确定结果的处理。[模拟节点与桥接联调](../demo/README.md)

以下测试从本文读取 JSON 示例，在临时数据库上验证上报、授权历史、WebSocket 订阅和指令回执。仓库根目录运行 `PYTHONPATH=cloud cloud/.venv/bin/python -m pytest -q cloud/tests/test_protocol_examples.py`。

The independent simulator posts v1 telemetry directly. The BlueBird bridge uploads collector/tag readings through the legacy route; both appear in the same v1 event shape. The test above exercises the example payloads against a temporary cloud database.

运行 `demo/run.py --management --bike` 可将工业泵站和只读单车网关同时接入一套云服务。两个节点都使用设备 `101`，各自维护自己的测点编号。泵站的 `1001` 是摄氏温度，单车的 `1001` 是电量百分比，单车的 `1002` 是是否停放的布尔值。同一个消费程序按完整地址订阅；云端同时校验节点身份与消费端授权范围。

The optional bicycle gateway maps battery percentage and docked status to two telemetry points. Node identity scopes each device/point pair. A dashboard can subscribe to both gateways, while a bicycle-only key reads only its granted bicycle data. The bicycle example implements telemetry only.

## 分页历史读取 · Paged history

独立消费程序使用 `GET /api/v1/nodes/{node_id}/telemetry/history` 回读已落库历史。鉴权、节点和测点范围与实时订阅一致。查询参数 `after` 是起始事件编号（排除），`limit` 为 1–1000（默认 100）；可提供成对的 `device_id`、`point_id`，以及带时区的 `observed_from`（包含）和 `observed_before`（排除）。未提供 `through` 时，服务固定当时授权范围内的最大事件编号，以此为当前轮次的上界。之后各页携带相同的 `through`，以及上一页的 `next_cursor` 作为 `after`。

成功返回 `{"events":[...],"through":"...","next_cursor":"...","has_more":true}`。事件按入库编号递增，存在编号间隔。最后一页 `has_more=false`，`next_cursor=through`，即使时间筛选没有匹配事件也是如此。消费程序应保留当前数据和分页游标，完成一轮后从保存的游标开始新一轮、重新获取上界。游标须对应同一云数据库、同一查询及授权范围；更换筛选条件或扩大授权时从零开始新任务。编号使用十进制字符串。

Consumers can read the committed history in bounded pages, in increasing event-ID order. `after` is exclusive and `through` inclusive. Keep the first response's `through` fixed until `has_more` is false. Keep the same node and point/time filters. Persist each page and checkpoint in the same local transaction. Request a new snapshot after the saved cursor to catch up. This replays records already stored in the cloud. The edge-to-cloud upload protocol still creates a new event per accepted reading, including repeated submissions; source-side offline buffering and deduplication require additional logic.
