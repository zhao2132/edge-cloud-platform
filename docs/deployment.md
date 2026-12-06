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

## 部署范围 · Deployment scope

本 Compose 配置是可持久化的单机模拟部署方案，适用于本地开发、测试与作品展示。云平台依旧提供独立的节点和消费端鉴权。远程生产部署还需要配置 HTTPS/WSS、备份、服务监控、秘密管理及生产级容量验证。

This is a persistent local deployment for development, testing and portfolio demonstrations. Remote production deployments require separately configured HTTPS/WSS, backup, monitoring, secret management and production capacity validation.
