# 边缘云管理平台（Edge Cloud Platform）

[English](README.md) | [简体中文](README.zh-CN.md)

[![CI](https://github.com/zhao2132/edge-cloud-platform/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/zhao2132/edge-cloud-platform/actions/workflows/ci.yml) [![Docker deployment](https://github.com/zhao2132/edge-cloud-platform/actions/workflows/deployment.yml/badge.svg?branch=main)](https://github.com/zhao2132/edge-cloud-platform/actions/workflows/deployment.yml)

[版本历史](https://github.com/zhao2132/edge-cloud-platform/releases) · [更新记录（英文）](CHANGELOG.md)

这是一个基于 FastAPI 的工业物联网平台。工业网关、共享单车模拟器和仿真的 ESP32-C3 使用统一的设备协议接入，支持授权远程控制、断网续传、时序历史查询和可复现的设备维护分析。

**Python · FastAPI · PostgreSQL / TimescaleDB · SQLite · WebSocket · TypeScript · JavaScript · scikit-learn · Docker Compose**

## 系统架构

```mermaid
flowchart LR
    I["工业泵站模拟器"] <-->|"v1 遥测上报 / 指令"| C["FastAPI 云平台"]
    B["共享单车网关模拟器"] <-->|"v1 遥测与开锁提示音"| C
    Q["ESP32-C3 / QEMU 中的 MicroPython"] <-->|"串口网关"| C
    E["BlueBird 边缘运行程序"] <-->|"可选 SDK 适配器"| C
    C -->|"遥测写入"| W["有界队列 / 批量提交"]
    W --> S[("SQLite")]
    S -->|"实时数据 / 待归档读数"| C
    S -->|"按进度分批归档"| P[("可选 TimescaleDB")]
    P -->|"历史数据"| C
    C <-->|"REST / WebSocket"| M["双语监控与管理界面"]
    C <-->|"Python / TypeScript SDK"| X["外部消费系统"]
    C -->|"分页历史遥测"| A["独立数据归档"]
    A --> D["数据清洗"]
    D --> F[("清洗样本与诊断记录")]
    F --> T["独立趋势分析"]
    T --> R[("趋势证据与告警")]
    R --> H["设备健康评估"]
    H --> V["双语维护分析看板"]
    F --> V
```

## 已实现功能

- **异常检测对比（Anomaly Detection）** 使用配对的泵站模拟数据，对比固定阈值、滑动均值和孤立森林。可在[交互页面](#pump-comparison)查看告警时间线、漏检事件、误报和通信中断检测结果。
- **时序历史存储（Time-Series History）** 使用 [TimescaleDB](docs/deployment.md#timescale) 按观测时间分区，支持从 SQLite 断点迁移和按授权范围跨库分页查询。管理员可查看连接状态与待归档读数。
- **设备接入（Device Integration）：** 节点身份注册、经过鉴权的遥测数据上报、基于心跳的在线状态判断、版本化接入协议，以及独立的工业泵站网关和共享单车网关。
- **断网续传（Store and Forward）** 泵站、单车和可选的 BlueBird 适配器先把读数写入本地队列，恢复连接后按顺序补传。[上报协议](docs/protocol-v1.md)使用节点身份和采样编号识别重发。回执丢失时，云端返回原记录的回执。
- **重连后的监控** 看板从授权测点目录中查找低频传感器，按采样时间绘制趋势。历史游标仍按入库顺序推进，方便消费程序找回迟到的读数。[数据集回放](analytics/README.md)支持从本地检查点恢复。
- **设备控制（Device Control）：** 限定授权范围的写入指令、唯一指令编号、边缘端持久化执行回执、读回验证，以及由管理员审核执行结果未知的指令。
- **消费系统接入（Consumer Access）：** WebSocket 实时订阅、支持观测时间过滤和稳定游标的历史数据分页、Python 与 TypeScript SDK，以及可撤销、限定节点和测点范围的 API 密钥。
- **网页管理（Web Management）：** 中英文切换、实时遥测趋势、可配置阈值告警、角色账户、API 密钥管理及指令审核。
- **数据工程（Data Engineering）：** 可复现的合成泵站遥测数据、通过公开 SDK 进行增量归档、可配置清洗规则，以及可追溯的清洗样本、质量诊断、重复数据识别和缺失时间区间记录。
- **独立趋势分析（Trend Analysis）：** 按观测时间计算滑动窗口、历史基线、可配置的方向性斜率和偏差规则、最小覆盖率、连续窗口确认，以及为设备维护调查保留可追溯的分析证据。分析程序可直接读取某次清洗结果，无需云服务持续运行。
- **健康评估与维护看板（Health Assessment and Maintenance Dashboard）：** 可配置权重的健康指数、基于证据的综合预警、同步测点趋势、数据质量诊断与缺失区间，以及用于查看已完成评估任务的双语页面。
- **并发写入（Concurrent Ingestion）：** 有界写入队列、专用 SQLite 写入线程、支持单条记录保存点的批量事务提交、提交后确认语义，以及可复现的上报性能与历史数据完整性测试。
- **容器化部署（Containerized Deployment）：** 多阶段镜像构建、由 Compose 管理的云平台、两个独立注册的边缘模拟器、隔离的设备维护分析服务，以及用于持久化状态与凭据的命名数据卷。

泵站和共享单车模拟器复用相同的云端协议与存储机制，同时保持不同的节点身份和测点单位。目前平台是一个可在本地运行的原型，测量数据和控制目标均为模拟对象。

## 产品截图

以下截图均来自实际运行的 Compose 部署，使用模拟设备及合成维护数据。界面支持中英文切换。

### 实时监控与设备控制

[<img src="docs/images/live-monitor.png" alt="实时监控与设备控制" width="880">](docs/images/live-monitor.png)

经过授权的指令使实时温度超过预设阈值，指令表显示设备读回结果及相应的活动告警。

### 节点与权限管理

[<img src="docs/images/management.png" alt="节点与权限管理" width="880">](docs/images/management.png)

管理员界面展示可配置告警阈值、指令审核，以及限定访问范围的观察者和操作员 API 密钥。

### 独立维护分析

[<img src="docs/images/maintenance.png" alt="独立维护分析" width="880">](docs/images/maintenance.png)

可复现的合成场景中，选定健康评估窗口判定为高风险（18/100），同时展示时间对齐的测点趋势、测点级分析证据与数据质量信息。

## 使用 Docker Compose 运行（推荐）

环境要求为支持 Linux 容器的 Docker Engine 及 Docker Compose v2。如果在 Windows 中使用 Docker Desktop，请为 Ubuntu 发行版启用 WSL 2 集成。镜像会自动安装 Python 依赖并构建浏览器 SDK。

```bash
git clone https://github.com/zhao2132/edge-cloud-platform.git
cd edge-cloud-platform
docker compose up -d --build
docker compose ps -a
```

首次启动会注册泵站和共享单车节点，创建本地管理员和观察者凭据，并为维护分析看板生成一份独立的合成历史数据评估报告。请等待一次性注册任务和维护分析初始化完成。注册任务应正常退出，其他服务继续运行。历史数据评估使用合成数据，独立于模拟器的实时遥测数据。

| 页面 | 本机访问地址 |
| --- | --- |
| 实时监控看板 | [http://127.0.0.1:18080/monitor/](http://127.0.0.1:18080/monitor/) |
| 云平台管理界面 | [http://127.0.0.1:18080/manage/](http://127.0.0.1:18080/manage/) |
| 维护分析看板 | [http://127.0.0.1:18160/](http://127.0.0.1:18160/) |

在自己的终端中读取初始浏览器管理员凭据和只读观察者 API 密钥。请妥善保管输出，避免提交到 Git。

```bash
docker compose run --rm --no-deps provision python -m deployment.provision --show-access
```

使用观察者密钥访问实时监控看板，使用管理员凭据登录管理界面。创建一个对模拟泵站温度测点 `101/1001` 具有写权限的操作员密钥，即可尝试下文的指令下发和读回验证流程。

```bash
docker compose down
docker compose up -d
```

普通停止、重启流程会保留同一 Compose 项目的命名数据卷，包括云端记录、节点身份、两个节点的遥测待发队列、模拟泵站状态和回执、初始访问凭据，以及已完成的维护分析报告。仅在明确需要删除这些数据卷时使用 `docker compose down -v`。两个浏览器访问端口默认仅绑定至主机回环地址。端口配置、凭据管理和部署范围详见[容器化部署说明](docs/deployment.md)。

## 使用 TimescaleDB 运行

如需**新建一套独立部署**体验 PostgreSQL 17 和 TimescaleDB，请在仓库根目录执行以下命令，确保两个网页端口空闲。等 `provision` 正常退出后再执行最后一条命令。上方的快速启动方式和本地演示仍默认使用 SQLite。

```bash
python3 deployment/init_timescale.py
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml up -d --build
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml ps -a
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml run --rm --no-deps provision python -m deployment.provision --show-access
```

请妥善保管终端显示的凭据。用管理员账号登录[管理页](http://127.0.0.1:18080/manage/)，查看「遥测历史存储」。数据库不向宿主机开放端口。如需升级已有部署，请先备份数据卷，详见[迁移、恢复和验收说明](docs/deployment.md#timescale)。

## 不使用 Docker 的本地运行方式

环境要求：Python 3.11 及以上（持续集成使用 3.12）、Node.js 22.12 及以上，以及 npm。演示环境使用临时本地数据库和自动生成的凭据。独立演示、分析及基准测试均无需安装可选的 BlueBird 运行程序或 SDK。

```bash
git clone https://github.com/zhao2132/edge-cloud-platform.git
cd edge-cloud-platform

python3 -m venv cloud/.venv
cloud/.venv/bin/python -m pip install -r cloud/requirements.txt
npm --prefix sdk/typescript ci
npm --prefix sdk/typescript run build

cloud/.venv/bin/python demo/run.py --management --bike --port 18080
```

1. 打开终端打印的监控看板和管理界面地址。需要英文界面时选择 **English**。
2. 使用程序生成的观察者 API 密钥，查看泵站温度、振动及共享单车电池、停放状态的遥测数据。
3. 使用生成的管理员凭据登录管理界面，创建一个对**模拟泵站温度测点** `101/1001` 具有写权限的操作员 API 密钥。
4. 使用此密钥连接监控看板，选中泵站温度测点，打开**测点指令（Point commands）**，发送数值 `31`。观察读回结果与原指令一致、阈值告警生效；再发送 `25`，观察告警恢复。
5. 在管理界面撤销操作员密钥，观察已连接的消费端失去访问权限。
6. 在管理页选择「模拟共享单车站」，找到「单车开锁提示音」。点击「使用测试音」或选择本地 WAV 文件，试听后点击「下发至所选单车」。查看设备版本和下一次模拟开锁后的播放次数。

[小文件下发](docs/protocol-v1.md#bike-prompt)支持单声道 16 位 PCM WAV，采样率 8–48 千赫，最长 10 秒，最大 512 KiB。管理员可以下发提示音。网关校验下载内容后，将音频与回执一起保存。传输中断后会重新下载整个小文件。选用近期版本并重新下发即可恢复旧提示音，系统会为其创建新版本。

如果要体验指令审核流程，在启动演示时添加 `--example-unknown`。这会在隔离的模拟泵站中生成一条故意未确认的回执。管理员可以审核原有执行结果，记录人工确认和备注，并解除该测点对后续指令的暂停。

按 Ctrl+C 停止演示。每次启动都会重新创建临时数据和凭据。

## ESP32-C3 散热站

完成上面的本地环境准备后，在 x86-64 架构的 Ubuntu 或 WSL 中运行以下命令。第一条只需执行一次，用于准备模拟器和固件。第二条自动验证完整流程。第三条启动交互看板。

```bash
cloud/.venv/bin/python -m simulator.esp32.setup
cloud/.venv/bin/python demo/verify_esp32.py
cloud/.venv/bin/python demo/run.py --esp32 --management --bike
```

使用终端生成的临时风扇操作员密钥（**ESP32 fan operator key**）连接看板。散热站温度超过 30°C 会触发告警。选择 `301/1002`，在「测点指令」中发送「开」。查看独立读回结果和 `301/1003` 的转速变化，再切换到 `301/1001`，确认温度降至 28°C 或以下后告警恢复。向开关发送「关」即可停止风扇。该密钥可以读取三个测点，仅能写入开关。

[MicroPython 应用](simulator/esp32/firmware.py)在乐鑫 QEMU 中运行，温度传感器、继电器和风扇转速由板端软件模拟。Linux 网关通过虚拟串口连接开发板，并复用现有云端协议。[运行要求与验证范围](demo/README.md#esp32-c3)

## 可复现的数据工程实验

生成 720 个按照每分钟一次采样的合成泵站数据时刻，包含温度、振动、流量及故意注入的数据质量问题。随后将数据导入隔离的云平台，通过消费端 SDK 归档三个测点的数据，并运行独立清洗程序。

```bash
cloud/.venv/bin/python -m analytics.dataset \
  --output analytics/data/pump-42.jsonl --seed 42 --samples 720

cloud/.venv/bin/python demo/maintenance_lab.py \
  --output-dir analytics/data/clean-42
```

输出目录必须尚不存在。其中包含 `raw.sqlite3` 和 `clean.sqlite3` 两个数据库。默认合成场景生成 **2,157 条记录**，经过可配置的数据质量、重复和数值范围检查后，**保留 2,112 条记录**。有效的迟到数据按时间重新排序，缺失采样时刻也会被记录。用于评估的模拟场景标签保留在原始生成文件中。每条清洗样本都保留对应的源事件标识。

## 可复现的设备维护趋势分析

对已清洗的数据运行独立分析程序：

```bash
cloud/.venv/bin/python -m analytics.analyze \
  --clean-db analytics/data/clean-42/clean.sqlite3 \
  --profile analytics/profiles/pump-trend.json \
  --output analytics/data/clean-42/trends.sqlite3
```

默认规则使用前三小时的数据建立基线（Baseline），随后每隔五分钟评估一个完整的过去 60 分钟窗口。分析时只使用对应窗口结束前已观测到的数据。每个窗口记录均值、根据实际观测时间计算的每小时回归斜率、相对基线的方向性偏差、覆盖率、连续确认次数及状态判定原因（`NORMAL` 正常、`WATCH` 观察、`TREND_ALERT` 趋势告警、`INSUFFICIENT_DATA` 数据不足）。当连续三个窗口同时满足配置的方向性斜率及偏差阈值时，确认趋势告警。有效采样覆盖率必须达到 80%。

对于该 12 小时场景，默认规则为每个测点产生 **97 个窗口，三个测点共 291 条结果**。随机种子 42 的模拟恶化阶段从 UTC 04:48 开始，温度和振动测点在 UTC 06:00 首次确认趋势告警，流量测点在 UTC 06:10 首次确认趋势告警。使用固定随机种子 42、7 和 1234 的回归测试验证了在模拟恶化阶段能够检测到趋势，并且在评估的完全正常时间窗口内没有确认趋势告警。模拟标签仅用于测试对照，从未作为分析程序的输入。

也可以直接使用生成的数据集，通过一条命令完成导入、归档、清洗、分析全流程：

```bash
cloud/.venv/bin/python demo/maintenance_lab.py \
  --dataset analytics/data/pump-42.jsonl \
  --profile analytics/profiles/pump-synthetic.json \
  --trend-profile analytics/profiles/pump-trend.json \
  --output-dir analytics/data/trend-lab-42
```

使用尚不存在的输出目录，最终保留 `raw.sqlite3`、`clean.sqlite3` 和 `trends.sqlite3` 三份数据库。每次分析保留来源标识、配置和窗口证据，方便审核追溯。如果清洗数据库含有多次清洗运行，可在分析命令中通过 `--run <清洗运行UUID>` 指定其中一次。

该实验展示了在模拟数据上可复现的趋势检测能力。确认趋势告警意味着应当调查设备状态，不代表已经能够准确预测真实设备的故障时间或剩余使用寿命。

## 设备健康评估与维护分析看板

独立健康评估程序将同一观测时间窗内的三个测点趋势结果融合。默认泵站策略为温度、振动和流量分别分配 25%、45% 和 30% 的权重，计算 0–100 分的健康指数（Health Index）。观察状态按部分权重扣分，已确认的趋势告警按该测点全部权重扣分。综合预警等级由各测点状态及配置的告警数量阈值决定。如缺少必需测点或有效证据不足，则保留已有测点证据，健康指数为空。

生成前文使用随机种子 42 的数据集后，可通过一条命令运行完整历史数据处理流程：

```bash
cloud/.venv/bin/python demo/maintenance_lab.py \
  --dataset analytics/data/pump-42.jsonl \
  --profile analytics/profiles/pump-synthetic.json \
  --trend-profile analytics/profiles/pump-trend.json \
  --health-profile analytics/profiles/pump-health.json \
  --output-dir analytics/data/health-lab-42
```

使用尚不存在的输出目录，流程生成四份数据库（`raw.sqlite3`、`clean.sqlite3`、`trends.sqlite3` 和 `health.sqlite3`）。默认场景产生 **97 个设备健康时间窗及 291 条测点级证据记录**。随机种子 42 的健康指数在 UTC 04:00 为 100 分、05:10 为 72 分（观察）、06:00 为 18 分（高风险）、06:10 为 0 分（高风险）。

在仓库根目录启动只读维护分析看板：

```bash
cloud/.venv/bin/python -m analytics.dashboard \
  --health-db analytics/data/health-lab-42/health.sqlite3 \
  --clean-db analytics/data/health-lab-42/clean.sqlite3
```

在浏览器打开终端打印的地址（默认 [http://127.0.0.1:18160/](http://127.0.0.1:18160/)）。选择健康评估时间窗或预警状态变化，可查看对应测点的均值、斜率、覆盖率及判断原因，并浏览历史健康指数与测点曲线、清洗诊断和缺失采样区间。支持中英文切换。看板读取已完成评估的快照，关闭云平台及模拟器后仍可运行。按 Ctrl+C 停止服务。各阶段独立运行的指令以及评估运行的选择方式见[数据分析文档](analytics/README.md)。

示例健康指数和预警规则针对合成数据设计。估算真实设备的故障概率和剩余使用寿命需要带标签的实际运行数据。

<a id="pump-comparison"></a>
## 泵站异常检测对比

启动 Compose 后，从维护分析看板进入[异常检测对比](http://127.0.0.1:18160/comparison)。也可以使用 Python 3.11 或更高版本在仓库根目录单独运行下面的命令，再打开[独立对比页](http://127.0.0.1:18161/)。

```bash
python3 -m analytics.dashboard --comparison analytics/benchmarks/pump-v1.json --port 18161
```

四种工况各模拟 20 轮，每轮 6 小时，相同随机种子的工况共享健康背景。曲线展示第一轮，表格统计全部 20 轮。下面的设备指标汇总正常运行、逐渐恶化和突发异常，共 21,600 个评估分钟。告警必须在预设异常区间内新触发，才算检出事件。

| 算法 | 分钟级 F1 | 误报率 | 逐渐恶化检出 | 突发异常检出 |
| --- | ---: | ---: | ---: | ---: |
| 固定阈值 | 83.84% | 0.25% | 20/20 | 58/60 |
| 12 分钟滑动均值 | 83.42% | 2.68% | 20/20 | 37/60 |
| 孤立森林 | 80.52% | 0.36% | 20/20 | 24/60 |

逐渐恶化时，滑动均值覆盖的异常分钟最多，召回率为 78.57%。固定阈值检出了更多短时故障。单独评估通信中断时，连续 3 次缺报的规则检出了全部 20 次持续断线，从首次缺报算起延迟 2 分钟，未出现误报。这些结论来自合成工况，实际设备表现仍需现场验证。

参见[实验设计与复现步骤](analytics/README.md#pump-comparison)及[机器可读的实验结果](analytics/benchmarks/pump-v1.json)。评估程序离线运行，不会向设备下发控制指令。

## 多节点并发写入性能测试

每个并发规模的测试均启动一套独立的新云服务，各虚拟节点通过经过鉴权的 HTTP 请求逐条上报数据，并以持久化 SQLite 记录和授权历史分页回读结果核对所有响应。JSON 测试报告仅包含汇总指标，不含凭据信息。

```bash
cloud/.venv/bin/python demo/benchmark.py \
  --nodes 1 8 32 64 --samples-per-node 150 --page-size 50
```

### 优化前后实测结果

| 并发节点数 | 数据总量 | 优化前吞吐量（条/秒） | 优化后吞吐量（条/秒） | 优化前 P95（ms） | 优化后 P95（ms） |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 150 | 17.8 | 19.1 | 60 | 56 |
| 8 | 1,200 | 115.2 | 148.7 | 112 | 60 |
| 32 | 4,800 | 152.5 | 354.2 | 880 | 112 |
| 64 | 9,600 | 159.9 | 440.6 | 1,460 | 172 |

64 个并发节点场景下，确认写入吞吐量提升至原来的 **2.75 倍**，请求 P95 延迟降低 **88.2%**。优化前、优化后的两轮测试各通过 15,750 条数据的落库及历史分页回读校验，未发现记录缺失、重复或回执不一致。在独立的 32 节点、1,920 条记录性能剖析实验中，写入器将遥测事务数从 1,920 次降至 212 次，每组平均处理 9.06 条记录。

两个上报接口共用最多容纳 256 个待处理请求的进程内 FIFO 有界队列。专用写入线程持有 SQLite 连接，以 2 ms 合并等待时间收集最多 32 条记录，通过单条记录保存点（Savepoint）和批量事务提交（Group Commit）完成写入，批量事务提交成功后才返回成功响应。存储暂时不可用或队列满载时返回 HTTP 503。云端不会自动重试遥测上报。

测试环境为单台 WSL 主机（16 个逻辑 CPU）、一个 Uvicorn 服务线程、SQLite WAL、HTTP/1.1 回环连接，每个虚拟节点同一时间最多有一个未完成请求。结果反映该本地负载与环境下的性能，生产网络、混合负载及多主机部署需要独立测试。

- [优化前测试报告](demo/benchmark-results/baseline.json)和[优化后测试报告](demo/benchmark-results/optimized.json)
- [优化前写入剖析报告](demo/benchmark-results/profile-baseline.json)和[批量事务剖析报告](demo/benchmark-results/profile-optimized.json)

## 项目目录

| 目录 | 职责 |
| --- | --- |
| `cloud/app` | REST API、WebSocket 数据推送、鉴权、批量事务持久化、告警和指令 |
| `cloud/bridge` | 可选的 BlueBird 协议适配器 |
| `cloud/edge_outbox.py` | 边缘端的 SQLite 待发队列、顺序补传和回执核验 |
| `apps/monitor` | 双语监控和管理页面 |
| `apps/maintenance` | 双语设备健康及维护分析看板 |
| `sdk` | Python 与 TypeScript 消费端 SDK 及互操作性测试 |
| `simulator` | 泵站和共享单车网关、ESP32-C3 固件与串口网关 |
| `analytics` | 合成数据、归档、清洗、趋势分析及设备健康评估程序 |
| `consumers` | 独立告警消费程序 |
| `demo` | 本地启动器、并发写入基准测试、测试报告、部署冒烟测试及集成测试 |
| `deployment` | 持久化容器初始化、节点注册及服务启动程序 |
| `Dockerfile`、`compose.yaml` | 多阶段运行镜像及 Compose 服务、网络和命名数据卷 |
| `.github/workflows` | 独立代码与 SDK 测试、Docker 端到端部署验收 |

## 测试验证

安装开发依赖并构建浏览器 SDK，然后运行测试：

```bash
cloud/.venv/bin/python -m pip install -r cloud/requirements-dev.txt
npm --prefix sdk/typescript ci
npm --prefix sdk/typescript test
PYTHONPATH=.:cloud:sdk/python/src cloud/.venv/bin/python -m pytest -q -rs \
  cloud/tests sdk/python/tests sdk/tests simulator/tests demo/tests analytics/tests
```

GitHub Actions 运行相同的独立测试。BlueBird 适配器与指令执行程序的测试需要另外授权提供的 BlueBird SDK，缺少时会跳过。模拟器、云平台、SDK 互操作及数据处理流程测试均使用隔离资源。

安装 Docker Engine、Compose v2 和 Node.js 22.12 或更高版本后，可以运行真实的部署冒烟测试（Smoke Test）。

```bash
node demo/verify_deployment.cjs
```

测试使用随机命名的独立 Compose 项目、临时端口和自动生成的凭据，构建镜像并检查两类边缘网关、浏览器登录与权限、WebSocket 遥测、设备读回、告警恢复和维护评估报告。随后重建容器，核对持久化数据及恢复后的实时遥测，最后仅清理本次测试资源。独立的 **Docker deployment** GitHub Actions 工作流会在推送和拉取请求时执行此验收。

## 协议与项目状态

- [1.0 版通信协议说明](docs/protocol-v1.md)
- [Python 与 TypeScript SDK 使用说明](sdk/README.md)
- [演示配置与场景](demo/README.md)
- [数据归档、清洗、维护分析及看板](analytics/README.md)
- [容器化部署与数据持久化](docs/deployment.md)

版本化云边通信协议支持独立的边缘端实现。可选适配器可与另行提供的 BlueBird 边缘运行程序及 SDK 对接。本仓库包含自主开发的云平台、适配器、SDK、模拟器及数据分析代码。

Compose 部署已经通过自动化端到端冒烟测试，包括全新镜像构建、权限检查、实时遥测、模拟泵站指令写入与读回、告警生命周期及容器重建后的数据和节点身份持久化。**v1.0.0** 为第一个稳定的本地原型版本。版本历史见[更新记录](CHANGELOG.md)及[发布页面](https://github.com/zhao2132/edge-cloud-platform/releases)。当前维护评估基于合成数据及规则化分析证据，并非已经验证的故障预测模型。实际跨区域部署、生产环境安全加固及真实运行与故障数据验证仍是后续工作。
