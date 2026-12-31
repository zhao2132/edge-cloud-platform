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

在仓库根目录，设置专用历史节点的 `CLOUD_URL`、`CLOUD_NODE_ID`、`CLOUD_NODE_TOKEN` 环境变量。按文件顺序导入遥测，原始标签留在本地。需要断点续传时运行以下命令，中断后原样重跑。

```sh
python -m analytics.replay /tmp/pump-42.jsonl --checkpoint analytics/data/pump-42.sqlite3
```

检查点绑定云端地址、节点和文件内容。发送前保存采样编号，收到匹配的回执后才推进进度。更换文件或目的地时使用新检查点。省略 `--checkpoint` 会从头导入，未携带采样编号的记录可能重复。

Set the three node environment variables above and repeat the same command to resume. The checkpoint binds the cloud origin, node and file contents. Replay saves the sample ID before sending and advances only after a matching receipt. Use a new checkpoint for a different input or destination. Omitting the option starts at the beginning and can duplicate unkeyed readings.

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

<a id="pump-comparison"></a>
## 泵站异常检测实验 · Pump anomaly benchmark

在维护分析页选择「异常检测对比」，或从仓库根目录单独查看[已发布的结果](benchmarks/pump-v1.json)。页面只读取已完成的实验，不训练模型，不修改云端告警规则。

Open **Compare anomaly detectors** in the maintenance dashboard or run this standalone viewer. It displays the [published results](benchmarks/pump-v1.json) without fitting a model or changing cloud alarm rules.

```sh
python3 -m analytics.dashboard --comparison analytics/benchmarks/pump-v1.json --port 18161
```

### 复现 · Reproduction

下列命令使用 Python 3.12。在新的输出路径运行，避免覆盖已有结果。`--traces` 可省略。每轮的 `.jsonl` 只含实际收到的 v1 读数，可用 `analytics.replay` 回放到不同的测试节点。对应的 `.audit.json` 保存预热读数、每分钟的输入、真实区间及各方法的判断。回放按文件顺序发送，不等待模拟时间流逝。缺报实验按预定采样时刻判定。

Use Python 3.12 with fresh output paths. Omit `--traces` to skip detailed exports. Each JSONL contains only received v1 measurements. Use a separate test node for each replay. The corresponding audit JSON retains warm-up data, minute-by-minute inputs, ground truth and decisions. Replay sends records in file order without sleeping. Outage detection uses the scheduled sample times.

```sh
cloud/.venv/bin/python -m pip install -r analytics/requirements-comparison.txt
cloud/.venv/bin/python -m analytics.compare --seed 42 --runs 20 \
  --output analytics/data/comparison-42.json --traces analytics/data/comparison-42
cloud/.venv/bin/python -m analytics.dashboard --comparison analytics/data/comparison-42.json --port 18161
```

### 实验设计 · Experiment design

设备 101 每分钟采集温度、振动和流量。测试随机种子为 42 到 61，每轮先预热 11 分钟，再评估 360 分钟。四种工况共享同一种子的健康背景。事件区间包含起点，不含终点。训练和校准各使用独立生成的 2,880 分钟健康数据，标签只用于事后计分。

Device 101 measures temperature, vibration and flow once per minute. Each evaluation seed from 42 to 61 uses the same healthy background across four scenarios. Eleven warm-up minutes precede each 360-minute evaluation. Event intervals include the start and exclude the end. Independent healthy streams provide 2,880 training minutes and 2,880 scored calibration minutes. The detectors receive no labels.

| 工况 · Scenario | 注入方式 · Injection |
| --- | --- |
| 正常运行 · Normal | 周期负荷、缓慢波动与仪表噪声。Periodic demand, slowly varying load and sensor noise. |
| 逐渐恶化 · Gradual | 每轮一次，温度和振动升高，流量降低。One ramp per run with rising temperature and vibration and declining flow. |
| 突发异常 · Sudden | 每轮三次。A 1–3 minute vibration burst, a 4–10 minute flow drop and a 10–24 minute combined upset, each followed by recovery. |
| 通信中断 · Outage | 一次持续 15–45 分钟的断线，另有一次单帧和一次双帧缺报。One sustained outage of 15–45 minutes, plus one single-frame and one two-frame loss. |

固定阈值取三个测点中绝对标准分数的最大值。滑动均值先计算当前及之前 11 分钟的均值，再按相同基线打分。孤立森林用 128 棵树，每棵最多取 256 个健康样本。三种方法分别取独立校准分数的第 99.5 百分位，超过阈值才告警。阈值在评估前冻结。

Fixed limits use the maximum absolute z-score across the three channels. The moving mean uses the same reference mean and scale after averaging the current and previous 11 measurements. [Isolation Forest](https://scikit-learn.org/stable/modules/generated/sklearn.ensemble.IsolationForest.html) uses 128 trees, up to 256 training samples per tree and the negative of `score_samples`. Each method freezes its own 99.5th percentile calibration cutoff before evaluation. Only scores strictly above the cutoff trigger an alert.

### 计分 · Scoring

设备汇总只合并前三种工况，共 21,600 个评估分钟。正常分钟被判为异常的比例为误报率。故障结束后告警未消退的分钟也计入误报。每段连续告警只记一次触发。只有异常区间内新触发的告警算检出，漏检单列，延迟统计只包含已检出事件。首次变化即为逐渐恶化的起点，早期信号可能弱于噪声。

Equipment metrics pool 21,600 minutes across the first three scenarios. False positive rate is FP / (FP + TN), including alarm tails after a fault. Each continuous alarm has one start. Event detection requires a new start within the labelled interval. Latency is measured from injection to the first such start. Misses are counted separately and excluded from delay percentiles. Gradual faults start at the first injected change, even when it is smaller than sensor noise.

通信中断独立比较连续缺报 1、3、5 次的策略。短暂缺报属于负例。延迟以首次缺报为零时刻。数据为合成样本，仅用于比较指定工况下的算法表现。

The separate communication evaluation compares one, three and five consecutive misses. Brief losses are negative controls. Delay starts at the first missing slot, so the third missed reading is two minutes later. Results apply to this synthetic workload and do not establish predictive accuracy on real equipment.
