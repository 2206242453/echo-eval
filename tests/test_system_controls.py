import json
from unittest.mock import Mock

from echo_eval.device.adb import AdbError
from echo_eval.device.launch_ads import find_skip_button, launch_package_from_utterance
from echo_eval.device.system_controls import MediaVolume, read_media_volume, read_system_snapshot, set_system_volume
from echo_eval.precondition import deterministic


def test_precondition_volume_uses_device_range(monkeypatch):
    adb = Mock()
    monkeypatch.setattr(deterministic, "read_media_volume", Mock(return_value=MediaVolume(4, 0, 25)))
    setter = Mock(return_value="set 13")
    monkeypatch.setattr(deterministic, "set_media_volume", setter)

    plan = deterministic.plan_deterministic_step("音量调到５０％", packages={})
    assert plan is not None and plan.setting is not None
    assert plan.setting.apply(adb) == ["set 13"]
    setter.assert_called_once_with(adb, 13)


def test_precondition_unmute_keeps_current_nonzero_index(monkeypatch):
    monkeypatch.setattr(deterministic, "read_media_volume", Mock(return_value=MediaVolume(7, 0, 15, False)))
    setter = Mock()
    monkeypatch.setattr(deterministic, "set_media_volume", setter)
    assert deterministic.SystemSetting("mute", False).apply(Mock()) == []
    setter.assert_not_called()


def test_system_snapshot_keeps_available_evidence_when_other_read_fails():
    adb = Mock()
    volume = Mock(stdout="[v] volume is 10 in range [0..25]\n", stderr="")
    audio = Mock(stdout="- STREAM_SYSTEM:\n  Muted: true\n- STREAM_MUSIC:\n  Muted: false\n", stderr="")
    adb.shell.side_effect = [audio, volume, volume, AdbError("brightness unavailable")]
    state = read_system_snapshot(adb)
    assert state["screen_brightness"] is None
    assert state["media_volume"]["index"] == 10
    assert state["media_volume"]["percent"] == 40.0
    assert state["media_volume"]["muted"] is False
    assert state["system_volume"]["muted"] is True

    brightness = Mock(stdout="128\n", stderr="")
    adb.shell.side_effect = [AdbError("volume unavailable")] * 5 + [brightness]
    assert read_system_snapshot(adb) == {
        "system_volume": None,
        "media_volume": None,
        "other_audio_streams": {},
        "screen_brightness": {"value": 128, "minimum": 0, "maximum": 255, "percent": 50.2},
    }


def test_launch_ad_requires_an_exact_open_command_and_a_unique_clickable_skip():
    packages = {"爱奇艺": "com.example.video"}
    assert launch_package_from_utterance("打开爱奇艺。", packages) == "com.example.video"
    assert launch_package_from_utterance("打开爱奇艺里的设置", packages) == ""
    button = '<node package="com.example.video" text="跳过 3s" clickable="true" bounds="[840,20][960,80]" />'
    container = '<node package="com.example.video" bounds="[0,0][1000,620]">{}</node>'
    xml = "<hierarchy>" + container.format(button) + "</hierarchy>"
    assert find_skip_button(xml, "com.example.video") == (900, 50)
    assert find_skip_button(xml, "com.other.app") is None
    assert find_skip_button(xml.replace("跳过 3s", "跳过片头片尾"), "com.example.video") is None


def test_launch_ad_matches_bottom_right_and_ignores_ambiguous_corners():
    package = "com.example.video"
    top_right = '<node package="com.example.video" text="跳过" clickable="true" bounds="[840,20][960,80]" />'
    bottom_right = '<node package="com.example.video" content-desc="跳过广告" clickable="true" bounds="[840,540][960,600]" />'
    mid_right = '<node package="com.example.video" text="跳过" clickable="true" bounds="[840,280][960,340]" />'
    window = '<hierarchy><node package="com.example.video" bounds="[0,0][1000,620]">{}</node></hierarchy>'

    assert find_skip_button(window.format(bottom_right), package) == (900, 570)
    assert find_skip_button(window.format(mid_right), package) is None
    assert find_skip_button(window.format(top_right + bottom_right), package) is None


def test_readback_includes_media_stream_range_and_mute_status():
    audio = """
    - STREAM_MUSIC:
      Muted: true
      Current: 2 (speaker): 8
    - STREAM_ALARM:
      Muted: false
      Current: 2 (speaker): 6
    """
    adb = Mock()
    adb.shell.side_effect = [
        Mock(stdout="[v] volume is 0 in range [0..25]\n", stderr=""),
        Mock(stdout=audio, stderr=""),
    ]
    state = read_media_volume(adb, include_streams=True)
    assert (state.index, state.minimum, state.maximum, state.muted) == (0, 0, 25, True)
    assert state.other_streams == {"STREAM_ALARM": "2 (speaker): 6 muted=false"}


def test_set_system_volume_checks_the_system_stream_readback():
    adb = Mock()
    adb.shell.side_effect = [
        Mock(stdout="", stderr=""),
        Mock(stdout="[v] volume is 2 in range [0..7]", stderr=""),
        Mock(stdout="", stderr=""),
        Mock(stdout="[v] volume is 0 in range [0..7]", stderr=""),
    ]
    assert set_system_volume(adb, 0) == "media volume --stream 1 --set 0"
    assert [call.args[0] for call in adb.shell.call_args_list] == [
        "cmd media_session volume --stream 1 --set 0",
        "cmd media_session volume --stream 1 --get",
        "media volume --stream 1 --set 0",
        "cmd media_session volume --stream 1 --get",
    ]


def test_system_case_sends_context_readbacks_and_frames_to_model(tmp_path, monkeypatch):
    from echo_eval.cases.excel_cases import EvalCase
    from echo_eval.config import load_config
    from echo_eval.judge import gui_poll, service
    from echo_eval.runner import excel_runner

    cfg_file = tmp_path / "device.yaml"
    cfg_file.write_text("adb:\n  host: test-device\n", encoding="utf-8")
    cfg = load_config(cfg_file)
    cfg.asr.enabled = cfg.latency.enabled = cfg.mos.enabled = False
    case = EvalCase(
        "SYS2-038", "调整亮度", object_name="系统操控",
        expected="亮度到 50%\n亮度相对降低 20%", precondition_steps=["亮度设为 25%", "音量设为 50%"],
    )
    media_volume = {"index": 8, "minimum": 0, "maximum": 16, "muted": False}
    steps = [
        {
            "index": index,
            "round_index": index,
            "text": utterance,
            "expected": expected,
            "device_state": {
                "before": {"media_volume": media_volume, "screen_brightness": {"value": before}},
                "after": {"media_volume": media_volume, "screen_brightness": {"value": after}},
            },
        }
        for index, (utterance, expected, before, after) in enumerate([
            ("屏幕往上调到一半", "亮度到 50%", 64, 128),
            ("在这基础上调暗两成", "亮度相对降低 20%", 128, 102),
        ], 1)
    ]
    frames = tmp_path / "frames"
    frames.mkdir()
    (frames / "frame_001.jpg").write_bytes(b"first frame")
    (frames / "frame_002.jpg").write_bytes(b"second frame")
    capture = excel_runner._DeviceCapture(
        case, 1, 1, tmp_path, tmp_path / "capture.mp4",
        {"steps": steps}, [], {}, False,
    )
    model = Mock(return_value=json.dumps([
        *({"expectation": expected, "result": "failed"} for expected in case.exceptions()),
        {"final_result": "整体", "result": "failed"},
    ]))
    monkeypatch.setattr(gui_poll, "chat_vision", model)
    monkeypatch.setattr(service, "load_vl_eval_config", Mock(return_value={"model_id": "test"}))
    monkeypatch.setattr(excel_runner, "update_case", Mock())

    assert excel_runner.judge_one_capture(capture, cfg, judge_backend="vl").passed is False
    model.assert_called_once()
    content = model.call_args.args[1][0]["content"]
    assert [item["type"] for item in content] == ["text", "image_url", "image_url"]
    prompt = content[0]["text"]
    assert "截图足以确认成功或失败时，以截图为准" in prompt
    assert "仅当截图缺失或无法判断某项预期时，才用对应轮次的设备前后读数" in prompt
    sent = json.loads(prompt.split("用例上下文和设备实测值（JSON）：\n", 1)[1].split("\n期望内容", 1)[0])
    assert sent["precondition_steps"] == case.precondition_steps
    assert [step["utterance"] for step in sent["steps"]] == [row["text"] for row in steps]
    assert [step["expected"] for step in sent["steps"]] == case.exceptions()
    assert [step["device_state"] for step in sent["steps"]] == [row["device_state"] for row in steps]
    assert sent == json.loads((tmp_path / "evaluation.json").read_text(encoding="utf-8"))["case_context"]
