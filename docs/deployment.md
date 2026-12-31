# 本地容器化部署 · Local container deployment

从仓库根目录使用 Docker Engine（Linux containers）及 Docker Compose v2。Windows 使用 Docker Desktop 时需启用 Ubuntu 的 WSL 2 integration。镜像构建包括 Python 运行依赖和 TypeScript 浏览器 SDK，不要求主机另行安装 Python、Node.js 或 BlueBird SDK。

```sh
docker compose up -d --build
docker compose ps -a
```

Compose 包含云平台、一次性注册任务、泵站模拟器、单车模拟器及独立历史维护分析服务。首次启动时云端生成管理员 API 令牌，注册任务为两个模拟器配置独立节点身份，并创建示例管理账号与只读消费密钥。维护服务执行一次合成泵站历史数据的完整归档、清洗、趋势和健康计算流程，完成后才提供看板。已完成的注册任务应显示正常退出，其他服务继续运行。

Run the above commands from the repository root using a Linux-container Docker Engine and Compose v2. The image builds both runtime dependencies and the browser SDK. The provisioning job registers the two independent simulated gateways once. The maintenance service prepares a separate synthetic historical assessment on its first start; it serves the completed report on later starts.

## 访问与凭据 · Access and credentials

| 页面 / Page | 本机 URL / Local URL |
| --- | --- |
| 实时看板 / Live monitor | http://127.0.0.1:18080/monitor/ |
| 管理端 / Management | http://127.0.0.1:18080/manage/ |
| 维护分析 / Maintenance analytics | http://127.0.0.1:18160/ |

首次配置结束后，在自己的终端中读取示例访问凭据。此命令会显示初始浏览器管理员账号密码和只读 API Key，请勿将输出发给他人或提交到 GitHub。

```sh
docker compose run --rm --no-deps provision python -m deployment.provision --show-access
```

Use the viewer key for the live monitor and the browser administrator credentials for management. If you subsequently change the password or revoke the viewer key, the initial demonstration credentials may no longer be valid. Configure new access through the management interface or account administration workflow. The initial credentials are kept in a dedicated Docker volume and are not printed by the normal startup services.

两个网页服务的主机端口默认仅绑定在回环地址（loopback）。如有端口冲突，可在 Compose 根目录下的本机 `.env` 中设置 `CLOUD_PORT=18081` 或 `MAINTENANCE_PORT=18161` 后重新启动。浏览器应使用对应端口。

The default host port bindings are loopback-only. The cloud listens internally on loopback and a container-local TCP relay forwards the published host port, preserving the browser's original Host and Origin and the application's loopback transport checks. The edge simulators and provisioning job share the cloud container's network namespace so their existing loopback-only HTTP clients can communicate without relaxing remote transport requirements. The maintenance service exposes a separate local port. The generated dataset is synthetic and independent of the live simulator data.

## 停止、重启和数据持久化 · Stop, restart and persistence

```sh
docker compose logs --tail 80 cloud maintenance
docker compose down
docker compose up -d
```

普通 `down` 会停止并删除容器，但保留命名数据卷（Named Volumes）。使用同一 Compose 项目再次启动会保留云端数据库、模拟节点身份、泵站模拟寄存器和指令回执、初始访问凭据以及历史维护分析数据库。不要使用 `down -v` 进行日常停止；该选项会删除此项目的数据卷。

Cloud storage, node credentials, simulated pump state, access credentials and maintenance assessment databases live in named volumes. Normal `down` followed by `up -d` keeps them. The provisioning job verifies existing node identities instead of registering duplicate nodes. Keep the same Compose project name and configuration when reopening an existing deployment.

### 边缘待发队列 · Edge telemetry queues

泵站和单车分别使用 `pump-state` 和 `bike-state` 数据卷。每个状态文件只能供同一云端、节点和数据源使用。BlueBird 适配器默认把队列保存到 `cloud/data/telemetry-<node_id>.sqlite3`，配置项 `outbox_path` 支持相对配置文件的路径。先升级云端，再升级边缘程序。直接运行 `demo/run.py` 生成的临时目录随演示结束清理。

运行中的节点会在心跳失败时继续采样。每个队列最多保留 100,000 条，恢复后每轮按入队顺序最多发送 32 条。回执校验失败会保留未确认的数据并暂停本轮发送。若持续出现 HTTP 401、409 或 422，请检查节点凭据、采样编号冲突或云端版本。队列满且无法腾出空间时拒绝新批次并报错。可以用 `docker compose logs --tail 50 pump bike` 查看故障时的待传数量。已停止的程序、读取失败的设备和本地提交失败期间的读数无法补建。

The `pump-state` and `bike-state` volumes retain separate SQLite queues, each bound to its cloud, node and source. The BlueBird bridge uses `cloud/data/telemetry-<node_id>.sqlite3` by default. An optional `outbox_path` resolves relative to its config file. Upgrade the cloud first. The temporary launcher `demo/run.py` discards its isolated state on exit.

Each running gateway samples even when heartbeats fail. The queue holds up to 100,000 readings. A cycle sends up to 32 in order and stops at the first failed or mismatched receipt. Repeated 401, 409 or 422 responses require checking credentials, sample ID conflicts or server compatibility. If a full queue cannot drain, the gateway reports and rejects the new batch while retaining the backlog. Check `docker compose logs --tail 50 pump bike` for pending counts. Recovery covers locally committed samples. It cannot reconstruct observations missed during downtime, failed device reads or local storage failures.

<a id="timescale"></a>
## 时序历史存储 · TimescaleDB history

使用 PostgreSQL 17 和 TimescaleDB 2.32.3 时，云端把遥测历史存入按观测时间每七天分区的超表（Hypertable）`edge_history.telemetry`。节点、权限、指令和告警仍由 SQLite 管理。独立维护分析的合成数据集也继续使用原有文件。数据库没有公开端口，云端使用独立的非超级用户。下面的命令使用新的项目名 `edge-ts`，不读取其他部署的卷。先确保网页端口空闲。

The overlay uses PostgreSQL 17 and TimescaleDB 2.32.3. A seven-day [hypertable](https://www.tigerdata.com/docs/reference/timescaledb/hypertables) partitions telemetry by observation time. SQLite retains control state and the independent maintenance assessment keeps its own files. The cloud connects as a non-superuser, and PostgreSQL has no published port. The new project name below selects fresh volumes. Leave both browser ports free.

```sh
python3 deployment/init_timescale.py
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml up -d --build
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml ps -a
```

首次注册成功后运行下方命令，妥善保管输出。登录管理端，查看「遥测历史存储」。仅管理员可见，时序模式每五秒更新一次。日常停止与重启使用相同的项目名、环境文件和两个 Compose 文件。

After provisioning succeeds, retrieve the credentials privately with the first command below. Sign in to the management page as administrator. **Telemetry storage** refreshes every five seconds in time-series mode. Keep the same project, environment file and both Compose files across restarts.

```sh
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml run --rm --no-deps provision python -m deployment.provision --show-access
```

```sh
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml down
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml up -d
```

**迁移现有部署。** 先停止旧部署并备份全部命名卷。将上述 `edge-ts` 换成原项目名，保留原有端口设置，启用两个 Compose 文件。首次连接成功后从现有 SQLite 按事件编号分批迁移，保留原事件编号、时间、告警和重试回执。留意待归档读数逐渐减少。启用后须将控制库与时序库、凭据文件一起备份和恢复。缺少原归档配置或数据库身份不符时会拒绝启动。回滚至旧版本须恢复迁移前备份。

**Existing deployments.** Stop the old stack and back up all named volumes. Replace `edge-ts` above with the existing project name, preserve custom port settings and enable the overlay. The first successful connection starts an ordered backfill that preserves IDs, timestamps, alarms and receipts. Monitor the pending count. Back up and restore both databases and the credentials together with the stack stopped. Missing configuration or mismatched volume identities prevent startup. Rollback to an earlier version requires the pre-migration backup.

**可靠性边界。** HTTP 201 表示云端已将读数和告警变更一并写入本地事务。后台每批最多转存 256 条，远端提交后才更新本地进度。最近 1,024 条已归档读数供实时订阅使用，带采样编号的旧记录在本地保留精简回执。该回执索引随采样数量增长。运行期间时序库中断时继续接收，待归档队列达到 100,000 条后新写入返回 503。需要归档数据的查询在此期间返回 503。恢复连接后自动续传。启动时必须能连接原时序库。

**Durability.** HTTP 201 acknowledges a local transaction covering the reading and alarm changes. The worker commits up to 256 rows to PostgreSQL before advancing the local checkpoint. Reads combine the archived prefix and the pending tail. SQLite keeps the last 1,024 archived readings for live subscriptions and compact receipts for keyed retries. This receipt index grows with the number of keyed samples. A running cloud stages up to 100,000 pending readings during an outage, then rejects new samples with HTTP 503. Queries requiring unavailable archived data also return 503. Transfer resumes automatically on reconnect. Startup requires the paired archive to be reachable.

## 自动化部署验收 · Automated deployment verification

已安装 Node.js 22.12 或以上版本的开发环境，可从仓库根目录运行以下端到端冒烟测试（End-to-End Smoke Test）。测试使用真实的 Docker Engine 和 Compose。

```sh
node demo/verify_deployment.cjs
node demo/verify_deployment.cjs --timescale
```

程序生成独立 Compose 项目名称、临时主机端口、测试身份及数据卷。它会构建镜像，启动五个服务，检查非 root 运行、浏览器资源、两个边缘节点的遥测及 WebSocket 订阅、管理员登录和权限、指令读回、阈值告警、独立维护评估，然后保留数据卷重建容器并核对持久化结果。最后仅清理本次生成的测试容器、网络、镜像及数据卷。不会读取现有部署的凭据或删除现有项目的数据卷。

断网检查会暂停临时云容器，等两个模拟节点各自积压至少四条读数后停止节点。重建容器后，检查这些读数的原始时间、内容、历史记录条数和本地队列确认情况。

Run the command above with Node.js 22.12+ and a local Linux-container Docker engine. It builds a disposable deployment and checks HTTP, WebSocket, authorization, readback and alarm recovery. It pauses only the test cloud until each gateway has at least four pending readings, stops both gateways and recreates the containers with the same volumes. It checks the original timestamps and values against history and verifies the saved samples have left both queues. It also checks identities, keys, receipts, alarms, simulator state and the maintenance report before cleaning only the isolated test resources. A failed check returns a nonzero exit code. Generated credentials are kept out of test output.

第二条命令额外检查时序数据库停机、待归档队列、历史查询与恢复。GitHub Actions 同时测试两种部署。安装开发依赖后，可单独验证数据库迁移、崩溃恢复、权限、缓存清理和分页。

The second command also stops the isolated TimescaleDB service and verifies backlog, history availability and recovery. CI runs both variants. With developer dependencies installed, run the migration, interrupted commit, authorization, cache compaction and pagination tests separately with this command.

```sh
RUN_TIMESCALE_TESTS=1 PYTHONPATH=.:cloud cloud/.venv/bin/python -m pytest -q cloud/tests/test_timeseries.py
```

The `Docker deployment` GitHub Actions workflow runs the same smoke test on pushes, pull requests and manual dispatches. It checks the local simulated deployment, independently of the unit and SDK test suite.

## 部署范围 · Deployment scope

本 Compose 配置是可持久化的单机模拟部署方案，适用于本地开发、测试与作品展示。云平台依旧提供独立的节点和消费端鉴权。远程生产部署还需要配置 HTTPS/WSS、备份、服务监控、秘密管理及生产级容量验证。

This is a persistent local deployment for development, testing and portfolio demonstrations. Remote production deployments require separately configured HTTPS/WSS, backup, monitoring, secret management and production capacity validation.
