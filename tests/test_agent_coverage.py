from datetime import datetime, timedelta, timezone

import pytest

from echo_eval.runner import agent_coverage
from echo_eval.runner.agent_coverage import DISCOVER_PROMPT, READY_PROMPT, VERIFY_PROMPT, run_coverage


def candidate(target, utterance, expected, *, direction=None):
    result = {"target": target, "utterance": utterance, "expected": expected, "action": "click"}
    if direction:
        result.update(action="scroll", direction=direction, scrollBounds=[0, 0, 1000, 1000])
    return result


def run_scripted(tmp_path, transitions, answer, *, follow_subpages=False, on_send=None, **callbacks):
    current = "outside"
    events = []
    commands = []

    def send(utterance):
        nonlocal current
        commands.append(utterance)
        if on_send:
            on_send(utterance)
        current = transitions.get((current, utterance), current)

    def capture(path):
        path.write_text(current, encoding="utf-8")

    def ask(prompt, context, images):
        frames = [image.read_text(encoding="utf-8") for image in images]
        if prompt == READY_PROMPT:
            assert current != "outside"
            return {"ready": frames[-1] != "ad" and len(set(frames)) == 1, "reason": "核对目标页面"}
        return answer(prompt, context, frames)

    run_coverage(
        "芒果TV", "打开芒果TV", tmp_path, capture=capture, send_text=send, ask=ask,
        emit=events.append, in_scope=lambda: current != "outside", follow_subpages=follow_subpages,
        sleep=lambda _seconds: None, **callbacks,
    )
    return events, commands


def test_prioritizes_scroll_then_restores_the_view_before_continuing(tmp_path):
    search = candidate("搜索", "点击搜索", "打开搜索页")
    scroll = candidate("推荐列表", "向上滑", "露出新推荐", direction="up")
    details = candidate("详情", "点击详情", "显示详情窗口")
    new = candidate("继续观看", "点击继续观看", "显示播放状态")

    def answer(prompt, _context, frames):
        if prompt == DISCOVER_PROMPT:
            return {
                "page": "推荐", "view": frames[-1],
                "candidates": {
                    "recommendations": [search, details, scroll],
                    "more": [search, details, new],
                    "playing": [new],
                }[frames[-1]],
            }
        assert prompt == VERIFY_PROMPT
        return {
            "outcome": "passed", "samePage": frames[-1] != "search",
            "reason": "截图出现了预期变化",
        }

    events, commands = run_scripted(tmp_path, {
        ("outside", "打开芒果TV"): "recommendations",
        ("more", "点击搜索"): "search",
        ("search", "返回"): "more",
        ("recommendations", "向上滑"): "more",
        ("more", "点击继续观看"): "playing",
    }, answer)
    assert commands == ["打开芒果TV", "向上滑", "点击搜索", "返回", "点击详情", "点击继续观看"]
    assert events[-1]["outcome"] == "succeeded"
    assert events[-1]["coverage"] == {
        "discovered": 4, "executed": 4, "passed": 4, "failed": 0, "inconclusive": 0, "skipped": 0,
    }
    assert any(event.get("phase") == "restore" and event.get("outcome") == "passed" for event in events)


def test_dispatches_by_target_priority_and_uses_short_utterances(tmp_path):
    position = {**candidate("第一个推荐", "点第一行第一个", "打开推荐"), "targetKind": "position"}
    icon = {**candidate("播放入口", "点击左边的播放图标", "开始播放"), "targetKind": "icon", "label": "播放图标"}
    text = {**candidate("右下角我的页签", "点击右下角的我的页签", "打开我的页面"), "targetKind": "text", "label": "我的"}
    scrolls = [
        candidate("推荐列表", "往右滑动", "露出右侧内容", direction="right"),
        {**candidate("推荐栏", "滑动推荐区域", "露出新推荐", direction="left"), "region": "推荐栏"},
        candidate("推荐列表", "往下滑动", "露出上方内容", direction="down"),
        candidate("推荐列表", "往上滑动", "露出下方内容", direction="up"),
    ]

    def answer(prompt, _context, _frames):
        if prompt == DISCOVER_PROMPT:
            return {"page": "首页", "view": "推荐", "candidates": [position, icon, *scrolls, text]}
        return {"outcome": "passed", "samePage": True, "reason": "可见目标变化"}

    events, commands = run_scripted(tmp_path, {("outside", "打开芒果TV"): "home"}, answer)
    assert commands == ["打开芒果TV", "向上滑", "向下滑", "向左滑", "向右滑", "点击播放图标", "点击第一行第一个", "点击我的"]
    assert events[-1]["coverage"]["executed"] == 7


def test_discovery_only_keeps_swipes_reachable_from_the_default_central_path():
    top_bar = {**candidate("顶部导航", "左滑", "显示更多导航", direction="left"), "scrollBounds": [0, 0, 1000, 180]}
    main = {**candidate("主内容", "上滑", "显示下方内容", direction="up"), "scrollBounds": [0, 200, 1000, 1000]}
    narrow = {**candidate("中间窄区域", "左滑", "显示右侧内容", direction="left"), "scrollBounds": [400, 200, 600, 800]}
    unknown = candidate("未知区域", "右滑", "显示左侧内容", direction="right")
    del unknown["scrollBounds"]
    movie = candidate("电影", "点击电影", "打开电影频道")
    _, _, candidates = agent_coverage._candidates({
        "page": "首页", "view": "推荐", "candidates": [top_bar, main, narrow, unknown, movie],
    }, "芒果TV")
    assert [(item.target, item.utterance) for item in candidates] == [("主内容", "向上滑"), ("电影", "点击电影")]


@pytest.mark.parametrize(("scope", "label", "sdk", "fallback", "expected"), [
    ("网易云音乐", "每日推荐", "每日推荐", "", "每日推荐"),
    ("芒果TV", "每日推荐", "每日推荐", "", "点击每日推荐"),
    ("芒果TV", "倍速 1.5", "1.5倍速", "", "倍速调到一点五"),
    ("芒果TV", "播放进度", "跳到1分30秒", "", "跳到1分30秒"),
    ("S50 设置", "屏幕亮度", "亮度调到50%", "", "亮度调到百分之50"),
    ("芒果TV", "亮度", "亮度调到50%", "", "点击亮度"),
    ("芒果TV", "搜索", "", "", "点击搜索"),
    ("芒果TV", "全网搜索", "", "点右上角放大镜", "点击右上角放大镜"),
    ("芒果TV", "全网搜索", "", "", "点全网搜索"),
    ("芒果TV", "简.爱", "", "", "点击简爱"),
    ("芒果TV", "点*歌", "", "", "点击点歌"),
])
def test_sdk_templates_take_precedence_with_click_fallback(scope, label, sdk, fallback, expected):
    item = {
        **candidate(label, fallback, "界面出现对应变化"), "targetKind": "text", "label": label, "sdkUtterance": sdk,
    }
    _, _, candidates = agent_coverage._candidates({"page": "首页", "view": "推荐", "candidates": [item]}, scope)
    assert candidates[0].utterance == expected
    assert candidates[0].label == label


def test_search_candidate_requires_an_app_and_a_keyword():
    item = {"target": "一句话搜索", "action": "search", "searchQuery": "简.爱", "expected": "显示相关结果"}
    response = {"page": "首页", "view": "推荐", "candidates": [item]}
    _, _, candidates = agent_coverage._candidates(response, "芒果TV")
    assert [(row.utterance, row.searchQuery) for row in candidates] == [("搜索简爱", "简.爱")]
    assert agent_coverage._candidates(response, "S50 首页")[2] == []

    item["searchQuery"] = ""
    with pytest.raises(agent_coverage.CoverageError, match="搜索关键词"):
        agent_coverage._candidates(response, "芒果TV")


def test_recovers_identical_scope_and_keeps_sensitive_action_skipped(tmp_path):
    link = candidate("系统设置入口", "点击设置", "打开系统设置")
    payment = candidate("立即支付", "点击立即支付", "支付成功")
    signals = []

    def answer(prompt, _context, frames):
        if prompt == DISCOVER_PROMPT:
            assert frames == ["recommendations"]
            signals.append("discover")
            return {"page": "推荐", "view": "菜单", "candidates": [link, payment]}
        assert prompt == VERIFY_PROMPT
        assert frames == ["recommendations", "outside"]
        return {"outcome": "passed", "samePage": False, "reason": "出现系统设置页"}

    events, commands = run_scripted(tmp_path, {
        ("outside", "打开芒果TV"): "recommendations",
        ("recommendations", "点击设置"): "outside",
    }, answer)
    assert signals == ["discover"]
    assert commands == ["打开芒果TV", "点击设置", "打开芒果TV"]
    assert events[-1]["coverage"] == {
        "discovered": 2, "executed": 1, "passed": 1, "failed": 0, "inconclusive": 0, "skipped": 1,
    }


def test_explores_one_in_scope_subpage_before_resuming_parent_controls(tmp_path):
    search = candidate("搜索", "点击搜索", "打开搜索页")
    detail = candidate("详情", "点击详情", "显示详情窗口")
    history = candidate("历史", "点击历史", "打开历史页")
    visited = []

    def answer(prompt, _context, frames):
        if prompt == DISCOVER_PROMPT:
            page = frames[-1]
            visited.append(page)
            return {
                "page": page, "view": page,
                "candidates": {"recommendations": [search, detail], "search": [history]}[page],
            }
        assert prompt == VERIFY_PROMPT
        return {"outcome": "passed", "samePage": frames[0] == frames[1], "reason": "可见目标变化"}

    events, commands = run_scripted(tmp_path, {
        ("outside", "打开芒果TV"): "recommendations",
        ("recommendations", "点击搜索"): "search",
        ("search", "点击历史"): "history",
        ("history", "返回"): "search",
        ("search", "返回"): "recommendations",
    }, answer, follow_subpages=True)
    assert commands == ["打开芒果TV", "点击搜索", "点击历史", "返回", "返回", "点击详情"]
    assert visited == ["recommendations", "search"]
    assert events[-1]["outcome"] == "succeeded"
    assert events[-1]["coverage"]["passed"] == 3


def test_failed_action_observes_twice_but_does_not_resend_or_stop_next_target(tmp_path):
    search = candidate("搜索", "点击搜索", "打开搜索页")
    recommendations = candidate("推荐", "点击推荐", "出现推荐内容")

    def answer(prompt, context, _frames):
        if prompt == DISCOVER_PROMPT:
            return {"page": "首页", "view": "推荐", "candidates": [search, recommendations]}
        assert prompt == VERIFY_PROMPT
        outcome = "failed" if context["target"] == "搜索" else "inconclusive"
        return {"outcome": outcome, "samePage": True, "reason": "画面没有可辨认的变化"}

    events, commands = run_scripted(tmp_path, {("outside", "打开芒果TV"): "home"}, answer)
    assert commands == ["打开芒果TV", "点击搜索", "点击推荐"]
    verification = [event for event in events if event["type"] == "verification"]
    assert [(event["attempt"], event["final"]) for event in verification] == [(1, False), (2, True)] * 2
    assert events[-1]["coverage"]["failed"] == 1
    assert events[-1]["coverage"]["inconclusive"] == 1


def test_out_of_scope_start_does_not_send_images_for_discovery(tmp_path):
    def unexpected(*_args):
        raise AssertionError("设备未进入范围时不能调用模型")

    events, commands = run_scripted(tmp_path, {}, unexpected)
    assert commands == ["打开芒果TV"]
    assert events[-1]["outcome"] == "interrupted"
    assert events[-1]["coverage"]["executed"] == 0


def test_cancel_after_discovery_stops_before_any_candidate_is_dispatched(tmp_path):
    def answer(prompt, _context, _frames):
        assert prompt == DISCOVER_PROMPT
        (tmp_path / "stop.requested").touch()
        return {"page": "首页", "view": "推荐", "candidates": [candidate("搜索", "点击搜索", "打开搜索页")]}

    events, commands = run_scripted(tmp_path, {("outside", "打开芒果TV"): "home"}, answer)
    assert commands == ["打开芒果TV"]
    assert events[-1]["outcome"] == "cancelled"


def test_refreshes_candidates_if_the_page_changed_before_dispatch(tmp_path):
    commands = []
    events = []
    discovery = []

    def capture(path):
        page = "首页" if path.name.startswith("initial") else "我的页面"
        path.write_text(page, encoding="utf-8")

    def ask(prompt, _context, images):
        frames = [image.read_text(encoding="utf-8") for image in images]
        if prompt == READY_PROMPT:
            return {"ready": len(set(frames)) == 1, "reason": "核对仍处于同一画面"}
        if prompt == DISCOVER_PROMPT:
            discovery.append(frames[-1])
            item = candidate("首页搜索", "点击搜索", "打开搜索") if frames[-1] == "首页" else (
                candidate("历史记录", "点击历史记录", "显示播放历史")
            )
            return {"page": frames[-1], "view": frames[-1], "candidates": [item]}
        return {"outcome": "passed", "samePage": True, "reason": "已出现历史记录"}

    run_coverage(
        "芒果TV", "打开芒果TV", tmp_path, capture=capture, send_text=commands.append, ask=ask,
        emit=events.append, in_scope=lambda: True, sleep=lambda _seconds: None,
    )
    assert commands == ["打开芒果TV", "点击历史记录"]
    assert discovery == ["首页", "我的页面"]
    executed_step = next(event for event in events if event["type"] == "step")
    assert (tmp_path / executed_step["image"]).read_text(encoding="utf-8") == "我的页面"


@pytest.mark.parametrize("use_text", [True, False])
def test_samples_device_clock_and_reports_secperf_after_verify_before_restoring(tmp_path, monkeypatch, use_text):
    start = datetime(2026, 12, 9, 10, 48, 43, tzinfo=timezone.utc)
    end = start + timedelta(milliseconds=100)
    timestamps = iter((start, end))
    timeline = []
    evidence = {"local_logs": {"raw_log_lines": ["stage=ACTION event=END"]}} if use_text else {
        "cloud": {"session_id": "example-session", "reply": "received"},
    }

    def device_time():
        timeline.append("clock")
        return next(timestamps)

    def read_log():
        timeline.append("read")
        return "secperf fixture"

    def summarize(raw, steps, *, text_mode, enabled, window_sec):
        assert raw == "secperf fixture"
        start_key, end_key = (
            ("broadcast_started_at", "broadcast_returned_at") if use_text else ("play_started_at", "play_ended_at")
        )
        assert steps == [{
            "index": 1, "text": "点击搜索",
            start_key: "2026-12-09T18:48:43+08:00",
            end_key: "2026-12-09T18:48:43.100000+08:00",
        }]
        assert text_mode is use_text and not enabled and window_sec >= 0
        return {"utterances": [evidence]}

    def answer(prompt, _context, _frames):
        if prompt == DISCOVER_PROMPT:
            return {"page": "推荐", "view": "首页", "candidates": [candidate("搜索", "点击搜索", "打开搜索页")]}
        timeline.append("verify")
        return {"outcome": "passed", "samePage": False, "reason": "已打开搜索页"}

    monkeypatch.setattr(agent_coverage, "summarize_secperf", summarize)
    def prepare(utterance):
        timeline.append(("prepare", utterance))

    events, _ = run_scripted(
        tmp_path, {
            ("outside", "打开芒果TV"): "home",
            ("home", "点击搜索"): "search",
            ("search", "返回"): "home",
        }, answer, on_send=timeline.append, device_time=device_time, read_secperf_log=read_log,
        text_mode=use_text, prepare_utterance=None if use_text else prepare,
    )
    if use_text:
        assert timeline == ["打开芒果TV", "clock", "点击搜索", "clock", "verify", "read", "返回"]
    else:
        assert timeline == [
            ("prepare", "打开芒果TV"), "打开芒果TV", ("prepare", "点击搜索"),
            "clock", "点击搜索", "clock", "verify", "read", ("prepare", "返回"), "返回",
        ]
    verification = next(event for event in events if event["type"] == "verification")
    assert (verification["attempt"], verification["final"]) == (1, True)
    annotation = next(event for event in events if event["type"] == "secperf")
    assert annotation["step"] == 1 and {key: annotation[key] for key in evidence} == evidence
    assert events[-1]["coverage"]["passed"] == 1


@pytest.mark.parametrize("failure", ["clock", "log"])
def test_secperf_failure_keeps_visual_verdict_and_continues(tmp_path, failure):
    def device_time():
        if failure == "clock":
            raise OSError("clock unavailable")
        return datetime.now(timezone.utc)

    def read_log():
        assert failure == "log"
        raise OSError("log unavailable")

    def answer(prompt, _context, _frames):
        if prompt == DISCOVER_PROMPT:
            return {
                "page": "推荐", "view": "首页",
                "candidates": [candidate("搜索", "点击搜索", "打开搜索页"), candidate("推荐", "点击推荐", "出现推荐内容")],
            }
        return {"outcome": "passed", "samePage": True, "reason": "可见目标变化"}

    events, commands = run_scripted(
        tmp_path, {("outside", "打开芒果TV"): "home"}, answer,
        device_time=device_time, read_secperf_log=read_log,
    )
    assert commands == ["打开芒果TV", "点击搜索", "点击推荐"]
    assert events[-1]["coverage"]["passed"] == 2
    assert [(event["step"], failure + " unavailable" in event["error"])
            for event in events if event["type"] == "secperf"] == [(1, True), (2, True)]
