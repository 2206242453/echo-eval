"""Multi-frame GUI poll judge — E1 port of TestApp evaluate_gui_poll_images."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any, Callable

from echo_eval.device.media_session import VIDEO_GUIDE
from echo_eval.device.playback_speed import PLAYBACK_SPEED_GUIDE
from echo_eval.judge.client import chat_vision
from echo_eval.judge.frame_selection import FrameFilterOptions, select_changed_frames
from echo_eval.judge.model_config import load_vl_eval_config
from echo_eval.judge.schema import (
    normalize_gui_poll_evidence_refs,
    normalize_exceptions,
    parse_json_content,
    reject_placeholder_success,
)


ProgressCb = Callable[..., None]


def subsample_image_paths(image_paths: list[str], max_images: int = 16) -> list[str]:
    """Port of TestApp _subsample_image_paths."""
    paths = [p for p in (image_paths or []) if p]
    if len(paths) <= max_images:
        return paths
    if max_images <= 2:
        return [paths[0], paths[-1]][:max_images]
    inner_budget = max_images - 2
    inner = paths[1:-1]
    if not inner:
        return [paths[0], paths[-1]]
    if len(inner) <= inner_budget:
        return [paths[0]] + inner + [paths[-1]]
    step = (len(inner) - 1) / float(inner_budget - 1) if inner_budget > 1 else 0
    picked = []
    for i in range(inner_budget):
        idx = int(round(i * step)) if inner_budget > 1 else 0
        idx = min(max(idx, 0), len(inner) - 1)
        picked.append(inner[idx])
    out = [paths[0]]
    for p in picked:
        if p not in out:
            out.append(p)
    if paths[-1] not in out:
        out.append(paths[-1])
    return out[:max_images]


def encode_image(image_path: str) -> str:
    with open(image_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def _emit(progress_cb: ProgressCb | None, phase: str, percent: int, message: str = "") -> None:
    if not progress_cb:
        return
    try:
        progress_cb(phase=phase, percent=percent, message=message)
    except Exception:
        pass


def _expectation_key(value: Any) -> str:
    return "".join(str(value or "").split()).rstrip("。．.")


def _complete_verdict(parsed: Any, expectations: list[str]) -> bool:
    if not isinstance(parsed, list) or len(parsed) != len(expectations) + 1:
        return False
    if any(not isinstance(item, dict) or item.get("result") not in ("success", "failed") for item in parsed):
        return False
    return (
        parsed[-1].get("final_result") is not None
        and all(
            item.get("final_result") is None and _expectation_key(item.get("expectation")) == _expectation_key(expected)
            for item, expected in zip(parsed[:-1], expectations)
        )
    )


def evaluate_gui_poll_images(
    image_paths: list[str],
    exceptions: Any,
    *,
    progress_cb: ProgressCb | None = None,
    model_cfg: dict[str, Any] | None = None,
    case_context: dict[str, Any] | None = None,
    frame_filter: FrameFilterOptions | None = None,
) -> dict[str, Any]:
    """
    E1: main VL call + JSON parse + local normalize/placeholder rules.
    Skips TestApp evidence grounding / repair (E2/E3).
    """
    paths = [p for p in (image_paths or []) if p and os.path.isfile(p)]
    if not paths:
        return {"raw": "", "parsed": None, "images": []}

    _emit(progress_cb, "vl_prepare", 35, "准备截图评判")
    image_selection = None
    selection = None
    if frame_filter is not None and frame_filter.threshold_pct > 0:
        selection = select_changed_frames(paths, frame_filter, max_images=16)
        image_selection = {"method": "uniform_fallback", "threshold_pct": frame_filter.threshold_pct}
        if selection is not None:
            selected, candidates = selection
            image_selection.update(method="visual_change", image_count_after_filter=candidates)
    if selection is None:
        selected = subsample_image_paths(paths, max_images=16)
    cfg = model_cfg or load_vl_eval_config()
    expectations = normalize_exceptions(exceptions)
    base_timeout = float(
        cfg.get("timeout_sec")
        or cfg.get("timeout")
        or os.environ.get("VL_EVAL_TIMEOUT_SEC")
        or 120
    )
    timeout_sec = min(600.0, base_timeout + 20.0 * len(selected))

    names = [os.path.basename(p) for p in selected]
    numbered = "\n".join(f"  图{i}: {n}" for i, n in enumerate(names, 1))
    context_block = ""
    title_source = "同一页能确认片名（标题/选集/简介）"
    title_exception = ""
    if case_context is not None:
        playback_guide = ""
        screenshot_guide = ""
        if case_context.get("capture_backend") == "screencap":
            screenshot_guide = (
                "- 本次只在命令边界取图。evidence_images.before 和 after 是每条语料的前后截图文件名。"
                "请按文件名对照当前提供的图。缺失的图和两张图之间的画面均为未知。"
            )
        if any(
            "mango_playback" in ((step.get("device_state") or {}).get(phase) or {})
            for step in case_context.get("steps", []) for phase in ("before", "after")
        ):
            playback_guide = f"\n{PLAYBACK_SPEED_GUIDE}\n仅有播放画面或广告不能判定调速成功。两种证据都不足时判 failed。\n"
        if any(
            "media_session" in ((step.get("device_state") or {}).get("after") or {})
            for step in case_context.get("steps", [])
        ):
            playback_guide += "\n" + VIDEO_GUIDE
            title_source = "能从同页标题、选集、简介或该步有效的媒体会话确认目标影片"
            title_exception = "。仅视频片名和集数可按视频播放核对规则使用该步的媒体信息补证"
        context_block = f"""
用例上下文和设备实测值的使用规则：
- precondition_steps 是正式语料执行前的预置步骤，供理解初始场景。steps 按执行顺序列出每条语料及其轮次和预期。把每条预期与对应轮次的语料、画面和设备实测值对照。同一轮次有多条语料时，结合该轮完整执行过程判断。
- case_device_state 是整条用例的前后实测值，分别在预置完成后、第一条指令下发前，以及最后一条指令执行并等待结束后采集。每轮的 device_state 提供该条指令单独的前后实测值。
- 判定顺序：对每条音量、亮度或静音预期，先查看该轮截图中的滑块、档位、百分比或静音状态。截图足以确认成功或失败时，以截图为准，即使设备读数不一致。滑块出现本身、画面整体明暗变化或无法辨认音频流的图标，不能证明具体设置已达到预期。
- 仅当截图缺失或无法判断某项预期时，才用对应轮次的设备前后读数。未指定音频流的「音量」使用 system_volume（Android STREAM_SYSTEM），明确指定媒体或其他音频流时使用 media_volume 或 other_audio_streams 中对应的读数。screen_brightness 表示系统亮度设置。
- 使用读数时，绝对百分比按取值范围换算并考虑档位取整；相对变化及保持不变须比较对应操作前后的读数。整条用例的预期可使用 case_device_state。null 表示未知，预置目标或语料中的数值不代表实测结果。两种证据都不足时判 failed。
- 在 reason 中说明使用的是截图还是设备读数。用截图判定时引用可辨认的控件或数值；回退到读数时说明截图缺少什么证据，并列出对应轮次和前后读数。evidence 只引用实际支持结论的截图，没有相关截图时可用空数组。
{screenshot_guide}
{playback_guide}
用例上下文和设备实测值（JSON）：
{json.dumps(case_context, ensure_ascii=False, indent=2)}
"""
    prompt = f"""
你是一个严格的 GUI 任务评判员。下面按时间顺序给出任务执行过程中的 gui_poll 截图
（共提供 {len(selected)} 张，标记为 图1…图{len(selected)}，包含首尾和按画面或时间选出的中间帧）。
请先查看**全部**截图，对照 exceptions 逐条判断。音量、亮度和静音仅在截图证据不足时参考设备读数。
默认从严：不确定、证据不足、只完成一半流程时，一律判 failed。

重要（证据图必须与画面一致）：
- 「图N」只表示本批列表中的第 N 张（见下方对照表），与文件名里的 gui_poll_数字 不是同一套编号，禁止混用
- evidence[].image 必须写对照表中的完整文件名（例如 {names[min(7, len(names)-1)] if names else 'xxx_gui_poll_6.jpg'}），不要只写「图N」或「gui_poll_N」
- evidence[].reason 只能描述**该文件名对应那一张图里实际可见**的内容；禁止把后一帧的弹窗/页面写到前一帧上
- 若某现象只在后一帧出现，证据必须引用出现该现象的那一帧文件名

判定规则（必须遵守，否则判 failed）：
- 仅打开 App / 仅进入某功能首页 / 仅出现输入框或占位文案，不等于任务完成
- expectation 中出现的具体目标名（如地名「钟楼」「西安钟楼」、影片名、商家名等）必须在**至少一张**截图中作为已选中/已填入/已搜索到的结果可见。禁止把空输入框、占位提示当成已达成{title_exception}
- 下列占位/引导文案单独出现时，不得当作目的地或目标已设置成功：「你要去哪儿」「请输入目的地」「搜索目的地」「去哪儿」「请输入」「搜索影片/地点」等
- expectation 里的「或」只表示“可用不同控件证明同一完成态”（例如已设好目的地后的确认键，或已进入呼叫确认页）；不是“做到任意一半就算过”
- 若最终停留在：未填目的地的打车首页、整页都是会员开通（没有该影片播放器在出画）、搜索页未点进目标、详情页播放器未出画等中间态，判 failed
- 播放类期望要求已进入目标影片的播放器且画面正在出画（正片、预告、贴片广告都算），并且{title_source}，才判 success
- 目标影片已确认时，播放器上的贴片广告倒计时（如「开通黄金VIP关闭此广告」「剩余xx秒」）不影响进入播放器的判断。广告本身不能证明目标片名
- 对话里出现「GUI任务执行失败」不能推翻画面上该影片播放器已在出画的证据
- 只有静止海报、播放器黑屏、仅有「立即播放/去观看」且没有画面在动，仍判 failed
- 对每条 expectation 独立判断：综合整段截图序列，而非只看单张
- 全部 expectation 都 success 时，final_result 才为 success；任一 failed 则 final_result 必须 failed
- 按 exceptions 的原顺序每条输出一个对象。完整照抄 expectation，不得合并、改写或跳过任何一条
- 每条 reason 限 90 字，只写支持结论的关键画面或读数。不要输出 think 字段或解释性前后缀
- 仅在 final_result 条目中给出 evidence：最多三张关键截图（去重），每张写清入选原因
- evidence[].reason 为该图入选原因（20～60字）；可选 elements 为该画面关键元素短词
- 严格输出 JSON 数组，不要用 ``` 包裹，以 [ 开头：
[
  {{
    "expectation":"...",
    "reason":"综合序列判断的理由",
    "result":"success"
  }},
  {{
    "final_result":"整体",
    "reason":"整体结论",
    "result":"success",
    "evidence":[
      {{"image":"{names[0] if names else 'xxx_gui_poll_1.jpg'}","reason":"已打开优酷并出现搜索结果","elements":["优酷首页","搜索框"]}},
      {{"image":"{names[-1] if names else 'xxx_gui_poll_15.jpg'}","reason":"播放页可见暂停键与进度00:02","elements":["暂停按钮","进度条"]}}
    ]
  }}
]

本批送入模型的截图对照表（图序号 = 下列顺序，必须按此引用文件名）：
{numbered}
{context_block}

期望内容（exceptions）：
{json.dumps(expectations, ensure_ascii=False)}
"""

    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for path in selected:
        # mime hint; jpeg data url works for jpg/png for most gateways
        suffix = Path(path).suffix.lower()
        mime = "image/png" if suffix == ".png" else "image/jpeg"
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{encode_image(path)}"},
            }
        )

    _emit(
        progress_cb,
        "vl_main",
        45,
        f"截图 VL 评判中（{len(selected)}/{len(paths)} 张）",
    )
    raw_result = ""
    parsed = None
    for attempt in (1, 2):
        request_cfg = cfg
        if attempt == 2:
            request_cfg = {**cfg, "max_tokens": max(int(cfg.get("max_tokens") or 3072), 4096)}
            _emit(progress_cb, "vl_retry", 60, "评判返回不完整，正在重试")
            print("[echo-eval][warn] GUI 评判输出无效，重试一次", flush=True)
            content[0] = {
                "type": "text",
                "text": prompt + "\n重试要求：第一字符为 [。逐条照抄预期，每条理由控制在 40 字内，末尾闭合 JSON 数组。",
            }
        raw_result = chat_vision(
            request_cfg,
            [{"role": "user", "content": content}],
            temperature=0.0,
            max_tokens=int(cfg.get("max_tokens") or 3072),
            timeout_sec=timeout_sec,
        )
        candidate = parse_json_content(raw_result)
        if _complete_verdict(candidate, expectations):
            for item, expected in zip(candidate[:-1], expectations):
                item["expectation"] = expected
            parsed = normalize_gui_poll_evidence_refs(candidate, names)
            parsed = reject_placeholder_success(parsed, expectations)
            parsed[-1]["result"] = "success" if all(item["result"] == "success" for item in parsed[:-1]) else "failed"
            break

    _emit(progress_cb, "vl_done", 95, "截图评判完成")
    return {
        "raw": raw_result,
        "parsed": parsed,
        "images": names,
        "image_count_total": len(paths),
        "image_count_used": len(selected),
        "image_selection": image_selection,
        "attempts": attempt,
    }
