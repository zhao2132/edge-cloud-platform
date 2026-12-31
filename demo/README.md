# 本地看板演示 · Local monitor demo

在仓库根目录操作。新克隆的项目先用 Python 3.11 或更新版本创建虚拟环境，并安装云服务运行依赖；已配置好 `cloud/.venv` 的电脑可跳过这一步。

```bash
python3 -m venv cloud/.venv
cloud/.venv/bin/python -m pip install -r cloud/requirements.txt
```

首次使用看板或拉取包含 TypeScript SDK 变更的提交后，用 Node.js 22.12+ 和 npm 构建浏览器 SDK，然后启动演示。后续使用同一版本时只需执行最后一行。

```bash
npm --prefix sdk/typescript ci
npm --prefix sdk/typescript run build
cloud/.venv/bin/python demo/run.py
```

打开终端显示的 `Dashboard` 地址，将 `Viewer API key` 粘贴到页面。选择模拟泵站和测点 `101/1002` 可以观看振动随时间变化，`101/1001` 显示当前温度。演示云服务只监听本机，自动选择空闲端口，也支持 `--port 18080` 指定端口。

启动器创建独立的临时数据库，注册一个模拟边缘节点，并发放两小时有效的只读密钥。按 Ctrl+C 后结束服务并清理本次运行的数据。再次启动会生成新的节点、数据和密钥。

<a id="esp32-c3"></a>
### ESP32-C3 散热站 · Cooling station

在 x86-64 Ubuntu / WSL 中完成本地 Python 和浏览器 SDK 配置。下列 ESP32-C3 功能按需启动，不包含在默认 Compose 服务中。

```bash
cloud/.venv/bin/python -m simulator.esp32.setup
cloud/.venv/bin/python demo/verify_esp32.py
cloud/.venv/bin/python demo/run.py --management --esp32 --bike
```

安装脚本校验下载文件后将 [Espressif QEMU](https://docs.espressif.com/projects/esp-idf/en/v5.5.2/esp32c3/api-guides/tools/qemu.html) 和 [MicroPython ESP32-C3 v1.27.0](https://micropython.org/download/ESP32_GENERIC_C3/) 放到 `~/.cache/edge-cloud-lab/esp32c3`。在 Ubuntu 上若缺少 `libslirp.so.0`，脚本会下载系统软件源中的 `libslirp0` 并解压到同一缓存。无需管理员权限。其他动态库可使用 `ldd ~/.cache/edge-cloud-lab/esp32c3/qemu/bin/qemu-system-riscv32` 排查。已在 Ubuntu 24.04 和 Python 3.12 验证。

| 设备 / 测点 | 含义 · Measurement | 风扇操作员权限 · Fan operator |
| --- | --- | --- |
| `301/1001` | 温度 · Temperature (°C) | 只读 · Read |
| `301/1002` | 风扇开关 · Fan switch (Boolean) | 读写 · Read/write |
| `301/1003` | 风扇转速 · Fan speed (rpm) | 只读 · Read |

在交互式终端中同时指定 `--management --esp32`，可获得仅限散热站、两小时有效的操作员密钥。风扇关闭时温度逐步上升，超过 30°C 时触发告警。用此密钥在看板上向开关发送「开」，转速分步升至 2400 转/分，温度降到 28°C 或以下时同一条告警恢复。开关读回确认的是模拟继电器状态，转速单独上报。上传超时可按原采样编号补传。执行结果不明的写入沿用 `UNKNOWN` 暂停与管理员复核流程。

The optional emulator runs on x86-64 Ubuntu or WSL outside the default Compose stack. Setup downloads pinned QEMU and MicroPython files into the user cache, verifies checksums and locally extracts Ubuntu's libslirp0 package if needed. Use the temporary **ESP32 fan operator key** from the interactive launch above. Send **True** to turn cooling on or **False** to stop it. The key expires in two hours. Temperature above 30 °C opens an incident and a reading at or below 28 °C resolves it.

The [gateway](../simulator/esp32/gateway.py) starts an isolated ESP32-C3 with networking disabled, loads the [application](../simulator/esp32/firmware.py) over the virtual serial port and keeps cloud credentials on the host. Each `SAMPLE` advances the thermal model by one step. A `FAN` acknowledgement requires a separate `READ` to verify the simulated relay. Rotor speed changes independently in steps of 600 rpm. The monitor plots Boolean values as steps. The sensor, relay and tachometer are software models. Physical GPIO levels, electrical timing and real cooling performance remain untested.

自动验收命令 `demo/verify_esp32.py` 使用 QEMU、临时云服务和真实 HTTP 请求，检查越权写入、告警触发、开关读回、转速和告警恢复。普通回归测试使用 CPython 子进程运行同一板端代码，便于离线验证串口协议和故障处理。演示退出后会清理临时云端和模拟设备状态。

The standalone verification command uses QEMU and a real loopback cloud. The regular test suite runs the same application in a CPython subprocess to exercise the protocol without downloading an emulator. Neither path accesses a physical device. The demo uses temporary state. Supply a persistent `--state` path to `PYTHONPATH=cloud cloud/.venv/bin/python -m simulator.esp32` with `CLOUD_URL`, `CLOUD_NODE_ID` and `CLOUD_NODE_TOKEN` in the environment for a separate gateway. Its command journal and telemetry queue survive restarts. The virtual board starts each boot with its relay off.

### 网页管理 · Browser management

实时看板与管理端右上角均提供中英文切换，按钮显示要切换到的语言。中文界面显示 `English`，英文界面显示 `中文`。界面语言保存在当前浏览器，切换保留登录状态、测点选择和正在填写的表单。自定义节点、测点和密钥名称仍按原始内容显示。Both pages share an English/Chinese language preference within the browser; the switch displays the target language.

在交互式终端运行 `cloud/.venv/bin/python demo/run.py --management`。打开显示的 `Management` 地址，分别使用终端生成的 `admin` 和 `observer` 账号密码。管理员可以给温度测点 `101/1001` 设置触发阈值和恢复阈值，观察者只获准查看这个温度测点。用两个浏览器配置文件，或一个普通窗口加一个隐私窗口，可以同时使用两种身份。临时账号随此次运行结束而清理。

使用持久数据库时，在已配置的 `cloud` 目录运行 `.venv/bin/python -m account_admin alice --role admin`，按提示输入密码，然后在云服务的 `/manage/` 登录。再次配置同名账号会结束它此前的登录会话。观察者或操作员需加上 `--grants grants.json`，文件内容为授权列表，例如 `[{"node_id":"<已注册节点的 UUID>","collector_id":"101","tag_id":"1001"}]`。本机可使用回环地址（loopback）的 HTTP，远程浏览器需通过 HTTPS 访问。

管理员在管理页展开「创建密钥」，选择操作员（Operator）并给模拟泵站的温度点 `101/1001` 添加写入授权。复制创建时显示的 API Key，在实时看板连接。选择这个温度点，在「测点指令」输入数值 `31` 并发送。可在同一页看到指令编号、实际读回值和告警，再写入 `25` 查看恢复记录。返回管理页撤销密钥，云端会停止接受它的访问。接入其他模拟器或消费系统时，参见[云边协议 v1](../docs/protocol-v1.md)。

要把已有的 BlueBird 边缘端也放在同一看板上，先启动对应的 BlueBird 服务、配置好读取凭据并安装云端桥接依赖，然后用以下命令启动演示：

```bash
cloud/.venv/bin/python demo/run.py --bluebird-config cloud/data/command-lab/bridge.json
```

这个参数指向本机已有的桥接配置。启动器为 BlueBird 单独注册演示节点，在临时目录内生成只读桥接配置，检查每个已配置的测点能够上传，再启动连续采集。看板的节点选择器会显示模拟泵站和 BlueBird 采集站，同一个只读密钥可查看二者的演示测点。

### 跨行业接入与指令复核 · Cross-domain telemetry and command review

在仓库根目录运行下列命令，将支持提示音下发的模拟单车网关与泵站同时接入临时云服务，并为泵站生成一条可复核的模拟回执。

```bash
cloud/.venv/bin/python demo/run.py --management --bike --example-unknown
```

用终端里的 Viewer API key 打开看板。在单车节点选择 `101/1001` 查看电量（%），选择 `101/1002` 查看停放状态（true/false）。切回泵站，`101/1001` 显示温度（°C）。若消费程序只负责单车，可给它单独签发一个只读的单车节点密钥。

用临时管理员账号登录管理页，选择模拟共享单车站。点击「使用测试音」或选择自己的 WAV 文件，试听后下发。页面显示「已应用」时核对设备版本。模拟器每 16 个采样周期开始一次骑行，读取已安装音频并累计播放次数。选择历史记录中的「选用」可重新试听和下发。详见[文件下发协议](../docs/protocol-v1.md#bike-prompt)。

Sign in as the temporary administrator and select the simulated bicycle station. Use the test tone or choose a WAV file, preview and send it. Check the installed version and the play count at the next simulated unlock. Select a recent version to preview or send it again.

`--example-unknown` 只在新创建的演示泵站上走一次指令领取和结果上报流程，模拟未能确认读回值的场景。负责产生这条回执的模拟步骤已结束。以管理员登录，选择泵站并打开「指令复核」，核对编号和测点，记录核实情况后解除暂停。切到「已解除」可查处理人、时间与备注。之后可用授权的操作员密钥重新给泵站发送一条独立的指令。正常启动时可以省略这项示例参数。

在已安装云端开发依赖并已构建浏览器 SDK 的环境，可以验证授权写入、读回和实时订阅：

```bash
PYTHONPATH=cloud:sdk/python/src cloud/.venv/bin/python -m pytest -q demo/tests
```

历史分析场景可使用 `--maintenance-data /path/to/pump.jsonl` 启动一个独立的历史数据节点。数据生成、通过 API 分页读取和独立归档的命令见[数据工程组件](../analytics/README.md)。

## 多节点并发性能测试 · Concurrent ingestion benchmark

在仓库根目录运行以下命令，依次测试 1、8、32 个模拟边缘节点，每个节点上报 150 条遥测记录，随后逐页读取每个节点的完整历史数据。

```bash
cloud/.venv/bin/python demo/benchmark.py --nodes 1 8 32 --samples-per-node 150 --page-size 50
```

需要保留结构化测试结果时，增加 `--output /tmp/edge-benchmark.json`。输出文件应尚不存在。如果完整性校验失败，命令返回非零退出码。

每种并发规模单独启动一个仅监听回环地址的临时云服务，使用新的 SQLite 数据库、随机生成的节点身份和独立节点凭据。每个虚拟节点复用自己的 HTTP 连接，任一时刻最多有一个未完成请求。测试结束会关闭服务并清理临时数据库。测试不需要连接已有云服务或实际设备，结构化结果不包含凭据。

报告中的指标：

- **请求吞吐量（Throughput）**：成功收到且核对通过的遥测应答数量除以并发上报阶段的实际耗时，单位为条/秒。
- **请求延迟（Request latency）**：从客户端发起请求到收到完整应答或发生错误的耗时。p50、p95、p99 为最近秩（nearest rank）百分位数，分别反映典型和长尾延迟。报告区分全部请求和成功请求的延迟。
- **数据完整性（Data integrity）**：检查 SQLite 中逐节点存储的序列、重复与遗漏、应答编号与落库记录是否一致，并在上报结束后通过历史 API 完整分页读取，核对节点身份、测点及预期序列。
- **存储与读取（Storage and reads）**：服务退出后记录数据库大小及 WAL 文件大小，并记录上报结束后通过只读 SDK 逐节点顺序分页读取的耗时。

失败或超时的上报不会自动重试，避免掩盖错误或产生重复记录。应答失败与未落库是不同情况，报告会同时核对收到的应答和实际持久化的数据。

Run the command above from the repository root. Each scenario uses an isolated loopback cloud with a fresh SQLite database and independent node credentials. A virtual node uses a persistent HTTP connection with at most one outstanding request. Setup and sequential paginated history verification are excluded from the measured ingestion phase. The benchmark measures acknowledged telemetry throughput, client-side request latency for all attempts and successful acknowledgements (nearest-rank p50/p95/p99), and checks data integrity against both SQLite and paginated history. Failed uploads are not automatically retried. The optional JSON report records aggregate results without credentials; the output path must be new. The temporary service and database are cleaned up after each scenario. The command exits nonzero if integrity checks fail.

本测试衡量单机、特定硬件与软件配置下的 HTTP 上报和历史读取能力。节点数代表当前测试的虚拟并发客户端数量。服务和负载生成线程在同一进程运行。网络条件、部署方式、存储设备和请求模式变化都会影响结果。比较结果时，应使用一致的参数和运行环境，并重复运行。The load generator and server run in one process. Interpret the results in the context of the chosen workload and host environment. Production capacity requires separate testing on the intended deployment.

### 遥测写入优化 · Telemetry write optimization

新旧遥测 API 共用应用级有界写入队列。每个云服务进程由一个专用线程持有 SQLite 写入连接，按 FIFO 顺序合并最多 32 条遥测记录到同一事务；等待合并的最长额外时间为 2 ms，队列最多容纳 256 条待处理记录。每条写入具有独立保存点（Savepoint），其遥测记录、告警变化及在线时间在同一事务中处理。只有提交成功后才返回 HTTP 201，写入失败不会由云平台自动重试。队列饱和或临时存储故障时返回 HTTP 503。

Both telemetry routes share a bounded in-process FIFO writer. A dedicated thread owns a SQLite connection, collects up to 32 requests with a maximum 2 ms coalescing wait, and commits a group in one transaction. Per-request savepoints preserve the atomicity of each sample, associated alarm changes and heartbeat update. Responses are released only after a successful commit. The queue is bounded to 256 pending requests. Saturation or temporary storage unavailability returns HTTP 503. Only the edge simulators and bridge use the [durable upload queue](../docs/deployment.md). Benchmark clients make a single attempt.

重复运行相同的基准测试，对比并发吞吐量、尾部延迟（p95、p99）和完整性结果。保留数据库正常的事务提交和外键约束设置。不同云进程仍共享 SQLite 的写入锁，多进程或多主机部署需要独立验证。
