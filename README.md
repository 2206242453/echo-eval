# Echo Eval · S50 秒控与主对话测试平台

主对话语音任务可以从云端导入带 WAV 的 ZIP，交给 Windows 现场 Agent 执行，在任务详情中收听实测录音、查看逐轮评分。[主对话部署与首次验收](docs/CLOUD_DIALOGUE.md)

在 Linux 云主机的项目目录运行 `./start-cloud.sh --background`，由 systemd 托管云端服务。再次运行会停止同目录旧实例，重新构建并启动。用 `journalctl -fu echo-eval-cloud.service` 查看启动日志。脚本优先读取已有配置，未配置公网地址时会尝试读取 ECS 的弹性公网 IP。公网 HTTP 默认使用 `8780`，脚本会打印浏览器和 Windows 现场 Agent 的连接地址。在云端「设备管理」登记笔记本并生成令牌，再在笔记本双击 `EchoEvalAgent.exe` 打开图形界面。Agent 上线后可在云端查看它上报的 S50 IP，并在「开始测试」选择执行设备。 [云端部署说明](docs/CLOUD_DEPLOYMENT.md)

Echo Eval 在 Windows 笔记本上运行，通过无线 ADB 连接 S50，批量评测语音助手的「可见即可说」功能。平台从 Excel 或 CSV 读取用例，执行预置条件，通过语音外放或 ADB 文字接口下发指令，再对录屏抽帧、评判执行结果并保留证据。探索式评测由模型从 S50 截图发现可见操作、生成语料并逐步验证，支持人工复核和历史记录。

## 快速启动

### 云端实时体验

更新云端代码并运行 `./start-cloud.sh --background`。在现场笔记本上启动配套的新版 `EchoEvalAgent.exe`，或更新源码后运行 `start-agent-gui.cmd`。沿用原有设备配置和端口。笔记本需能用 ADB 访问 S50，建议安装 scrcpy 2.0 及以上版本和 FFmpeg 5.1 及以上版本。把笔记本扬声器朝向 S50。

1. 进入「实时体验」(`/live`)，选择在线且空闲的设备，点击「开始体验」。等待第一帧显示后即可操作，支持全屏查看。一个设备同一时间只能运行一个体验会话。排队任务、执行中任务或环境检查会占用设备。
2. 选择音色，输入不超过 200 字的语料，按 Enter 或点击「发送语音」。Shift + Enter 可以换行。每次发送后现场 Agent 都会重新合成，跳过预合成语音库。Edge TTS 需要笔记本联网，也可选 Windows 系统音色。
3. 默认自动唤醒。现场先准备好本次指令音频，再播放从「唤醒语音管理」中随机选取的录音，录音库为空时在现场合成唤醒词。唤醒词播完 2 秒后播放指令。关闭自动唤醒可直接外放指令。播完即可继续发送，执行记录中的播放完成只代表笔记本播完，请通过画面确认 S50 的反应。
4. 点击「结束体验」或离开页面即可停止。连接断开后需重新开始体验，未完成的语音不会自动重播。实时体验不创建批测任务，不做模型评分，不保存录屏或指令音频。

现场优先从 scrcpy 读取 H.264 视频流，无法使用时尝试 Android `screenrecord`。FFmpeg 在笔记本把画面转换为长边 960 像素、每秒最多 5 帧的 JPEG，再经独立 WebSocket 传给网页。静止画面可能显示 0 FPS，动态画面会继续刷新。只回传画面，浏览器听不到 S50 的声音。反向代理需要允许 `/ws/agent`、`/ws/live-agent` 和 `/ws/live-view` 升级为 WebSocket。HTTP 和 WS 环境下画面与语料为明文，请限制到可信网络。做弱网评测时请先结束实时体验，避免视频流占用带宽。

#### 实时体验没有画面时

1. 同一台 S50 只能有一个体验窗口。若设备标记为「实时体验中」，先在原标签页结束体验，再重新连接。
2. 网页提示等待 Agent 时，查看笔记本运行日志中是否有「已连接实时体验视频通道」。若未出现，请核对 Agent 版本和反向代理的 `/ws/live-agent` 转发。
3. 视频通道连通后可点击「刷新画面」，通过 ADB 单独获取当前屏幕，不会重播语音。scrcpy 和 screenrecord 均无法出图时，会自动改用每秒最多一帧的 ADB 截图预览。连续两次截图失败会提示具体原因。静止页面可能长时间没有新帧。
4. 如仍无画面，用 `journalctl -u echo-eval-cloud.service --since "10 minutes ago" --no-pager | grep -A 6 -F '[live]'` 对照设备 ID 和阶段。正常顺序为 `viewer-connected` → `agent-connected` → `first-frame-received` → `first-frame-displayed`。最后一项表示网页已将首帧绘制到画布，不能证明屏幕内容正常。若全黑，先确认 S50 已亮屏，并切到桌面排除受保护的播放区域。

### 批量测试

云端秒控支持 [秒控并发管理](docs/CLOUD_CONCURRENCY.md)。开测总并发数默认为 1，设置为 N 后，一台 S50 执行原评测，云端运行 N−1 个 AISF 背景线程。

准备 Python 3.9+、Node.js 和 npm、ADB、FFmpeg。需要录制设备内播放的声音时，安装 scrcpy。首次使用时，在项目根目录运行以下 PowerShell 命令。若已有项目虚拟环境，可直接使用它安装依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e . openpyxl
.\start.cmd
```

启动后打开 [秒控测试平台](http://127.0.0.1:59372) 或 [使用指南](http://127.0.0.1:59372/guide)。`start.cmd` 优先使用项目的 `.venv`，缺少前端依赖时自动执行 `npm ci`。默认在启动前构建前端，页面切换时直接加载编译产物。开发调试可用 `.\start.cmd --dev` 开启热更新。再次运行脚本会重启本项目在 `59372` 端口上的服务，按 `Ctrl+C` 可停止服务。

## 配置设备与模型

1. 让笔记本和 S50 接入同一局域网，在 S50 开启并授权无线 ADB。本机模式在「系统配置 → 设备与评测 → S50 设备连接」填写设备 IP 和端口。上云模式使用笔记本 Agent 的设备配置。需要指定 ADB、FFmpeg 或 scrcpy 的路径时，在相应配置项填写可执行文件路径。
2. 在「系统配置 → 模型配置」为 `vl_eval` 填写支持图片输入的模型 ID、OpenAI 兼容接口的基础地址和 API Key。「开始测试」默认勾选「开启模型评判秒控结果」。取消勾选后，有截图且预期结果非空即判 GUI 通过。
3. 打开「环境检查」确认 S50 和录屏工具可用。上云模式先选择在线的现场设备，再点击「开始检查」，从对应笔记本获取实际结果。模型配置在云端保存，随评判请求验证。

设备配置默认读取 `configs/device.yaml`，再应用网页保存在 `artifacts/web/device-config.json` 中的设置。命令行可通过 `--config` 指定设备配置文件。模型配置可使用 `configs/model.yaml`，网页保存到 `artifacts/web/model-config.json`。环境变量 `VL_EVAL_CONFIG` 可指定优先使用的模型配置文件。初次配置可参考 [设备模板](configs/device.yaml.example) 和 [模型模板](configs/model.yaml.example)。

## 从数据集到结果

1. **上传用例。** 在「数据集」上传 `.xlsx` 或 `.csv`，检查「用例 ID」「文本语料」「预期结果」和「预置条件」。多轮用例每条语料占一行，复用同一用例 ID，每行填写该轮的预期结果，运行时按表内顺序执行。
2. **准备预置。** 预置条件每行写一条具体命令，例如 `音量调到50%`。支持的系统设置可由 ADB 直接执行。需要回放界面操作的预置可到「预置校准」查看覆盖情况并补做校准。
3. **选择输入方式。** 在「开始测试」选择语音外放或 S50 文字接口，以及所需的评判项。

   | 输入方式 | 执行方式 | 开测准备 |
   | --- | --- | --- |
   | 语音外放 | 笔记本播放语料，S50 收音后执行，可评估 ASR | 在「预合成语音」生成 WAV 并将音色入库，开测时选用该音色。可开启「运行时优先用语音库」，缺失语料会在录屏前合成。启用用例前唤醒时，优先随机播放一条已上传的真实录音，无可用录音时用 TTS 播放配置的唤醒词。 |
   | S50 文字接口 | ADB 广播直接下发每轮文本，跳过唤醒、语音合成、外放和 ASR | 在「开始测试」勾选「使用 S50 文字接口（ADB）」。适合单独验证文本指令到设备操控的流程。 |

4. **执行评测。** 填写用例编号可执行单条，留空则执行整个数据集。可选开启对支持的 App 尝试点击开屏广告的「跳过」。暂停在当前用例的设备执行结束后生效，继续从下一条用例开始，停止会保留已完成的结果。
5. **回看结果。** 在「任务管理」查看任务进度，打开用例详情检查录屏、抽帧和判分理由。任务结束后可重跑单条用例或原任务内全部非成功用例。准备设备前，也可从「开始测试」打开演示任务预览结果。

## 指标与证据

| 指标 | 计算方式 |
| --- | --- |
| GUI 成功率 | 开启模型评判后，提交录屏抽帧、预置条件、逐轮语料和预期结果给视觉模型。音量、亮度和静音优先根据截图判断，截图证据不足时参考该轮执行前后的 ADB 读数。 |
| ASR 准确率 | 语音外放模式下，从界面识别字幕中提取 S50 的识别结果，与文本语料比较。 |
| 时延 | 秒控语音记录 ASR 尾字、端侧操控和端到端操控时延。ADB 文字的端侧操控时延从 `INTENT START` 起算。操控时延统一取首个目标动作的 `ACTION START` 为终点。 |
| MOS | 「TTS MOS」默认关闭，可按本次测试勾选。开启后从 scrcpy 录屏音轨或笔记本麦克风提取设备回复，估算语音流畅度。无有效语音时显示 N/A。 |

上传的数据集和任务日志分别保存在 `artifacts/web/datasets/` 和 `artifacts/web/jobs/`。用例产物默认位于 `artifacts/` 下的各用例目录，包含 `capture.mp4`、`frames/`、`timeline.json`、`evaluation.json` 和 `report.md`。各指标的产物随对应评判项生成。

## 命令行联调

在项目根目录运行。命令使用配置中的设备地址，`run` 示例需要已连接的 S50，并使用模拟判分后端验证执行流程。

```powershell
.\.venv\Scripts\python.exe -m echo_eval doctor
.\.venv\Scripts\python.exe -m echo_eval connect
.\.venv\Scripts\python.exe -m echo_eval record --seconds 10
.\.venv\Scripts\python.exe -m echo_eval run --excel cases/examples/sample_weather.csv --case-id demo_weather_001 --backend mock
```

## 详细文档

- [Windows 依赖安装](docs/SETUP_WINDOWS.md)
- [Web 控制台与任务管理](docs/WEB_CONSOLE.md)
- [Excel/CSV 用例编排](docs/PHASE4_RUN.md)
- [GUI 评判](docs/JUDGE.md)与 [ASR 评估](docs/ASR_JUDGE.md)
- [时延与 MOS](docs/LATENCY_MOS.md)及 [用例时间线](docs/CASE_TIMELINE.md)
