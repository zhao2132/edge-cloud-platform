# 合成工业遥测数据 · Synthetic pump telemetry

该模块为后续独立的数据清洗、趋势分析和预测性维护程序生成可重复的合成泵站数据。数据来自参数化模拟，标签记录预设变化阶段，可用于算法回归测试与流程验证。故障预测效果仍需在真实、有故障记录的数据上评估。

从仓库根目录用 Python 3.11+ 运行。仅依赖标准库。

```bash
python -m analytics.dataset --output /tmp/pump-42.jsonl --seed 42 --samples 720
```

- `--samples` 是一分钟一个采样时刻的数量（至少 60）。720 个采样时刻覆盖 12 小时的采样周期。
- `--seed` 控制测量噪声。相同种子、样本数和起始时间可重复生成同一场景。
- `--start` 接受带时区的 ISO 8601 时间戳，默认 `2026-01-01T00:00:00Z`。
- 每个时刻通常生成 3 条测点记录。为模拟数据问题，部分记录被省略、延迟或重复，因此实际行数由程序输出。
- 目标文件必须尚不存在。生成过程逐行写入，结束后可重新生成其他种子的样本。

## 数据格式 · Data format

JSON Lines（JSONL）文件每行包含两个对象。示例：

```json
{"telemetry":{"spec_version":"1.0","device_id":"101","point_id":"1002","name":"pump_vibration","value":2.1,"quality":"NORMAL","unit":"mm/s","observed_at":"2026-01-01T00:00:00Z"},"truth":{"step":0,"phase":"normal","artifact":"clean"}}
```

`telemetry` 符合云平台的 v1 上报格式，接入云端时将这个对象单独发送。测点 ID 与实时泵站模拟器的温度、振动地址一致，流量作为额外测点。

| 测点 | 名称 | 单位 |
|---|---|---|
| 101/1001 | 温度 Temperature | °C |
| 101/1002 | 振动 Vibration | mm/s |
| 101/1003 | 流量 Flow | L/min |

`truth` 是模拟场景的已知标签（Ground Truth），用于离线评估。前 40% 时刻处于 `normal`，随后 40% 为 `degrading`，最后 20% 为 `high_risk`。整段数据模拟负荷周期、随机噪声，以及恶化阶段中温度和振动升高、流量下降。

数据质量和传输场景使用固定的采样步编号（`step`，从 0 开始）生成。流量在 `step % 41 == 7` 时省略；其余问题通过 `truth.artifact` 标记：

| 标签 | 模拟现象 |
|---|---|
| clean | 正常上报，包含正常或恶化场景中的有效读数 |
| quality_error / quality_lost | 数据质量 ERROR / LOST，数值 0 是占位值 |
| outlier | 单点流量尖峰，质量字段仍为 NORMAL |
| duplicate | 与先前一条数据的测点、时间和值一致 |
| late | 当前读数在下一时刻的记录之后才到达 |

The generator deliberately includes missing, duplicated and late samples, invalid quality and an isolated flow spike. Labels describe synthetic conditions and data artifacts. Keep the truth object outside feature collection and prediction inputs. The separate telemetry object is suitable for v1 ingestion, where each registered node has its own identity.

## 导入与归档 · Replay and archive

在仓库根目录，可将生成的文件通过 v1 上报接口导入一个已经注册的专用历史数据节点。设置该节点自己的 `CLOUD_URL`、`CLOUD_NODE_ID`、`CLOUD_NODE_TOKEN` 环境变量后运行 `python -m analytics.replay /tmp/pump-42.jsonl`。导入器按文件顺序发送遥测，原始标签留在本地文件。每次成功上传生成一个新事件；中断后重复发送可能产生重复记录。

也可使用本地启动器，在临时云数据库创建历史数据节点并导入：

```sh
cloud/.venv/bin/python demo/run.py --management --maintenance-data /tmp/pump-42.jsonl
```

启动器输出专用节点 UUID 和只读消费密钥。另开终端，从仓库根目录使用新版 Python SDK 导出振动测点：

```sh
PYTHONPATH=sdk/python/src cloud/.venv/bin/python -m analytics.archive \
  --url http://127.0.0.1:<实际端口> --node <历史节点UUID> \
  --device 101 --point 1002 --database analytics/data/pump.sqlite3
```

按提示输入只读密钥。程序为一个明确的测点重复读取历史分页，将每页原始事件和对应游标作为一个 SQLite 事务存入独立数据库。重复执行会从上次成功保存的游标继续；同条云端事件不会在该归档库内重复保存。温度与流量可分别指定测点 1001、1003，使用同一归档数据库。源端主动重发的独立事件会保留，下一阶段清洗时再处理。使用新的云数据库或重新创建节点时，归档任务也应使用对应的新节点身份。

The archive consumer needs only a scoped consumer credential and the installed Python SDK (version 0.4.0 or the corresponding local source). Its SQLite tables store raw events and a durable per-origin, per-node, per-point checkpoint. It can run independently of the cloud process.

## 数据清洗 · Data cleaning

独立清洗程序读取只读的原始归档和明确的时间窗。每个数值型测点配置预期单位、合理值域和采样频率。示例配置 `profiles/pump-synthetic.json` 对应默认 720 分钟合成场景，三个点均为每 60 秒采样一次。生产设备应使用适合该设备的配置。

清洗规则包括：

- 过滤质量异常、非数值、单位不匹配和超出配置值域的读数，保留源事件编号与原因。
- 相同测量的重复记录保留首条有效记录。同一时刻出现不同有效读数时标记冲突。
- 有效迟到数据重新按观测时间排列。与配置采样时刻不对齐的数据单独标记。
- 按配置采样频率识别从未上报的时刻，记录连续缺口。已上报但质量无效或被拒绝的时刻可按清洗原因追溯；两类问题都不会生成虚构的读数。

使用已归档三个测点的数据库，执行：

```sh
cloud/.venv/bin/python -m analytics.clean \
  --archive analytics/data/pump.sqlite3 \
  --output analytics/data/pump-clean.sqlite3 \
  --node <归档的节点UUID> \
  --profile analytics/profiles/pump-synthetic.json
```

每次处理生成一个独立的运行编号，并在同一事务中记录源节点、归档检查点、配置、可用读数、诊断及缺口。输出库允许累积多次清洗运行，各次结果可独立查询。在一个运行内，`clean_samples` 保存清洗数据，`cleaning_issues` 保存事件级原因，`missing_gaps` 保存采样缺口，`cleaning_runs` 和 `cleaned_points` 保存任务与测点统计。当前单次工作量上限为 200,000 条原始事件和 200,000 个预期采样时刻。

全链路本地测试可由已有合成数据文件启动隔离云服务、通过 SDK 归档并执行清洗：

```sh
cloud/.venv/bin/python demo/maintenance_lab.py \
  --dataset analytics/data/pump-42.jsonl \
  --profile analytics/profiles/pump-synthetic.json \
  --output-dir analytics/data/clean-42
```

输出目录必须尚不存在，完成后保留 `raw.sqlite3` 和 `clean.sqlite3`，并打印清洗统计。不需要运行中的云服务器即可读取输出库。生成的场景标签留在 JSONL 文件，清洗仅使用遥测和配置。

The cleaner processes an explicit observation window from a read-only archive, with configurable units, numeric bounds and cadence. Rejected samples retain provenance, delayed valid measurements are sorted in observation order, and absent timestamps are reported as gaps. Each atomic run can be queried by its run ID for downstream analysis.

清洗、趋势分析及健康评估分别保存 UTC 运行起止时间。若主机时钟在一次运行期间回拨，结束时间以开始的 UTC 时间加单调时钟（Monotonic Clock）的经过时间估算，避免产生无法使用的运行元数据；数据的实际观测时间不变。

Cleaning, trend analysis and health assessment record UTC run timestamps. If the host wall clock steps backward within a run, the completion timestamp is estimated from the starting UTC instant plus elapsed monotonic time. Observation timestamps and analytical results are not changed by this correction.

## 趋势分析 · Trend analysis

完成清洗后，独立分析程序以只读方式读取某次清洗运行，输出单独的 SQLite 数据库。默认示例规则 `profiles/pump-trend.json` 对应之前的 720 分钟合成泵站数据。已知正常期的前三小时作为校准区间；从第三小时开始，每隔五分钟评价一个完整的过去 60 分钟窗口。所有窗口按采集时间计算，边界为左闭右开，并且只访问窗口完成时之前的测点数据。

每个窗口记录均值（Moving Mean）、线性回归斜率（Linear Regression Slope，单位为每小时的变化量）、与基线的方向性偏差（Directional Deviation）、有效采样覆盖率（Coverage）及连续满足条件的次数。例如温度、振动升高以及流量下降分别使用独立规则。连续三个窗口同时满足方向、斜率与偏差阈值后生成趋势告警。随后即使变化减缓，持续偏离基线也会保留已确认告警。降回偏差阈值以下或有效覆盖率不足会退出该连续状态，覆盖不足单独标记并重新积累证据。

| 状态 | 含义 |
| --- | --- |
| `NORMAL` | 当前有效窗口未达到趋势或偏差条件 |
| `WATCH` | 已达到部分条件，尚缺连续确认 |
| `TREND_ALERT` | 已确认持续趋势，或已确认趋势后的偏差仍持续 |
| `INSUFFICIENT_DATA` | 基线或窗口的有效数据不足，无法给出可靠的趋势判断 |

运行：

```sh
cloud/.venv/bin/python -m analytics.analyze \
  --clean-db analytics/data/clean-42/clean.sqlite3 \
  --profile analytics/profiles/pump-trend.json \
  --output analytics/data/clean-42/trends.sqlite3
```

如果清洗库包含多次运行，使用 `--run <清洗运行UUID>` 明确选中一次。结果可按分析运行 UUID 查询 `analysis_runs`、`trend_points` 和 `trend_results`。这些表保存来源及策略、基线统计、窗口证据和解释原因。原始归档和清洗结果保持可追溯。

也可以从合成数据文件一次运行完整链路，保存原始、清洗和趋势分析三份数据库：

```sh
cloud/.venv/bin/python demo/maintenance_lab.py \
  --dataset analytics/data/pump-42.jsonl \
  --profile analytics/profiles/pump-synthetic.json \
  --trend-profile analytics/profiles/pump-trend.json \
  --output-dir analytics/data/trend-lab-42
```

默认规则评价 97 个窗口／测点。固定规则在三个独立随机种子（42、7、1234）上进行回归测试，使用生成标签作为测试对照；标签不进入分析器。这是模拟场景内的检测结果。

The detector uses a historical baseline and causal, observation-time windows. Directional slope and deviation thresholds, coverage, cadence and consecutive-window requirements are configurable. The pump policy is calibrated for the synthetic scenario. Treat `TREND_ALERT` as evidence for investigation; estimating a real device's remaining life or failure probability requires labeled operational data.

## 设备健康评估 · Equipment health assessment

独立健康评估程序从指定的趋势分析运行中读取对应设备、相同观测时间窗下各测点的趋势状态，结合配置权重生成可解释的 0–100 健康指数（Health Index）。例如 `profiles/pump-health.json` 将温度、振动及流量权重分别配置为 25%、45%、30%。正常状态无扣分，`WATCH` 扣除该测点权重的 40%，已确认趋势告警扣除该测点的全部权重。权重自动归一化。

综合预警不依赖四舍五入的分数，而根据各测点状态判断。默认规则如下：

| 状态 | 条件 |
| --- | --- |
| `HEALTHY` | 所有必需测点均为 `NORMAL` |
| `WATCH` | 至少一个测点需要关注，无确认告警 |
| `WARNING` | 有一个已确认趋势告警 |
| `HIGH_RISK` | 至少两个已确认趋势告警（数量可配置） |
| `INSUFFICIENT_DATA` | 任一必需测点缺失或趋势数据不足，健康指数为空，保留其他测点已有证据 |

单个测点的异常即使权重较小也不会被标记为健康。不要把这个示例分数解释为实际设备失效的概率、剩余寿命或生产环境安全判断；权重与规则需针对设备和历史运行记录校验。评估不触发设备写入指令。

```sh
cloud/.venv/bin/python -m analytics.assess \
  --trend-db analytics/data/trend-lab-42/trends.sqlite3 \
  --profile analytics/profiles/pump-health.json \
  --output analytics/data/trend-lab-42/health.sqlite3
```

若趋势数据库包含多次分析运行，指定 `--run <趋势分析运行UUID>`。每次评估输出独立运行编号，保存健康窗口、所用规则和各测点证据。也可从原始模拟数据一键运行整个链路：

```sh
cloud/.venv/bin/python demo/maintenance_lab.py \
  --dataset analytics/data/pump-42.jsonl \
  --profile analytics/profiles/pump-synthetic.json \
  --trend-profile analytics/profiles/pump-trend.json \
  --health-profile analytics/profiles/pump-health.json \
  --output-dir analytics/data/health-lab-42
```

输出目录必须是新目录，最终包含 `raw.sqlite3`、`clean.sqlite3`、`trends.sqlite3`、`health.sqlite3`。前三份数据库可独立查询；健康评估从只读趋势库计算，输入配置与源运行可审计。

The rule-based health index fuses synchronized trend evidence using positive configurable weights. A confirmed point alert cannot be masked by other healthy points. Missing or insufficient required evidence suppresses the composite score (without discarding observed alerts). The independent health assessment stores each run, time window and point evidence for downstream consumers. It does not send device commands or estimate failure probability.

## 维护分析看板 · Maintenance dashboard

在 Ubuntu 仓库根目录运行下列命令，在浏览器打开终端打印的地址（默认 `http://127.0.0.1:18160/`）。

```sh
cloud/.venv/bin/python -m analytics.dashboard \
  --health-db analytics/data/health-lab-42/health.sqlite3 \
  --clean-db analytics/data/health-lab-42/clean.sqlite3
```

页面展示一次已完成的健康评估。选择时间窗可查看设备评分、状态及同一窗口各测点的均值、变化斜率和覆盖率。清洗数据库提供整个清洗区间的采样缺口和质量统计。数据库中有多次评估时，通过 `--run <健康评估UUID>` 选择一次。按 Ctrl+C 停止服务。

Launch the command above from the repository root. The local server serves a snapshot of one assessment in Chinese or English. Select a window or warning transition to inspect its supporting measurements. Include the matching cleaning database for sampling gaps and quality diagnostics. The dashboard can run with the cloud and simulators stopped. Use `--port 0` to select an available port.
