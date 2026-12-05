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

在仓库根目录运行下列命令，将只读的模拟单车网关与泵站同时接入临时云服务，并为泵站生成一条可复核的模拟回执。

```bash
cloud/.venv/bin/python demo/run.py --management --bike --example-unknown
```

用终端里的 Viewer API key 打开看板。在单车节点选择 `101/1001` 查看电量（%），选择 `101/1002` 查看停放状态（true/false）。切回泵站，`101/1001` 显示温度（°C）。若消费程序只负责单车，可给它单独签发一个只读的单车节点密钥。

`--example-unknown` 只在新创建的演示泵站上走一次指令领取和结果上报流程，模拟未能确认读回值的场景。负责产生这条回执的模拟步骤已结束。以管理员登录，选择泵站并打开「指令复核」，核对编号和测点，记录核实情况后解除暂停。切到「已解除」可查处理人、时间与备注。之后可用授权的操作员密钥重新给泵站发送一条独立的指令。正常启动时可以省略这项示例参数。

在已安装云端开发依赖并已构建浏览器 SDK 的环境，可以验证授权写入、读回和实时订阅：

```bash
PYTHONPATH=cloud:sdk/python/src cloud/.venv/bin/python -m pytest -q demo/tests
```

历史分析场景可使用 `--maintenance-data /path/to/pump.jsonl` 启动一个独立的历史数据节点。数据生成、通过 API 分页读取和独立归档的命令见[数据工程组件](../analytics/README.md)。
