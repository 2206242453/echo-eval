import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from echo_eval.cases.excel_cases import CaseStep, EvalCase
from echo_eval.config import load_config
from echo_eval.device.adb import AdbTimeoutError
from echo_eval.device.playback_speed import (
    MANGO_PACKAGE, is_playback_speed_step, parse_mango_playback, read_mango_playback,
)
from echo_eval.judge import gui_poll, service
from echo_eval.runner import excel_runner


def session(speed, *, package=MANGO_PACKAGE, state="PLAYING(3)", active="true"):
    return (
        f"    ownerPid=100, ownerUid=10042\n    package={package}\n    active={active}\n"
        f"    state=PlaybackState {{state={state}, position=12001, buffered position=44000, "
        f"speed={speed}, updated=34010, actions=16, custom actions=[{{title=测试}}]}}\n"
    )


def test_only_one_playing_mango_session_supplies_evidence():
    dump = (session(3, package="com.mgtv.auto.other") + session(1, active="false")
            + session(1.25, state="3") + session(2, state="PAUSED(2)") + session(1, package="music"))
    assert parse_mango_playback(dump.replace("\n", "\r\n")) == {
        "package": MANGO_PACKAGE, "status": "playing", "speed": 1.25,
        "position_ms": 12001, "updated_ms": 34010,
    }
    sample = parse_mango_playback(session(0.5, package="tv.custom"), "tv.custom")
    assert sample["speed"] == 0.5


@pytest.mark.parametrize("dump,status", [
    ("Permission Denial", "unavailable"),
    ("package=com.mgtv.auto\nactive=true\nstate=null\n" + session(2, package="music"), "unavailable"),
    (session(1.5, package="com.mgtv.auto.other"), "other_app"),
    (session(2, active="false"), "inactive"),
    (session(1, state="2"), "inactive"),
    (session(1, state="BUFFERING(6)"), "inactive"),
    (session(1) + session(2), "ambiguous"),
    (session("NaN"), "unavailable"),
    (session("inf"), "unavailable"),
    (session(-2), "unavailable"),
    (session(0), "unavailable"),
    (session(2).replace("speed=2,", ""), "unavailable"),
])
def test_unusable_state_never_defaults_to_normal(dump, status):
    assert parse_mango_playback(dump) == {"package": MANGO_PACKAGE, "status": status, "speed": None}


def test_speed_hint_uses_the_expected_result_too():
    assert is_playback_speed_step("给我用一点五倍速播放")
    assert is_playback_speed_step("放慢点", "当前视频倍率为0.5×")
    assert is_playback_speed_step("恢复速度")
    assert is_playback_speed_step("２倍")
    assert not is_playback_speed_step("音量提高20%", "音量从90%按1.2倍计算为108%")
    assert not is_playback_speed_step("下一集", "切换到下一集")


def test_timeout_is_unknown_and_does_not_abort_the_run():
    adb = Mock(serial="test:5555")
    adb.run.side_effect = AdbTimeoutError("timed out")
    assert read_mango_playback(adb) == {"package": MANGO_PACKAGE, "status": "error", "speed": None}
    adb.run.assert_called_once_with(
        ["-s", "test:5555", "shell", "dumpsys media_session"], timeout=2.0, text=False,
    )


@pytest.fixture(params=[True, False], ids=["text", "voice"])
def player_capture(tmp_path, monkeypatch, request):
    config_path = tmp_path / "device.yaml"
    config_path.write_text("adb:\n  host: test-device\n", encoding="utf-8")
    cfg = load_config(config_path)
    cfg.capture.local_dir = str(tmp_path / "captures")
    cfg.run.use_text_interface = request.param
    cfg.run.skip_launch_ads = cfg.run.wake_enabled = cfg.run.return_home_after_case = False
    cfg.asr.enabled = cfg.mos.enabled = cfg.latency.enabled = cfg.tts.prefer_library = False
    adb = Mock(serial="test:5555")
    adb.device_state.return_value = SimpleNamespace(ok=True)
    adb.read_secperf_logcat.return_value = adb.read_secperf_log.return_value = adb.read_voice_timing_log.return_value = ""
    events = []

    def record(path, **kwargs):
        path.touch()
        return object(), object()

    adb.device_system_time.side_effect = lambda: events.append("clock") or datetime.now(timezone.utc)
    adb.send_sec_control_text.side_effect = events.append
    stream = Mock(raw=tmp_path / "voice.log")
    stream.raw.touch()
    stream.__enter__ = Mock(return_value=stream)
    stream.__exit__ = Mock()
    monkeypatch.setattr(excel_runner, "SecPerfTimingStream", Mock(return_value=stream))
    monkeypatch.setattr(excel_runner, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(excel_runner, "read_system_snapshot", lambda _: {"screen_brightness": {"value": 100}})
    monkeypatch.setattr(excel_runner, "prepare_case_precondition", Mock(return_value={}))
    monkeypatch.setattr(excel_runner, "start_scrcpy_record", record)
    monkeypatch.setattr(excel_runner, "wait_scrcpy_started", Mock())
    monkeypatch.setattr(excel_runner, "wait_scrcpy_record", Mock(return_value={"stop_requested": True}))
    monkeypatch.setattr(excel_runner, "probe_has_audio", Mock(return_value=True))
    monkeypatch.setattr(excel_runner, "update_case", Mock())
    monkeypatch.setattr(excel_runner.time, "sleep", Mock())
    monkeypatch.setattr(excel_runner, "synthesize_with_library", lambda text, *a, **kw: SimpleNamespace(
        path=text, duration_sec=1, backend="test",
    ))
    monkeypatch.setattr(excel_runner, "play_audio_file", lambda path, **kw: events.append(path))
    return cfg, adb, events


def test_speed_evidence_reaches_only_the_matching_step_and_vl_prompt(player_capture, monkeypatch):
    cfg, adb, events = player_capture
    speeds = iter([1, 1.5])

    def sample(*args, **kwargs):
        speed = next(speeds)
        events.append(speed)
        return SimpleNamespace(stdout=session(speed).encode())

    adb.run.side_effect = sample

    case = EvalCase(
        "SYS2-064", "芒果倍速", object_name="系统操控",
        steps=[CaseStep("打开芒果TV"), CaseStep("打开全屏"), CaseStep("给我快一点"), CaseStep("返回")],
        expected="芒果TV进入前台\n进入全屏\n视频倍率为1.5×\n回到上一级",
    )
    cap = excel_runner.capture_one_case(case, cfg, extract_frames_flag=False)
    assert events[events.index(1):events.index(1.5) + 1] == [1, "clock", "给我快一点", "clock", 1.5]
    steps = json.loads((cap.run_dir / "timeline.json").read_text(encoding="utf-8"))["steps"]
    for step in (steps[0], steps[1], steps[3]):
        assert all("mango_playback" not in value for value in step["device_state"].values())
    state = steps[2]["device_state"]
    assert state["before"]["mango_playback"]["speed"] == 1
    assert state["after"]["mango_playback"]["speed"] == 1.5
    assert state["after"]["screen_brightness"]["value"] == 100

    prompt, sent = _judge_prompt(cap, cfg, monkeypatch)
    assert "截图无法确认倍率时" in prompt and "以截图为准" in prompt
    assert sent["steps"][2]["device_state"] == state
    assert "custom actions" not in prompt


def _judge_prompt(cap, cfg, monkeypatch):
    frames = cap.run_dir / "frames"
    frames.mkdir(exist_ok=True)
    (frames / "frame_001.jpg").write_bytes(b"player")
    model = Mock(return_value=json.dumps([
        *({"expectation": expected, "result": "success"} for expected in cap.case.exceptions()),
        {"final_result": "整体", "result": "success"},
    ]))
    monkeypatch.setattr(gui_poll, "chat_vision", model)
    monkeypatch.setattr(service, "load_vl_eval_config", Mock(return_value={"model_id": "test"}))
    excel_runner.judge_one_capture(cap, cfg, judge_backend="vl")
    prompt = model.call_args.args[1][0]["content"][0]["text"]
    sent = json.loads(prompt.split("用例上下文和设备实测值（JSON）：\n", 1)[1].split("\n期望内容", 1)[0])
    return prompt, sent


def test_video_evidence_is_isolated_to_its_step_and_sent_with_the_existing_frames(player_capture, monkeypatch):
    cfg, adb, events = player_capture
    titles = iter(["上一个节目", "所选节目"])

    def sample(*args, **kwargs):
        title = next(titles)
        events.append(title)
        dump = session(1) + f"metadata: size=3, description={title}, 第四集, null\n"
        dump += session(1, package="other.app") + "metadata: size=2, description=后台节目, null, null\n"
        return SimpleNamespace(stdout=dump.encode())

    adb.run.side_effect = sample
    case = EvalCase(
        "VIDEO-1", "播放推荐内容", object_name="芒果TV", precondition_steps=["打开芒果TV"],
        steps=[CaseStep("点击推荐"), CaseStep("点击第一行第三个"), CaseStep("返回")],
        expected="出现推荐列表\n开始播放所选视频\n回到上一级",
    )
    cap = excel_runner.capture_one_case(case, cfg, extract_frames_flag=False)
    assert events[events.index("上一个节目"):events.index("所选节目")+1] == [
        "上一个节目", "clock", "点击第一行第三个", "clock", "所选节目",
    ]
    prompt, sent = _judge_prompt(cap, cfg, monkeypatch)
    assert "视频播放核对规则" in prompt and "后台节目" not in prompt
    assert "custom actions" not in prompt
    before, current, after = sent["steps"]
    assert "media_session" not in json.dumps([before, after])
    assert current["device_state"]["before"]["media_session"]["title"] == "上一个节目"
    assert current["device_state"]["after"]["media_session"]["title"] == "所选节目"
    assert current["device_state"]["after"]["media_session"]["subtitle"] == "第四集"


def test_video_session_timeout_keeps_screenshot_judgment(player_capture, monkeypatch):
    cfg, adb, _ = player_capture
    adb.run.side_effect = AdbTimeoutError("private error")
    case = EvalCase("VIDEO-2", "视频", object_name="爱奇艺", steps=[CaseStep("点击播放")], expected="播放影片")
    cap = excel_runner.capture_one_case(case, cfg, extract_frames_flag=False)
    prompt, sent = _judge_prompt(cap, cfg, monkeypatch)
    assert "private error" not in prompt and "回到截图判断" in prompt
    assert sent["steps"][0]["device_state"]["after"]["media_session"]["status"] == "error"
