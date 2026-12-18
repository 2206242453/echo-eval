from datetime import datetime, timedelta, timezone

import pytest

from echo_eval.device.playback_speed import PLAYBACK_SPEED_GUIDE
from echo_eval.runner.agent_coverage import DISCOVER_PROMPT, READY_PROMPT, VERIFY_PROMPT, ModelResponseError, run_coverage


def click(label):
    return {"target": label, "action": "click", "targetKind": "text", "label": label, "expected": f"{label}出现对应变化"}


def scroll(target):
    return {
        "target": target, "action": "scroll", "direction": "up",
        "scrollBounds": [0, 200, 1000, 1000], "expected": "显示列表下方的条目",
    }


def scene(page, view, *candidates):
    return {"page": page, "view": view, "candidates": list(candidates)}


def verdict(outcome="passed", *, change="same", recommendation=None):
    return {
        "outcome": outcome, "samePage": change != "page", "viewChange": change,
        "nextCandidateId": recommendation, "reason": "核对前后截图",
    }


def run_workflow(
    tmp_path, transitions, views, verify, *, follow_subpages=False, before_capture=None, app="芒果TV", goal="",
):
    screen = "outside"
    commands = []
    discoveries = []
    events = []

    def send(utterance):
        nonlocal screen
        commands.append(utterance)
        screen = transitions.get((screen, utterance), screen)

    def capture(path):
        nonlocal screen
        if before_capture and path.name.startswith("before-"):
            screen = before_capture(screen)
        path.write_text(screen, encoding="utf-8")

    def ask(prompt, context, images):
        frames = [image.read_text(encoding="utf-8") for image in images]
        if prompt == READY_PROMPT:
            return {"ready": not frames[-1].startswith("outside"), "reason": "当前目标仍可见"}
        if prompt.startswith(DISCOVER_PROMPT):
            if goal:
                assert context["goal"] == goal
            discoveries.append(frames[-1])
            return views[frames[-1]]
        assert prompt.startswith(VERIFY_PROMPT)
        return verify(context, frames)

    run_coverage(
        app, f"打开{app}", tmp_path, capture=capture, send_text=send, ask=ask,
        emit=events.append, in_scope=lambda: not screen.startswith("outside"), follow_subpages=follow_subpages,
        goal=goal,
        sleep=lambda _seconds: None,
    )
    return commands, discoveries, events


def test_reuses_same_view_and_honors_model_recommendation_within_pending_actions(tmp_path):
    used_id = None

    def verify(context, _frames):
        nonlocal used_id
        if context["target"] == "连播":
            pending = {entry["target"]: entry["id"] for entry in context["pendingCandidates"]}
            assert set(pending) == {"字幕", "弹幕"}
            used_id = pending["弹幕"]
        return verdict(recommendation=used_id)

    commands, discoveries, events = run_workflow(
        tmp_path,
        {
            ("outside", "打开芒果TV"): "player",
            ("player", "点击连播"): "autoplay-on",
            ("autoplay-on", "点击弹幕"): "comments-on",
            ("comments-on", "点击字幕"): "captions-on",
        },
        {"player": scene("播放器", "播放器设置", click("连播"), click("字幕"), click("弹幕"))},
        verify,
    )
    assert commands == ["打开芒果TV", "点击连播", "点击弹幕", "点击字幕"]
    assert discoveries == ["player"]
    assert events[-1]["coverage"]["passed"] == 3


def test_relabelled_scroll_does_not_starve_newly_visible_clicks(tmp_path):
    def verify(context, frames):
        if context["target"] == "第一集":
            assert {entry["target"] for entry in context["pendingCandidates"]} == {"第二集"}
            return verdict()
        if context["action"] != "scroll":
            return verdict()
        if frames == ["top", "more"]:
            # A successful swipe with changed evidence must refresh the queue even when the model calls it the same view.
            return verdict(change="same")
        return verdict(outcome="failed")

    commands, discoveries, events = run_workflow(
        tmp_path,
        {("outside", "打开芒果TV"): "top", ("top", "向上滑"): "more"},
        {
            "top": scene("芒果TV热播", "节目列表顶部", scroll("热播节目列表")),
            "more": scene("芒果TV首页热播", "节目列表下一屏", scroll("主内容区"), click("第一集"), click("第二集")),
        },
        verify,
    )
    assert commands == ["打开芒果TV", "向上滑", "点击第一集", "点击第二集", "向上滑"]
    assert discoveries == ["top", "more"]
    assert events[-1]["coverage"]["passed"] == 3
    assert events[-1]["coverage"]["failed"] == 1


def test_reverse_scroll_restores_old_queue_when_model_reuses_view_name(tmp_path):
    def verify(context, _frames):
        return verdict(change="content" if context["action"] == "scroll" else "same")

    commands, discoveries, events = run_workflow(
        tmp_path,
        {
            ("outside", "打开芒果TV"): "top",
            ("top", "向上滑"): "bottom",
            ("bottom", "向下滑"): "top",
        },
        {
            "top": scene("热播页", "节目列表", scroll("主列表"), click("首屏节目")),
            "bottom": scene("热播页", "节目列表", click("第二屏节目")),
        },
        verify,
    )
    assert commands == ["打开芒果TV", "向上滑", "点击第二屏节目", "向下滑", "点击首屏节目"]
    assert discoveries == ["top", "bottom"]
    assert events[-1]["coverage"]["passed"] == 3


def test_confirmed_return_resumes_parent_queue_without_rescanning(tmp_path):
    def verify(context, _frames):
        return verdict(change="page" if context["target"] == "播放列表" else "same")

    commands, discoveries, events = run_workflow(
        tmp_path,
        {
            ("outside", "打开芒果TV"): "home",
            ("home", "点击播放列表"): "playlist",
            ("playlist", "返回"): "home",
        },
        {
            "home": scene("热播页", "首页", click("播放列表"), click("收藏")),
            "playlist": scene("播放列表", "节目详情", click("介绍")),
        },
        verify,
        follow_subpages=True,
    )
    assert commands == ["打开芒果TV", "点击播放列表", "点击介绍", "返回", "点击收藏"]
    assert discoveries == ["home", "playlist"]
    assert events[-1]["coverage"]["passed"] == 3


def test_pre_dispatch_scope_recovery_discards_old_visible_queue(tmp_path):
    def leave_scope(screen):
        return "outside-detour" if screen == "cached-page" else screen

    commands, discoveries, events = run_workflow(
        tmp_path,
        {
            ("outside", "打开芒果TV"): "cached-page",
            ("outside-detour", "打开芒果TV"): "reopened-home",
        },
        {
            "cached-page": scene("电影详情", "详情页", click("剧集")),
            "reopened-home": scene("首页", "热播", click("我的")),
        },
        lambda _context, _frames: verdict(),
        before_capture=leave_scope,
    )
    assert commands == ["打开芒果TV", "打开芒果TV", "点击我的"]
    assert discoveries == ["cached-page", "reopened-home"]
    assert events[-1]["coverage"]["passed"] == 1


def test_verification_parse_error_preserves_prior_verdict_and_continues(tmp_path):
    attempts = 0

    def verify(context, _frames):
        nonlocal attempts
        if context["target"] == "历史记录":
            attempts += 1
            if attempts == 1:
                return verdict(outcome="failed")
            raise ModelResponseError("模型未返回有效的 JSON 对象。")
        return verdict()

    commands, _, events = run_workflow(
        tmp_path, {("outside", "打开芒果TV"): "home"},
        {"home": scene("首页", "全部", click("历史记录"), click("电影"))},
        verify,
    )
    assert commands == ["打开芒果TV", "点击历史记录", "点击电影"]
    failed = next(e for e in events if e["type"] == "verification" and e.get("error"))
    assert failed["step"] == 1 and failed["final"] and failed["outcome"] == "failed"
    assert "有效的 JSON" in failed["error"]
    assert events[-1]["coverage"]["passed"] == 1
    assert events[-1]["coverage"]["failed"] == 1


def test_discovery_uses_valid_candidates_even_if_one_entry_cannot_be_parsed(tmp_path):
    commands, _, events = run_workflow(
        tmp_path, {("outside", "打开芒果TV"): "home"},
        {"home": scene("首页", "全部", {"action": "click", "targetKind": "text"}, click("电影"))},
        lambda _context, _frames: verdict(),
    )
    assert commands == ["打开芒果TV", "点击电影"]
    discovery = next(e for e in events if e["type"] == "discovery")
    assert "第 1 项候选解析失败" in discovery["warnings"][0]
    assert events[-1]["outcome"] == "succeeded"


def test_video_reveals_center_controls_then_sends_standalone_media_commands(tmp_path):
    screen = "outside"
    commands, events = [], []
    phrases = ["快进10秒", "快退10秒", "二倍速", "1.5倍速", "上一集", "下一集"]
    header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + (1920).to_bytes(4, "big") + (1200).to_bytes(4, "big")

    def send(utterance):
        nonlocal screen
        commands.append(utterance)
        if utterance == "打开芒果TV":
            screen = "hidden"
        elif utterance == "点击坐标960，600":
            screen = "controls"

    def capture(path):
        path.write_bytes(header + screen.encode())

    def ask(prompt, _context, images):
        if prompt == READY_PROMPT:
            return {"ready": True, "reason": "已进入播放器"}
        if prompt == VERIFY_PROMPT:
            return verdict()
        assert prompt == DISCOVER_PROMPT
        visible = images[-1].read_bytes()[24:] == b"controls"
        return {
            **scene("视频播放页", "播放器"),
            "player": {"kind": "video", "controlsVisible": visible, "tapCenterSafe": True},
            "candidates": [
                {"target": phrase, "action": "media", "sdkUtterance": phrase, "expected": "播放器呈现相应变化"}
                for phrase in phrases
            ] if visible else [],
        }

    run_coverage(
        "芒果TV", "打开芒果TV", tmp_path, capture=capture, send_text=send, ask=ask, emit=events.append,
        in_scope=lambda: screen != "outside", sleep=lambda _: None,
    )
    assert commands == [
        "打开芒果TV", "点击坐标960，600", "快进10秒", "快退10秒", "二倍速", "倍速调到一点五", "上一集", "下一集",
    ]
    assert [e["action"] for e in events if e["type"] == "step"] == ["reveal", *["media"] * len(phrases)]


@pytest.mark.parametrize("with_session", [False, True])
def test_video_open_taps_center_before_screenshot_without_repeating_on_retry(tmp_path, with_session):
    screen = "outside"
    titles = iter(["之前的节目", "加载中", "简爱"])
    center = "点击坐标960，600"
    events, activity = [], []
    header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + (1920).to_bytes(4, "big") + (1200).to_bytes(4, "big")
    start = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    timestamps = iter((start, start + timedelta(milliseconds=100), start + timedelta(milliseconds=1600)))

    def send(utterance):
        nonlocal screen
        activity.append(utterance)
        screen = {"打开芒果TV": "home", "点击简爱": "video-hidden", center: "video-controls", "返回": "home"}[utterance]

    def capture(path):
        activity.append(path.name)
        path.write_bytes(header + screen.encode())

    def ask(prompt, context, images):
        if prompt == READY_PROMPT:
            return {"ready": True, "reason": "页面已就绪"}
        if prompt == DISCOVER_PROMPT:
            return scene("首页", "推荐", {**click("简.爱"), "opensVideo": True})
        if with_session:
            assert "视频播放核对规则" in prompt
            state = context["device_state"]
            assert state["before"]["media_session"]["title"] == "之前的节目"
            assert state["after"]["media_session"]["title"] == ("加载中" if "attempt-01" in images[1].name else "简爱")
        else:
            assert prompt == VERIFY_PROMPT
        assert context["utterance"] == "点击简爱"
        assert context["label"] == "简.爱"
        assert context["videoControlsTapped"] is True
        assert images[1].read_bytes().endswith(b"video-controls")
        if images[1].name == "step-01-attempt-01.png":
            return verdict("inconclusive", change="page")
        return verdict("passed", change="page")

    run_coverage(
        "芒果TV", "打开芒果TV", tmp_path, capture=capture, send_text=send, ask=ask, emit=events.append,
        in_scope=lambda: screen != "outside", sleep=lambda _: None,
        read_video=(lambda: {"status": "playing", "title": next(titles)}) if with_session else None,
        device_time=lambda: next(timestamps), read_secperf_log=lambda: "",
    )
    assert activity.count(center) == 1
    assert activity.index("点击简爱") < activity.index(center) < activity.index("step-01-attempt-01.png")
    assert [e["attempt"] for e in events if e["type"] == "verification"] == [1, 2]
    assert [e["utterance"] for e in events if e["type"] == "verification_prep"] == [center]
    assert len([e for e in events if e["type"] == "dispatch"]) == 1
    assert not [e for e in events if e["type"] == "secperf" and "error" in e]
    assert events[-1]["coverage"]["passed"] == 1


@pytest.mark.parametrize(("app", "query"), [("芒果TV", "后会友期"), ("网易云音乐", "周杰伦")])
def test_in_app_search_and_favorite_use_one_utterance(tmp_path, app, query):
    utterance = f"搜索{query}"
    search = {"target": "一句话搜索", "action": "search", "searchQuery": query, "expected": f"显示{query}的搜索结果"}
    actions = [search]
    transitions = {("outside", f"打开{app}"): "home", ("home", utterance): "results", ("results", "返回"): "home"}
    if app == "网易云音乐":
        actions.append({**click("收藏当前歌曲"), "sdkUtterance": "收藏"})
        transitions[("home", "收藏")] = "favorited"

    def verify(context, frames):
        if context["action"] == "search":
            assert context["searchQuery"] == query
            assert frames == ["home", "results"]
            return verdict(change="page")
        assert context["utterance"] == "收藏"
        assert frames == ["home", "favorited"]
        return verdict()

    commands, _, events = run_workflow(
        tmp_path, transitions, {"home": scene("首页", "推荐", *actions), "results": scene("搜索结果页", "结果列表")},
        verify, follow_subpages=True, app=app,
    )
    expected = [f"打开{app}", utterance, "返回"]
    if app == "网易云音乐":
        expected.append("收藏")
    assert commands == expected
    assert events[-1]["coverage"]["passed"] == len(actions)


def test_reaches_mango_speed_control_after_playing_from_a_detail_page(tmp_path):
    speed = {"target": "倍速", "action": "media", "sdkUtterance": "二倍速", "expected": "倍速显示二倍"}
    commands, _, events = run_workflow(
        tmp_path,
        {
            ("outside", "打开芒果TV"): "home",
            ("home", "点击节目"): "detail",
            ("detail", "点击立即播放"): "player",
            ("player", "返回"): "detail",
            ("detail", "返回"): "home",
        },
        {
            "home": scene("首页", "推荐", click("节目")),
            "detail": scene("节目详情", "剧集", {**click("立即播放"), "opensVideo": True}),
            "player": {
                **scene("播放页", "控制栏", speed),
                "player": {"kind": "video", "controlsVisible": True},
            },
        },
        lambda context, _frames: verdict(change="same" if context["action"] == "media" else "page"),
        follow_subpages=True,
    )

    assert commands == ["打开芒果TV", "点击节目", "点击立即播放", "二倍速", "返回", "返回"]
    assert events[-1]["coverage"]["passed"] == 3


def test_mango_speed_keeps_baseline_and_refreshes_each_verification_outside_dispatch_clock(tmp_path):
    activity, events, states = [], [], []
    readings = iter([1.0, None, 2.0])

    def read_playback():
        activity.append("probe")
        rate = next(readings)
        if rate is None:
            raise TimeoutError("ADB timeout")
        return {"status": "playing", "speed": rate}

    def clock():
        activity.append("clock")
        return datetime.now(timezone.utc)

    def ask(prompt, context, _images):
        if prompt == READY_PROMPT:
            return {"ready": True, "reason": "已进入播放器"}
        if prompt.startswith(DISCOVER_PROMPT):
            return {
                "page": "播放页", "view": "控制栏", "player": {"kind": "video", "controlsVisible": True},
                "candidates": [{"target": "倍速", "goalRole": "target", "action": "media",
                                "sdkUtterance": "二倍速", "expected": "倍速调整至 2X"}],
            }
        assert PLAYBACK_SPEED_GUIDE in prompt
        states.append(context["device_state"])
        if len(states) == 1:
            return verdict("inconclusive")
        return {**verdict(), "goalReached": True}

    run_coverage(
        "芒果TV", "打开芒果TV", tmp_path, capture=lambda path: path.write_bytes(b"player"),
        send_text=activity.append, prepare_utterance=lambda s: activity.append("prepare:" + s),
        ask=ask, emit=events.append, in_scope=lambda: True, sleep=lambda _: None,
        goal="把视频调到二倍速", text_mode=False, read_playback=read_playback,
        device_time=clock, read_secperf_log=lambda: "",
    )
    assert activity == [
        "prepare:打开芒果TV", "打开芒果TV", "probe", "prepare:二倍速", "clock", "二倍速", "clock", "probe", "probe",
    ]
    assert [state["before"]["mango_playback"]["speed"] for state in states] == [1.0, 1.0]
    assert states[0]["after"]["mango_playback"] == {"status": "error", "speed": None}
    assert states[1]["after"]["mango_playback"]["speed"] == 2.0
    assert events[-1]["outcome"] == "succeeded"


def test_goal_seeks_unique_art_text_and_stops_after_verified_target(tmp_path):
    goal = "寻找并点击与普通文字内容不一样的艺术字"
    duplicate = {**click("封面上的电影"), "goalRole": "target", "plainTextDuplicate": True}
    target = {
        **click("星光画册"), "targetKind": "position", "utterance": "点击上方的艺术字",
        "goalRole": "target", "plainTextDuplicate": False,
    }

    def verify(context, frames):
        assert context["goal"] == goal
        if context["goalRole"] == "explore":
            # Finding art or showing a new module does not verify a target click.
            return {**verdict(change="page" if frames[0] == "home" else "content"), "goalReached": True}
        assert [step["utterance"] for step in context["goalHistory"]] == ["点击综艺", "向上滑"]
        assert frames == ["more", "art-result"]
        return {**verdict(change="page"), "goalReached": True}

    commands, discoveries, events = run_workflow(
        tmp_path,
        {
            ("outside", "打开芒果TV"): "home",
            ("home", "点击综艺"): "module",
            ("module", "向上滑"): "more",
            ("more", "点击上方的艺术字"): "art-result",
        },
        {
            "home": scene("首页", "推荐", duplicate, {**click("综艺"), "goalRole": "explore"}),
            "module": scene("综艺页", "列表顶部", {**scroll("综艺列表"), "goalRole": "explore"}),
            "more": scene("综艺页", "列表下方", {**scroll("综艺列表"), "goalRole": "explore"}, target),
        },
        verify, follow_subpages=True, goal=goal,
    )

    assert commands == ["打开芒果TV", "点击综艺", "向上滑", "点击上方的艺术字"]
    assert discoveries == ["home", "module", "more"]
    assert events[-1]["outcome"] == "succeeded"
    assert "已达成任务目标" in events[-1]["reason"]


def test_goal_queue_exhaustion_does_not_claim_success(tmp_path):
    candidates = scene("首页", "推荐", {**click("电影"), "goalRole": "target", "plainTextDuplicate": True})
    commands, _, events = run_workflow(
        tmp_path, {("outside", "打开芒果TV"): "home"}, {"home": candidates},
        lambda _context, _frames: pytest.fail("No eligible candidate"),
        goal="点击艺术字",
    )

    assert commands == ["打开芒果TV"]
    assert events[-1]["outcome"] == "interrupted"
