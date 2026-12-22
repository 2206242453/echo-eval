# 秒控时延与 TTS MOS（P3）

与 GUI 成功率、ASR 准确率**并行**，互不影响。

## 现场 vs pull 后

| 阶段 | 做什么 |
|------|--------|
| **现场** | 录屏前启动持续 logcat 采集，覆盖唤醒、语料下发与操作观察，录屏完成后结束采集。 |
| **后台** | GUI VL、ASR VL、MOS 打分 |

ASR 默认 `capture_mode: offline`：录屏结束后按同样时间轴从 `capture.mp4` 抽帧，适合字幕一闪而过；`live`/`hybrid` 仍保留现场截屏路径。

## 秒控语音 ASR 尾字时延

起点取笔记本播完语料后立即通过 ADB 读取的 S50 时间，终点取本轮 ASR 终稿的设备时间。终稿按 logcat 的 `SecPerf ASR FINAL`、logcat 的 `AISF_VOICE_TIMING ASR_FINAL`、设备 SecPerf 文件的顺序查找，均须通过本轮的关联校验。原文缺失时，可用同轮且长度一致的语音日志或 `TURN ASR_FINAL.text` 补充。`TURN` 的移交时间不参与 ASR 尾字计时。实际转写与语料不一致也计入统计。无法唯一关联终稿时留空，终稿早于取时时保留原始差值。评测结果看板的秒控页展示每个任务的平均 ASR 尾字时延。

## 秒控操控时延（SecPerf）

语音端侧操控时延从本句 ASR 终稿起算。ADB 文字端侧操控时延从本句第一条可关联的 `stage=INTENT event=START` 起算，两种输入分别汇总。语音端到端操控时延从笔记本播完语料后立即通过 `adb shell date +%s.%N` 读取的 S50 时间起算。操控时延以首个目标动作的开始时间为终点，支持新版 `stage=CONTROL event=ACTION_START` 和旧版 `stage=ACTION event=START`。新版通过 `trace` 关联语料，用 `epochMs` 或带时区的 `ts` 取设备时间。显式的 `source=LOCAL`、`source=CLOUD` 分别识别为快、慢路径。配对的 `ACTION END` 时间仍作为执行证据保留。

秒控语音和文字用例均在录屏前启动持续 logcat，订阅 `SecPerf` 和 `AISF_VOICE_TIMING` 等标签。Agent 发送起始标记确认采集已开始，最后一句的观察及录屏结束后停止。现场原始记录保存在 `s50-timing.log`。持续采集失败或无记录时，用 `logcat -d` 补抓缓冲区。仍缺少可关联的时延打点或路径时，再读设备的 `files/secperf/secperf.log` 或 `/data/asr/secperf.log` 补齐。重复事件只使用一次，优先保留 logcat 原始行。可在 `latency_summary.json` 和逐句日志中查看 `log_source`。

语音指令入口的 `stage=INPUT event=START` 或可确认输入来源的 `stage=ASR event=ENTRY` 用于关联语料、ASR 终稿和动作。匹配时先按归一化后的文本定位语料，再按 `trace` 查找目标动作和意图开始记录。ADB 广播前后的设备时间用于定位日志窗口。日志缺少 `epochMs` 时使用带时区的 `ts`。

12 月 16 日版 S50 日志中，多个轮次可能共用同一个语音流和请求 ID。程序按以下规则关联各阶段。

1. 将 `ASR FINAL` 的 `turn` 对应到 `TURN` 和 `INTENT` 的 `trace`。端侧操控从设备记录的 `ASR FINAL` 起算。`TURN ASR_FINAL` 用于确定本轮已接收终稿的时间上限，排除指令执行后重复出现的终稿。窗口内若有已被替换的轮次（`SUPERSEDED`），优先使用唯一仍有效的轮次。
2. 快路径按本轮命中的动作名、执行线程和本地计划匹配 `ACTION START`。慢路径从 `CLOUD SESSION_BOUND` 或 `CLOUD_DISPATCH END` 获取云会话编号，再按 `clientSessionId` 配对 WSS 收发事件。
3. 慢路径通过 `PREP_HIDE_START` 或 `PREP_HIDE_END` 的 `plan` 关联 `CONTROL START` 和同一计划内的目标 `ACTION START`。准备截图和隐藏悬浮窗的时间均不作为目标动作时间。仅确认云端回包时保留原始收发打点，操控时延留空。

语音转写与语料的归一化文本不一致时，按时间窗口查找语音入口。窗口从本句开始播放到观察窗口结束，下一句开始播放时提前截止。窗口内只有一个候选 `trace` 时，沿这个 `trace` 查找目标动作。出现多个候选时标记为关联不明确。识别到同一 `trace` 或请求 ID 时优先用它关联 ASR 终稿。

紧凑日志没有 `trace` 时，ADB 文字以广播窗口和语料 UTF-16 长度核对唯一的 `INTENT START`，并在同一执行链中找目标动作。语音窗口内唯一的 `INTENT START` 与语料长度不一致时，允许用已关联的 ASR 终稿长度核对，并要求意图开始时间在该终稿之后或同毫秒。缺少可关联的意图开始事件时，文字端侧时延留空。缺少 ASR 终稿时，语音端侧时延留空，语音端到端时延仍可使用已关联的动作终点。排除云端解析的准备截图。语音时延按起止设备时间戳相减，终点早于起点的结果保留原始差值。文字端侧起点晚于动作开始时视为时间无效。任务时间、用例详情和导出以北京时间（UTC+08:00）展示。

本地直达计划 `turn_` 或 `plan_is_` 归为快路径。确认语料发往云端或关联到 `cloud_` 计划的目标动作时，归为慢路径，历史实测中路径也计入慢路径。只有准备截图时，实测路径留空。没有匹配的目标 `ACTION START` 时，操控时延的终点和时延均留空。

仅有精简日志时，可以用唯一的 `TURN ASR_FINAL` 关联同一轮的 `FEEDBACK CLOUD_SUBMITTED` 或 `CLOUD_SUCCESS`。再按反馈携带的 `clientSessionId` 查找云端回包。云控成功反馈可显示执行结果，操控时延仍需要目标 `ACTION START`。

开启时延后，语音和文字模式每句至少等待 `latency.window_sec`（默认 8 秒）。关闭时延后仍读取日志识别实测路径。GUI 判分继续使用录屏。

日志出现云端处理证据时，用例详情和探索式评测详情会逐句显示截图上传、业务报文、云侧回包和云控执行，批量结果导出也包含这四项。同一 `clientSessionId` 用于关联上传、`TaskAssignment` 和业务回包。报文的 `fileUUID` 与上传记录一致时标为带图发出，显式的 `fileUUID=-` 标为无图发出。云控状态使用可关联的 `cloud_*` 执行计划及其 `CONTROL END` 结果。

开启时延统计后，实测慢路径的语音和 ADB 文字语料额外展示 **WSS 写出 → 首条业务输出**。有会话字段时，使用同一 `clientSessionId` 的首条 `CLOUD RX_RECEIVED(UserOutput)` 减去 `CLOUD TX_WRITTEN(TaskAssignment)`。首个流式片段即可作为终点。若大包写出只有 `metadata=LARGE` 等精简字段，在同一用例步骤的已提交至首条业务回包之间，查找同进程唯一的候选写出。结果标记为「按时间窗口配对」。出现多个候选、其他任务重叠或回包跨到下一句时，该方式留空。

**SDK 写出 → 首响**在逐句详情、报告和导出中单独展示。现场 Agent 同时采集 `AISF_TEXT_TIMING`，要求同一 PID、`trace_id`、`task_seq` 和文字请求的 `TX_WRITTEN` 与 `FIRST_RESPONSE` 可配对，且 `FIRST_RESPONSE.since_node=TX_WRITTEN`。使用模块报告的 `since_ms`。SDK 提交与秒控组装结束或提交反馈、SDK 首响与同会话首条 `UserOutput` 的设备时间需分别在 50 ms 内对应，且关联唯一。缺少可关联的 WSS 写出时，这一指标可独立展示，仍不填入 WSS 列或 WSS 看板统计。

**只有同一句具备有效端侧操控时延时，WSS 时延才有效。** 端侧操控时延为 0 ms 也有效。缺少有效端侧操控时延、缺少配对、发出记录不唯一或只收到任务状态时，保留原始打点，导出时延留空，任务样本数、平均值、P50 和 P90 均排除该句的 WSS 时延。仅有 `TaskStatusReport` 的语料另行计数。旧版结果也遵循上述规则，且仅在已关联的首条回包明确为 `UserOutput` 并有收发时间时补算。

用例详情中每条已下发语料可打开独立的完整日志文件，查看该句时间窗口内原样保存的 SecPerf 日志和语音模式采集的 `AISF_VOICE_TIMING` 日志。能够按 `trace` 或云会话确认的迟到日志也会保留。日志读取中断或时间窗口内没有记录时，文件会提示采集状态。

秒控看板展示平均 ASR 尾字时延，以及按实测快、慢路径统计的端侧操控和端到端操控均值与有效句数。端侧语音和端侧文字使用独立趋势。路径统计使用起点、终点及路径均有效的样本，缺样本显示「—」。

批跑结果以 `schema_version=2` 保存，新结果的操控终点标为 `action_start`，文字起点标为 `text_intent_start`。历史任务按原取点口径展示在历史趋势中。证据保存在 `timeline.steps[].latency`、`latency_summary.json` 和 `report.md` 中。导出的通用时延列在文字模式取端侧操控时延，在语音模式取端到端操控时延，并单列目标动作开始时间。

## P3 TTS MOS

**背景**：系统 `adb screenrecord` **不录**音频。当前推荐 `capture.backend: scrcpy` 内录，MOS 从 `capture.mp4` 按 `play_end_offset_sec` 抽 wav；无音轨或 `mos.source: host_mic` 时仍可用主机麦。

| 项 | 默认 |
|----|------|
| 音源 | `mos.source: video`（只从 `capture.mp4` 抽；无音轨该句 N/A/error，不补录主机麦） |
| 窗口 | 说完后 5s |
| 非语音 | `ignore_non_speech: true` 时忽略疑似歌曲/视频床底，只评类语音段 |
| 无有效语音 | **N/A**（不记失败） |
| 评分 | 启发式流畅度 **1–5**（静音比、切分、削波等；非听感大模型） |

scrcpy（华为 Android 12 穿刺通过）：

```yaml
capture:
  backend: scrcpy
  scrcpy_audio_codec: aac
  scrcpy_audio_encoder: OMX.google.aac.encoder
mos:
  source: video
  ignore_non_speech: true
```

无声排查（ICPM 已放行后；**页面播歌 mp4 仍无声 = 内录未接到设备播放**）：

目标机为 **Android 12**：scrcpy 默认 `output` 即可，**不要**配置 / 传 `--audio-source=playback`（该源需 Android 13+，本环境不支持）。

1. `ffprobe -select_streams a -show_entries stream=codec_name -of csv=p=0 capture.mp4`  
   - 无输出 → 无音轨；有 `aac` 但播放仍静 → **静音轨**（OEM 音频路由 / 设备音量或静音被改，常见）  
2. 本机穿刺前先确认设备媒体音量非 0、未静音；设备上先播歌，再录 15s：

```bash
scrcpy --serial 192.168.43.244:5555 --no-window --no-playback --time-limit=15 \
  --record=D:/tmp/song.mp4 --audio-codec=aac --audio-encoder=OMX.google.aac.encoder \
  --require-audio
```

3. 临时 MOS：`mos.source: host_mic`（录主机麦听到的外放，不依赖内录）  
4. `where ffprobe`；确认 timeline `capture_backend=scrcpy`

Windows 主机麦（旧路径 / 降级）：

```yaml
mos:
  source: host_mic
  input_format: dshow
  input_device: audio=你的麦克风名称
```

产物：`mos_audio/step_XX.wav`、`mos/step_XX.json`、`mos_summary.json`。

录制/抽音失败时该句 MOS 记 N/A/error，不阻断整例 GUI 评判。

内录可能混入 App 内歌曲/视频声：`ignore_non_speech: true`（默认）用能量调制 + 过零率启发式标记 `media` 帧并排除出流畅度计算；过滤后有效语音过短则 N/A。这不是语义 ASR，极端混叠仍可能误判。
