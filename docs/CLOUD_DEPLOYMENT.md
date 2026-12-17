# Echo Eval 上云部署指南

当前代码支持单台 Linux 云主机和多台 Windows 现场笔记本。浏览器通过 HTTPS 访问云端，笔记本 Agent 通过同端口的 WSS 接入。任务通知、暂停和停止、测试进度、模型评判请求和证据文件均在 WebSocket 上传输。在「开始测试」选择在线且已连接 S50 的设备，任务交给该设备的 Agent。不同设备可以并行测试。Agent 在现场通过局域网 ADB 控制 S50，负责语音外放、录屏、抽帧和读取 SecPerf。

更新「探索式评测」时，先更新并重启云端，再更新现场 Agent。新版 Agent 会回传操作队列、模型阶段和人工复核所需的逐步结果。使用打包版的现场笔记本需替换新版 EchoEvalAgent.exe。

## 1. 公网部署前检查

| 优先级 | 检查结果 | 处理方式 |
| --- | --- | --- |
| 构建 | Next.js 已锁定到 `15.5.29`，涵盖 App Router 中间件鉴权修复。 | 启动日志确认版本已更新。门户访问可限制在团队公网地址范围内。 |
| 上传 | Agent 通过 WebSocket 分块传输证据。控制台上传由中间件限制为 25 MiB。 | 单个 Agent 证据文件上限为 256 MiB，模型请求上限为 24 MiB。 |
| 首轮联调前 | 云端保存的部分运行默认值只更新网页。实测修改步骤等待和唤醒开关，两项都未进入未手动改过参数的任务。Agent 会使用现场 YAML 补齐缺项。 | 试运行以现场 YAML 为准，开测时显式调整本次参数。长期修复是在创建任务时把云端有效运行参数整体快照下发，ADB 地址、工具路径和音频设备继续由现场配置。 |
| 运行限制 | 每个 Agent 同时执行一个任务。排队、暂停、等待重连和等待停止确认时仍占用该设备。 | 为每台笔记本设置唯一的 Agent ID，分别连接不同的 S50。重跑时使用原设备。异常退出按第 6 节恢复。 |

依据：[Next.js 官方安全公告](https://github.com/vercel/next.js/security/advisories/GHSA-267c-6grr-h53f)、[v15.5.29 发布说明](https://github.com/vercel/next.js/releases/tag/v15.5.29)、[Next.js 15 请求体限制](https://nextjs.org/docs/15/pages/api-reference/config/next-config-js/middlewareClientMaxBodySize)。

## 2. 准备发布物与云主机

- 云主机使用 Linux，准备 Python 3.9+ 和 pip。在 Huawei Cloud EulerOS 2.0 上运行 `dnf install -y python3-pip`。脚本优先使用系统的 Node.js 22+ 和 npm，否则在 x86_64 或 aarch64 上将校验过的 Node.js 官方发行包安装到项目的 `.runtime`。首次构建需要访问 Node.js 下载站、npm 和 PyPI。 [HCE 2.0 软件仓库](https://repo.huaweicloud.com/hce/2.0/os/x86_64/Packages/) · [Node.js v22.23.5 发行包](https://nodejs.org/download/release/v22.23.5/)
- 服务器需能访问视觉模型网关。上传唤醒录音或在云端预合成语音时，服务器需安装 FFmpeg，预合成还需验证 Edge TTS 出网。
- 本例使用 ECS 公网 IPv4。ECS 安全组仅向访问电脑的公网出口 IP 放行应用端口，S50 的无线 ADB 端口留在现场局域网。 [华为云安全组](https://support.huaweicloud.com/intl/zh-cn/urlredirects-ecs/ecs_mini_quick_guide_sec_group_link.html)
- 云主机与现场笔记本从 `feat/cloud-deployment` 分支取代码。将部署用的 `.env`、配置与评测产物保存在各自的机器。评测集和真实唤醒录音通过云端页面上传。
- 云端只运行一个 Web 实例。云端磁盘与现场工作目录都需容纳录屏，按一次代表性批跑的实际产物大小估算容量及保留期。

## 3. 启动云端

### 在 8780 端口启用 HTTPS 和 WSS

把示例中的 `124.71.69.102` 换成实际公网 IPv4。安全组仅向浏览器和现场笔记本的出口 IP 放行 TCP `8780`。单独的 Caddy 进程处理 TLS，转发网页、接口和 WebSocket 到 `127.0.0.1:18780`。保留 18780 仅本机访问。该模式无需开放 80 或 443，独立于同机其他站点。脚本优先使用兼容的系统 Caddy，否则需能下载并校验官方发行包。

切换会断开旧会话，请先等测试任务结束。检查项目根目录 `.env` 中的 `ECHO_EVAL_WEB_PORT=8780`，已有登录账号会保留。公网使用前请将默认密码换成至少 16 位的独立密码。在项目根目录运行以下命令。

```bash
./start-cloud.sh --background --https 124.71.69.102
journalctl -fu echo-eval-cloud.service
```

看到 `Echo Eval is listening` 后即可访问。按 `Ctrl+C` 退出日志查看，服务由 systemd 继续运行。进程退出后 systemd 会等待 10 秒再启动，并在日志记录退出状态。自动恢复复用本次部署已经完成的构建，连续启动失败时由 systemd 限制重试频率。后台服务使用临时单元，云主机重启后可再次运行启动命令。

重复运行后台启动命令会先停止同一项目目录的旧服务，再构建并启动。目标端口若仍被其他服务占用，脚本会显示冲突并退出，可在 `.env` 修改 `ECHO_EVAL_WEB_PORT` 后再启动。

要让后续 `./start-cloud.sh --background` 也使用这个模式，在项目根目录的 `.env` 中保存以下配置。清除旧的 `ECHO_EVAL_CLOUD_LOCAL=1`、`ECHO_EVAL_PUBLIC_HTTP_IP` 和 `ECHO_EVAL_PUBLIC_HTTPS_IP`。单独设置 `ECHO_EVAL_PUBLIC_ORIGIN` 只声明网页来源。显式 `--https` 优先于旧模式配置。

```dotenv
ECHO_EVAL_TLS_IP=124.71.69.102
ECHO_EVAL_WEB_PORT=8780
ECHO_EVAL_UPSTREAM_PORT=18780
```

未指定模式的新部署会尝试从 [ECS 元数据](https://support.huaweicloud.com/intl/en-us/usermanual-ecs/ecs_03_0166.html)获取公网 IP，获取成功时启用 HTTPS。保留的旧公网 HTTP 配置仍按原模式运行。首次启动会生成缺失的 `.env`、安装依赖并构建前端。

### 第一次信任证书

**使用自动签发的测试证书。** 默认由[项目独立的 Caddy 内部 CA](https://caddyserver.com/docs/caddyfile/directives/tls#internal)签发和续签 IP 证书。首次启动后，日志会打印 `CA file SHA-256`。从可信的文件传输渠道只复制项目下 `.runtime/echo-eval-ca.crt` 到访问网页的电脑和运行 Agent 的笔记本。不要分发 `.runtime/caddy-data`、私钥或整个 `.runtime` 目录。妥善保护和保留 CA 数据，删除后重新签发会导致客户端重新信任。

1. 在 Windows 的证书文件所在目录运行 `Get-FileHash -Algorithm SHA256 .\echo-eval-ca.crt`，对照可信的服务端日志核实文件哈希。不同就停止安装。
2. **操作网页的电脑**需要信任签发方。根证书信任会影响当前用户的其他网站。经组织允许并核对无误后，在 PowerShell 执行 `certutil -user -addstore Root .\echo-eval-ca.crt`，重启浏览器。仅在专用测试环境信任此根证书。打开 [实时体验](https://124.71.69.102:8780/live)，确认没有证书警告，再授权使用麦克风。[Windows 证书工具](https://learn.microsoft.com/windows-server/administration/windows-commands/certutil#-addstore) · [浏览器麦克风权限](https://developer.mozilla.org/en-US/docs/Web/API/MediaDevices/getUserMedia)
3. **仅运行 Agent 的笔记本**可以在新版 Agent 的「根证书（可选）」中选择已核对的 PEM 格式 `.crt` 文件，保留该文件。若系统已信任可留空。将保存的 `ws://` 地址改为 `wss://124.71.69.102:8780`，沿用设备 ID、令牌和 S50 地址。证书无效或 IP 不匹配会中止连接。

**使用已有受信任的证书。** 如果团队已有受信任的签发方，可在启动前为本项目单独提供 `.runtime/https/fullchain.pem` 和 `.runtime/https/privkey.pem`，仅允许服务账号读取私钥。证书链以服务器证书开头，SAN 必须含访问用的 IP。脚本会检查日期、IP 和密钥匹配。两份文件都不存在时才使用自动签发模式。自备证书由维护方续签，更换后重启服务。客户端已信任该签发方时无需额外导入测试 CA。

### 验证部署

登录后进入「设备管理」，给每台笔记本登记独立的设备标识和名称。将生成的令牌复制到对应笔记本。Agent 在线并确认 S50 的 ADB 连接后会上报 S50 IP。已保存的旧版 Agent 标识和令牌会作为现有设备迁入。更换令牌后，在对应笔记本重新配置并启动 Agent。

在「环境检查」选择在线的现场设备并点击「开始检查」。云端通过 WebSocket 将检查发给所选笔记本，页面显示它返回的 ADB、S50 和录屏工具等检查结果。S50 未连通时也可以检查。使用该功能需更新笔记本 Agent，执行测试的同一台设备需等任务结束后再检查。

另开终端，在项目根目录通过本机代理验证证书、监听状态和登录。使用自备证书时改用对应签发方的 CA，若系统已信任则去掉 `--cacert .runtime/echo-eval-ca.crt`。

```bash
curl -sS -o /dev/null -w '%{http_code}\n' --cacert .runtime/echo-eval-ca.crt --connect-to 124.71.69.102:8780:127.0.0.1:8780 https://124.71.69.102:8780/api/ping
curl -fsS -u admin --cacert .runtime/echo-eval-ca.crt --connect-to 124.71.69.102:8780:127.0.0.1:8780 https://124.71.69.102:8780/api/ping
```

第一条 `curl` 预期返回 `401`。第二条会提示输入管理密码，预期返回 `ok: true` 和 `hostRole: cloud_control_plane`。可用以下命令查看或停止后台服务。

```bash
systemctl status echo-eval-cloud.service --no-pager
systemctl stop echo-eval-cloud.service
```

调试时，在停止后台服务后运行 `./start-cloud.sh --https 124.71.69.102` 可在前台启动。用 `Ctrl+C` 停止前台服务。查看后台任务事件和 WebSocket 连接日志可用 `journalctl -u echo-eval-cloud.service`，按任务 ID 对照排队、领取、进度和结束事件。

笔记本每次启动 Agent 都会新建 `artifacts/agent/desktop/<启动会话>/desktop.log`，窗口只显示本次启动的内容。任务进程的完整日志在 `artifacts/agent/<任务ID>/<执行次数>/run.log`，Agent 在启动任务时会打印文件路径。独立 EXE 的工作目录是 `%LOCALAPPDATA%\EchoEvalAgent`。

### 临时回退到 HTTP 和 WS

在隔离测试网络中运行 `./start-cloud.sh --background --public-http 124.71.69.102`，网页和 Agent 地址分别改回 `http://124.71.69.102:8780` 和 `ws://124.71.69.102:8780`。HTTP 和 WS 明文传输凭据、图像和语音。两种模式互斥，切换后旧地址会失效。

如果脚本无法获取公网地址，可在云服务器项目根目录的 `.env` 中保存以下选项。将 `ECS公网IP` 替换为实际地址。此前保存过 HTTPS 模式时，清空 `ECHO_EVAL_PUBLIC_HTTPS_IP`。

```dotenv
ECHO_EVAL_WEB_PORT=8780
ECHO_EVAL_TLS_IP=
ECHO_EVAL_PUBLIC_HTTP_IP=ECS公网IP
ECHO_EVAL_PUBLIC_HTTPS_IP=
```

之后在项目根目录运行启动脚本。

```bash
./start-cloud.sh --background
```

脚本读取 `.env`，监听 `0.0.0.0:8780` 并自动将浏览器来源设为 `http://ECS公网IP:8780`。也可用 `./start-cloud.sh --background --public-http ECS公网IP` 指定本次的地址。只需本机监听时，运行 `./start-cloud.sh --background --local`，或把 `ECHO_EVAL_CLOUD_LOCAL=1` 保存到 `.env`。

### 其他部署方式 · 在 443 使用 ACME 自动签发

确认 ECS 安全组为证书签发和续期验证放行公网 TCP `80`，并为访问方放行 TCP `443`。在项目根目录运行下面的命令，将 `ECS公网IP` 替换为云服务器的公网 IPv4。 [Let's Encrypt IP 证书](https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability) · [华为云安全组](https://support.huaweicloud.com/intl/zh-cn/urlredirects-ecs/ecs_mini_quick_guide_sec_group_link.html)

```bash
./start-cloud.sh --public-https ECS公网IP
```

脚本会同时启动 Echo Eval 和 Caddy。Web 服务监听 `127.0.0.1:8780`（可由 `ECHO_EVAL_WEB_PORT` 修改），Caddy 签发并自动续期证书。脚本优先使用兼容的系统 Caddy，或在 Linux x86_64、aarch64 上下载并校验官方版本。证书状态保存在项目的 `.runtime/caddy-data` 下。启用该模式需要能够监听 `80` 和 `443`。如果已有反向代理占用端口，可在现有代理中添加站点。 [Caddy 官方下载及校验值](https://github.com/caddyserver/caddy/releases/expanded_assets/v2.11.9) · [Caddy ACME 配置](https://caddyserver.com/docs/caddyfile/directives/tls)

长期使用时，在 `.env` 加入下面一行，以后只运行 `./start-cloud.sh`。无参数时，先使用保存的本机模式，再检查 HTTPS 和 HTTP 公网地址，最后尝试自动获取公网 IP。命令行参数可覆盖本次启动模式和地址。

```dotenv
ECHO_EVAL_PUBLIC_HTTPS_IP=ECS公网IP
```

证书签发完成后，在浏览器打开 `https://ECS公网IP`。从笔记本运行 `curl.exe -i https://ECS公网IP/api/ping`，证书校验通过并返回 `401` 表示公网入口已连到 Echo Eval。然后运行 `.\start-agent.cmd -Configure`，在连接地址填入 `wss://ECS公网IP`。

### 通过域名访问

在 `/etc/caddy/Caddyfile` 加入站点块，将域名和上游改成实际使用的值。现有代理也可使用，需透传 `Authorization`，允许 256 MiB 证据上传，并给模型请求留出至少 125 秒。 [Caddy 请求体配置](https://caddyserver.com/docs/caddyfile/directives/request_body) · [Caddy 反向代理配置](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)

```caddyfile
echo-eval.example.com {
    request_body {
        max_size 270000000
    }
    reverse_proxy 127.0.0.1:8780 {
        transport http {
            response_header_timeout 150s
        }
    }
}
```

```bash
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy
curl -fsS -u admin https://echo-eval.example.com/api/ping
```

登录后在「系统配置 → 模型配置」填写 `vl_eval` 的模型 ID、模型网关基础地址和 API Key，再上传评测集。正式任务的模型 Key 保存在云端。语音外放任务启用唤醒后，优先随机播放一条在「唤醒语音管理」上传的实际录音。无可用录音时，用本次任务的 TTS 配置播放唤醒词。文字模式或关闭唤醒时跳过唤醒。可在「预合成语音」使用 Edge TTS 生成正式语料。Agent 同步 `assets/tts_library`，请在云端预合成时使用该默认目录。

## 4. 启动 Windows 现场 Agent

### 图形界面

在 Windows x64 上双击 `EchoEvalAgent.exe`。填写云端地址、设备 ID、令牌、S50 IP 和 ADB 端口，再点击「启动 Agent」。云端地址可以填写 IP 或完整 WebSocket 地址，裸公网 IP 默认使用 `wss://IP:8780`。界面显示云端、S50 的连接状态和运行日志。

ADB、FFmpeg 和需要带声录屏时使用的 scrcpy 由笔记本提供。工具在系统 PATH 中时可直接使用，也可以在「显示工具路径」中选择对应的可执行文件。令牌按当前 Windows 账户加密保存。

将 EXE 放在已有笔记本项目目录内时，它可以读取旧版 Agent 配置和 S50 地址，并使用同一工作目录。切换启动方式前，先在旧窗口按 `Ctrl+C` 停止。单独运行 EXE 的配置和工作目录位于 `%LOCALAPPDATA%\EchoEvalAgent`。

如果使用仓库源码，可在项目目录双击 `start-agent-gui.cmd` 打开同一界面。Windows x64 打包需要带 Tcl/Tk 的 Python 3.13。在项目根目录运行以下命令，产物位于 `artifacts/windows-agent/EchoEvalAgent.exe`。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build-agent-exe.ps1
```

### 命令行启动

在 Windows 笔记本拉取 `feat/cloud-deployment` 分支，准备 Python 3.9+、ADB、FFmpeg，以及带声录屏需要的 scrcpy。在现场副本的 `configs/device.yaml` 填写 S50 IP 或序列号，并在需要时填写工具路径。若配置文件缺失，启动脚本会先从模板复制。用同一 Windows 登录会话运行语音测试，以便使用扬声器或麦克风。

双击项目根目录的 `start-agent.cmd`，或在 PowerShell 中运行：

```powershell
.\start-agent.cmd
```

1. 连接地址填写 `wss://ECS公网IP:8780`。若仅为命令行 Agent 指定根证书，请先设 `$env:ECHO_EVAL_CA_FILE = (Resolve-Path .\echo-eval-ca.crt).Path`。仍采用旧 SSH 隧道时，远端转发端口应填回环服务的 `18780`。启动脚本会连接该地址的 `/ws/agent` 端点。需要更换旧配置时运行 `.\start-agent.cmd -Configure`。
2. 输入「设备管理」中为这台笔记本创建的设备标识和令牌。令牌加密保存在当前 Windows 账户下，脚本自动创建 Python 虚拟环境并安装缺失依赖。
3. 保留脚本窗口，在云端「设备管理」确认该笔记本在线、S50 已连接并查看上报的 S50 IP。按 `Ctrl+C` 停止。以后双击即可沿用配置。

首次连接时在 S50 上允许这台笔记本进行无线调试。需要界面预置回放时，先把同一份评测集下载到现场，用现场 CLI 校准。若校准命令也启用模型，需为这条独立命令配置现场模型凭据。 [校准命令](PHASE4_RUN.md)

## 5. 依次做验收

1. **认证和网络。** 从现场打开云端控制台并登录。匿名访问 `/api/ping` 返回 `401`。旧 HTTP Agent 路由返回 `426`。用新脚本启动 Agent 后，「设备管理」应显示设备在线、S50 状态和已上报的 IP。
2. **单条文字用例。** 上传一份最小评测集，在「开始测试」选择执行设备和一个明确支持的动作，例如调大音量。勾选「使用 S50 文字接口（ADB）」，首轮关闭「开启模型评判秒控结果」，确认所选设备领取任务，结果可以播放录屏、打开截图并导出为原 Excel 格式。
3. **SecPerf 与时延。** 确认云端详情和导出出现实测路径、时延起点及终点。若动作已执行但没有时延，在现场查看 S50 固件是否支持从测试助手包读取 `files/secperf/secperf.log`，以及本轮是否产生了可匹配的目标动作。录屏正常不能替代 SecPerf 验证。
4. **较大证据与任务控制。** 选择多轮用例生成一条超过 10 MiB 的实际录屏，回看该文件，核对无截断或哈希失败。再测暂停、继续、停止和非成功用例重跑。运行中查看现场 `run.log` 与云端任务状态，记录较慢网络下停止的回执时间。
5. **启用模型与语音。** 用同一条用例打开模型评判，检查有逐轮判分理由。再关闭文字接口，检查唤醒、实际外放、ASR 和 SecPerf。验证有录音时优先播放真实录音，录音库为空时播放 TTS 唤醒音频。分别确认稳定后再跑整表。
6. **重启验证。** 在无任务时重启服务，确认之前上传的评测集、模型配置、唤醒录音和历史报告仍可查看。

## 6. 排障、恢复和备份

| 现象 | 检查 |
| --- | --- |
| 云端有任务，一直显示排队 | 检查指定设备的 Agent 配置、ECS 入方向规则、Agent ID 与令牌，以及 S50 的 ADB 连接。切换设备只会切换页面展示的任务，已排队的任务仍由原设备领取。 |
| `401` 或浏览器提交返回 `403` | Agent 的 Bearer 和网页 Basic 凭据是两套。确认代理保留认证头，`ECHO_EVAL_PUBLIC_ORIGIN` 与浏览器地址一致。 |
| 大录屏上传 `409` 或 `413` | 对照 Next 日志是否有 `Request body exceeded`，确认实际运行版本、代理请求体限制和应用文件上限。大于 256 MiB 的单件证据保留在现场，详情会标记。 |
| 模型 `400`、`413`、`502` 或 `504` | 查请求体限制、Base URL、模型是否支持图片、密钥、云主机出网和代理超时。模型代理应用侧约 125 秒截止，并限制单次请求为 24 MiB。 |
| 界面显示的等待或唤醒设置未生效 | 检查当前用例在现场工作目录下的 `device.json` 与现场 `configs/device.yaml`。使用开测页显式覆盖需要验证的参数。 |
| 秒控批跑显示「等待重连」 | 云端和现场 Agent 更新后，新领取的秒控批跑可在用例之间等待重连。原任务继续占用设备。确认原领用后按最新的继续、暂停或停止指令处理，进度和证据可单独补传。 |
| Agent 进程异常退出 | 重新启动新版 Windows Agent 上报现场中断结果，再在任务详情选择重跑范围。旧版未绑定子进程的 Agent，先确认残留进程退出，再执行 `.\start-agent.cmd -RecoverInterrupted` 上报旧任务。主对话、探索式评测和旧版 Agent 的任务仍沿用原有 60 秒中断处理。 |

现场每次运行的工作目录默认为 `artifacts/agent/<任务ID>/<尝试次数>/`，其中 `run.log` 可用于排查。删除云端历史任务会清理云端证据，现场副本按现场的数据保留周期管理。

云端在项目目录的 `artifacts` 下保存评测集、任务、证据和网页配置，在 `assets/tts_library` 保存预合成语音。升级前等活动任务结束，停止现场 Agent 和云端服务，再备份数据、`.env` 和当前发布物。备份含启动及模型凭据，按项目密钥的访问级别保存。

```bash
umask 077
backup="echo-eval-data-$(date +%F-%H%M%S).tar.gz"
tar -czf "$backup" .env artifacts assets/tts_library
tar -tzf "$backup" >/dev/null
```

升级时在原项目目录拉取新代码并运行 `./start-cloud.sh --background`。回滚时可切回上一版原生启动的发布物，继续使用同一项目路径下的数据。

## 本次验证范围

在 Windows 隔离环境用升级后的生产构建验证了 Basic 登录、任务领取和 Agent Bearer 鉴权。12 MiB 模拟模型请求、64 MiB 证据上传以及约 12.1 MiB 唤醒录音上传均成功，匿名控制台和 Agent API 返回 `401`。Agent、SecPerf、导出和应用清理相关的 15 个测试通过。

实际服务器上的公网入站、真实模型网关和现场 S50 需按第 5 节验收。
