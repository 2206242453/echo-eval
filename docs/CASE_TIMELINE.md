# 多用例测试时间线

本文说明当前 echo-eval（`judge_async: true`）批量跑 Excel/CSV 时，**每条用例**与**整批**在时间上如何衔接：录屏、语音、回桌面、异步评判。

相关实现：`src/echo_eval/runner/excel_runner.py`、配置 `configs/device.yaml` 的 `run:` 段。

---

## 1. 总览：设备串行，评判并行

```
用例1 设备 ████████████████░░░░░░░░░░░░░░
用例1 评判         ░░████████████
用例2 设备               ████████████████
用例2 评判                     ░░████████████
用例3 设备                           ████████████
…
整批结束：等所有后台评判完成 → 写 summary
```

| 轴 | 行为 |
|----|------|
| **设备** | 独占时间轴：TTS → 录屏（含播报）→ pull → Home → 立刻下一条 |
| **评判** | 后台队列：抽帧 + VL/mock；默认最多 3 路并行，**不挡**下一条开测 |

**v0.29 同「用例 ID」多行（方案 A）**：表中连续多行同一 ID 合并为 **一条**用例——预置只做一次，各轮语料按从上到下顺序在同一次录屏中播完，**整 ID 结束后才 Home**（轮次之间不回桌面）。

评判失败只记本条 error，不中断其它设备用例和其它评判。

---

## 2. 单条用例：设备侧时间线

| 阶段 | 做什么 | 时长（量级） | 是否录屏 |
|------|--------|--------------|----------|
| 1. 准备 | 建目录、连 ADB | 通常不足 1s | 否 |
| 2. TTS 合成 | 各步先合成 `.wav`（**尚未播放**） | 视句数 / SAPI，约数秒 | 否 |
| 3. 开录 | 启动 scrcpy 或 ADB screenrecord，计划时长见 §3 | — | **开始** |
| 4. head | 开录后空等 `head_delay_sec`（默认 **1s**） | 1s | 是 |
| 5. 播报循环 | 每步：播 wav → 句后采图（ASR+时延）∥主机麦 MOS → 再补足「等待时间」 | Σ(语音时长 + max(wait, 各指标窗)) | 是 |
| 6. tail | 最后一条语料的观察窗口结束后，按 `tail_sec` 额外录制 | 默认 **0s** | 是 |
| 7. 停录 | 发出停录信号，等 MP4 写完 | 取决于录屏进程 | 结束 |
| 8. pull | 拉 `capture.mp4`，删设备端文件 | 视文件大小 | 否 |
| 9. Home | 按 Home + `return_home_wait_sec`（默认 **2s**） | ≈2s | 否 |
| 10. 交接 | 本条入评判队列 → **立刻开下一条设备** | ≈0 | 否 |

### 样例：`demo_weather_001`（`cases/examples/sample_weather.csv`）

假设关闭唤醒和各项评测等待，表内两步等待分别为 2 秒和 3 秒。

```
t=0       开录
t=0 ~ 1   head（静默，默认 1s）
t≈1       播「小艺小艺」 → 语音时长 d1
          再等 2s（表「等待时间」）
          播「今天西安天气怎么样」 → d2
          末句至少观察 8s（覆盖表内的 3s）
          发出停录信号，等 MP4 写完（默认 tail 为 0）
随后       pull → Home（再等约 2s）→ 入评判队列 / 开下一条
```

---

## 3. 录屏计划时长

开录前根据已合成的语音时长、唤醒和各项等待计算预计时长。

```text
planned_duration_sec = max(5, ceil(head + wake + Σ(d_i + wait_i) + tail + buffer))
```

| 符号 | 来源 | 默认 |
|------|------|------|
| `head` | `run.head_delay_sec` | 1 |
| `d_i` | 第 i 句 wav 时长 | — |
| `wake` | 每次唤醒的语音和等待预算之和 | 按唤醒配置 |
| `wait_i` | 取表内等待或默认值与启用的各项观察窗口的最大值 | 步间默认 3 秒，语音末句至少 8 秒 |
| `tail` | `run.tail_sec` | 0 |
| `buffer` | 设备读写和音量设置的预留时间 | 按步骤数计算 |

秒控语音在末句播放器返回时启动单调计时。即使关闭所有评测等待，也至少观察 8 秒。已等待的时间计入这 8 秒。例如，12 秒的时延窗口和 2 秒的额外录制会至少等待 14 秒。文字接口与主对话沿用各自的停录规则。

scrcpy 的语音录屏上限 `recording_limit_sec` 在计划时长外预留 60 秒，并为每次启用的唤醒截图评判预留一次模型超时。正常执行时，Agent 在观察和额外录制完成后主动停录。额外预留的预算不会增加正常等待。

**录屏覆盖范围** = head + 全部播报与步间等待 + tail。  
**不含**：TTS 合成、pull、Home、抽帧、评判。

每步相对开录的偏移写入产物 `timeline.json` 的 `play_offset_sec`。

---

## 4. 单条用例：评判侧（后台）

设备第 9 步完成后入队：

| 阶段 | 做什么 | 是否挡设备下一条 |
|------|--------|------------------|
| 排队 | 最多 `judge_parallel` 路同时跑 | 否 |
| 抽帧 | 从本条 `capture.mp4` 按 `capture.fps` 抽帧 | 否 |
| VL / mock | 写 `evaluation.json`、`report.md` 等 | 否 |

`judge_async: false` 时恢复同步：本条评判结束才开下一条（旧行为）。

---

## 5. 多用例串接（设备轴）

```
[用例1: TTS → 录屏(含播报) → pull → Home]
        └─ 评判1 后台 ───────────┐
[用例2: TTS → 录屏 → pull → Home] │
        └─ 评判2 后台 ─────┐    │
[用例3: …]                  │    │
…                          ▼    ▼
全部设备跑完后，等评判队列清空 → 写 batch summary → 任务结束
```

**下一条开测时刻 ≈ 上一条 Home 完成**，不必等上一条 VL 结束。

Web 控制台「当前任务」用两条进度条区分：**设备** / **评判**。

---

## 6. 相关配置（`configs/device.yaml` → `run:`）

| 项 | 默认 | 作用 |
|----|------|------|
| `head_delay_sec` | 1 | 开录后、第一句前的静默 |
| `tail_sec` | 0 | 最后一次观察窗口结束后额外录制的时长 |
| `step_wait_sec` | 3 | 表无「等待时间」时的默认步间等待；多轮对话的轮间距也靠它（无单独 `round_gap_sec`） |
| `return_home_after_case` | true | 每条结束后是否按系统 Home |
| `return_home_wait_sec` | 2 | Home 后等多久再开下一条 |
| `judge_async` | true | 抽帧+评判是否后台并行 |
| `judge_parallel` | 3 | 同时评判条数 |

表内「等待时间」按步覆盖 `step_wait_sec`。

---

## 7. 产物中的时间线索

每条用例目录（`artifacts/<时间>_<case_id>/`）大致包含：

| 文件 | 时间相关内容 |
|------|----------------|
| `steps/step_XX.wav` | 合成语音（开录前生成） |
| `capture.mp4` | 设备录屏（head～tail） |
| `timeline.json` | `record_started_at`、`planned_duration_sec`、每步 `play_offset_sec` / `duration_sec` / `wait_sec` |
| `timeline.json` 的 `recording_stop` | `play_returned_at_host`、`request_at_host`、`finalized_at_host` 分别记录笔记本上的末句播放返回、请求停录和收尾完成时间。查看 `wait_after_play_sec` 可得到从播放返回到请求停录的实际等待秒数。若 `ended_early` 为真，视频可能已提前结束。 |
| `frames/` | 评判用抽帧（异步，在 pull 之后后台生成） |
| `evaluation.json` / `report.md` | 评判结果（异步完成时间晚于设备结束） |

批量：`artifacts/batch_<时间>/summary.json`（整批含全部评判结束后写出）。
