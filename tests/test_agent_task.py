import io
import json
import sys
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock

import pytest

from echo_eval import cloud_model_relay
from echo_eval.device.playback_speed import PLAYBACK_SPEED_GUIDE
from echo_eval.runner import agent_task
from echo_eval.runner.agent_coverage import DISCOVER_PROMPT, READY_PROMPT
from echo_eval.runner.agent_task import AgentTaskError, run_task


def run_scripted_task(run_dir, answer):
    events = []
    utterances = []
    captures = []

    def capture(path: Path) -> None:
        captures.append(path.name)
        path.write_text(path.name, encoding="utf-8")

    run_task(
        "在芒果TV打开历史记录", run_dir, capture=capture, send_text=utterances.append,
        ask=answer, emit=events.append, sleep=lambda _: None,
    )
    return events, utterances, captures


def test_four_unmet_checks_interrupt_without_resending(tmp_path):
    planning_images = []

    def answer(prompt, context, images):
        if prompt.startswith("[S50_TASK_PLAN]"):
            planning_images.append(images[0].name)
            return {"action": "act", "utterance": "点击历史记录", "expected": "历史记录列表显示"}
        assert context["task"] == "在芒果TV打开历史记录"
        assert context["expected"] == "历史记录列表显示"
        assert images[0].name == "initial.png"
        assert images[1].is_file()
        return {"achieved": False, "reason": "画面仍停留在我的页面"}

    events, utterances, captures = run_scripted_task(tmp_path, answer)
    assert utterances == ["点击历史记录"]
    assert planning_images == ["initial.png"]
    assert captures == ["initial.png"] + [f"step-01-attempt-0{i}.png" for i in range(1, 5)]
    checks = [event for event in events if event["type"] == "verification"]
    assert [event["attempt"] for event in checks] == [1, 2, 3, 4]
    assert {event["outcome"] for event in checks} == {"failed"}
    assert events[-1]["outcome"] == "interrupted"
    assert all(event["elapsedMs"] >= 0 for event in checks)


def test_success_on_fourth_image_allows_replanning_from_that_image(tmp_path):
    tasks = iter((
        {"action": "act", "utterance": "点击我的", "expected": "我的标签被选中"},
        {"action": "act", "utterance": "点击历史记录", "expected": "历史记录列表显示"},
        {"action": "finish", "reason": "已打开历史记录"},
    ))
    planning_images = []

    def answer(prompt, context, images):
        if prompt.startswith("[S50_TASK_PLAN]"):
            planning_images.append(images[0].name)
            return next(tasks)
        if prompt.startswith("[S50_TASK_VERIFY]"):
            assert len(context["completedSteps"]) == 2
            assert [path.name for path in images] == ["initial.png", "step-02-attempt-01.png"]
            return {"achieved": True, "reason": "芒果TV历史记录列表显示"}
        passed = context["utterance"] == "点击历史记录" or context["attempt"] == 4
        return {"achieved": passed, "reason": "对照最新截图验证步骤"}

    events, utterances, _ = run_scripted_task(tmp_path, answer)
    assert utterances == ["点击我的", "点击历史记录"]
    assert planning_images == ["initial.png", "step-01-attempt-04.png", "step-02-attempt-01.png"]
    assert events[-1]["outcome"] == "succeeded"


def test_invalid_verification_is_an_error_rather_than_a_failed_check(tmp_path):
    def answer(prompt, _context, _images):
        if prompt.startswith("[S50_TASK_PLAN]"):
            return {"action": "act", "utterance": "点击我的", "expected": "我的标签被选中"}
        return {"achieved": "false", "reason": "模型错误地返回了字符串"}

    with pytest.raises(AgentTaskError, match="achieved 必须为布尔值"):
        run_scripted_task(tmp_path, answer)


def test_final_goal_is_verified_independently(tmp_path):
    def answer(prompt, context, images):
        if prompt.startswith("[S50_TASK_PLAN]"):
            return {"action": "finish", "reason": "疑似已经到达"}
        assert prompt.startswith("[S50_TASK_VERIFY]")
        assert context["task"] == "在芒果TV打开历史记录"
        assert len(images) == 1
        return {"achieved": False, "reason": "停留在热播页"}

    events, utterances, _ = run_scripted_task(tmp_path, answer)
    assert utterances == []
    assert events[-1]["outcome"] == "interrupted"
    assert "最终目标" in events[-1]["reason"]


def test_video_title_is_used_for_verification_without_new_commands_or_planning_data(tmp_path):
    readings = Mock(side_effect=[{"status": "unavailable"}, {"status": "playing", "title": "节目甲"}])
    plans = iter([{"action": "act", "utterance": "点击第一个视频", "expected": "开始播放"}, {"action": "finish"}])
    commands, checks = [], []

    def ask(prompt, context, _images):
        if prompt == agent_task.PLAN_PROMPT:
            assert "media_session" not in json.dumps(context)
            return next(plans)
        assert "视频播放核对规则" in prompt and PLAYBACK_SPEED_GUIDE not in prompt
        checked = context["completedSteps"][-1] if "completedSteps" in context else context
        checks.append(checked["device_state"]["after"]["media_session"]["title"])
        return {"achieved": True, "reason": "目标视频正在播放"}

    run_task(
        "播放第一个视频", tmp_path, capture=lambda path: path.touch(), send_text=commands.append,
        ask=ask, emit=lambda _: None, read_video=readings, sleep=lambda _: None,
    )
    assert commands == ["点击第一个视频"]
    assert checks == ["节目甲", "节目甲"]
    assert readings.call_count == 2


def test_free_task_attaches_mango_evidence_to_speed_step_and_final_check_only(tmp_path):
    readings = Mock(side_effect=[{"status": "playing", "speed": speed} for speed in (1.0, 1.5)])
    events = []
    plans = iter([
        {"action": "act", "utterance": "播放", "expected": "开始播放"},
        {"action": "act", "utterance": "倍速调到一点五", "expected": "以1.5倍速播放"},
        {"action": "finish"},
    ])

    def ask(prompt, context, _images):
        if prompt == agent_task.PLAN_PROMPT:
            return next(plans)
        if context.get("utterance") == "播放":
            assert "device_state" not in context
            assert PLAYBACK_SPEED_GUIDE not in prompt
        else:
            assert PLAYBACK_SPEED_GUIDE in prompt
            if "completedSteps" in context:
                context = context["completedSteps"][-1]
            assert context["device_state"]["before"]["mango_playback"]["speed"] == 1.0
            assert context["device_state"]["after"]["mango_playback"]["speed"] == 1.5
        return {"achieved": True, "reason": "符合预期"}

    run_task(
        "在芒果TV播放视频并调为1.5倍速", tmp_path, capture=lambda path: path.touch(), send_text=lambda _: None,
        ask=ask, emit=events.append, read_playback=readings, sleep=lambda _: None,
    )
    assert events[-1]["outcome"] == "succeeded"
    assert readings.call_count == 2


def test_manual_stop_during_planning_prevents_dispatch(tmp_path):
    def answer(_prompt, _context, _images):
        (tmp_path / "stop.requested").touch()
        return {"action": "act", "utterance": "点击我的", "expected": "我的标签被选中"}

    events, utterances, _ = run_scripted_task(tmp_path, answer)
    assert utterances == []
    assert events[-1]["outcome"] == "cancelled"


def worker_input(monkeypatch, args, payload=None):
    monkeypatch.setattr(sys, "argv", ["agent_task", *args])
    output = io.BytesIO()
    monkeypatch.setattr(agent_task, "sys", SimpleNamespace(
        stdin=SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode("utf-8"))),
        stdout=SimpleNamespace(buffer=output),
        stderr=io.StringIO(),
    ))
    return output


def test_listing_apps_does_not_require_s50_or_model(monkeypatch):
    output = worker_input(monkeypatch, ["--list-apps"])
    monkeypatch.setattr(agent_task, "configured_agent_apps", lambda: ["爱奇艺", "芒果TV"])
    load_model = Mock()
    monkeypatch.setattr(agent_task, "load_vl_eval_config", load_model)

    assert agent_task.main() == 0
    assert json.loads(output.getvalue()) == ["爱奇艺", "芒果TV"]
    load_model.assert_not_called()


def test_worker_wires_scope_and_device_to_coverage(tmp_path, monkeypatch):
    output = worker_input(monkeypatch, ["--run-dir", str(tmp_path)], {"scope": "app", "app": "芒果TV"})
    adb = Mock()
    adb.serial = "test-s50"
    adb.device_state.return_value = SimpleNamespace(ok=True)
    config = SimpleNamespace(resolved_serial="test-s50", adb_path="", connect_timeout_sec=5)
    monkeypatch.setattr(agent_task, "load_config", lambda _path: SimpleNamespace(adb=config))
    monkeypatch.setattr(agent_task, "load_vl_eval_config", lambda: {})
    monkeypatch.setattr(agent_task, "AdbClient", Mock(return_value=adb))
    resolve = Mock(return_value=SimpleNamespace(name="芒果TV", entry_utterance="打开芒果TV", package="com.mgtv.auto"))
    monkeypatch.setattr(agent_task, "resolve_agent_scope", resolve)
    foreground = Mock(side_effect=["com.mgtv.auto", "com.mgtv.auto", "com.other", "com.other"])
    monkeypatch.setattr(agent_task, "foreground_package", foreground)
    playback = Mock(return_value={"status": "playing", "speed": 1.5})
    monkeypatch.setattr(agent_task, "read_mango_playback", playback)

    def run_coverage(name, entry, directory, **callbacks):
        assert (name, entry, directory) == ("芒果TV", "打开芒果TV", tmp_path)
        assert callbacks["follow_subpages"]
        assert callbacks["device_time"] is adb.device_system_time
        assert callbacks["read_secperf_log"] is adb.read_secperf_log
        callbacks["send_text"](entry)
        assert callbacks["in_scope"]()
        assert callbacks["read_playback"]()["speed"] == 1.5
        assert not callbacks["in_scope"]()
        assert callbacks["read_playback"]() is None
        playback.assert_called_once_with(adb, "com.mgtv.auto")
        callbacks["emit"]({"type": "result", "outcome": "succeeded"})

    monkeypatch.setattr(agent_task, "run_coverage", run_coverage)
    assert agent_task.main() == 0
    resolve.assert_called_once_with(adb, {"scope": "app", "app": "芒果TV"})
    adb.send_sec_control_text.assert_called_once_with("打开芒果TV")
    assert json.loads(output.getvalue())["outcome"] == "succeeded"


def test_coverage_error_is_persisted_as_worker_result(tmp_path, monkeypatch):
    output = worker_input(monkeypatch, ["--run-dir", str(tmp_path)], {"scope": "home"})
    adb = Mock()
    adb.device_state.return_value = SimpleNamespace(ok=True)
    monkeypatch.setattr(agent_task, "load_config", lambda _path: SimpleNamespace(
        adb=SimpleNamespace(resolved_serial="test-s50", adb_path=""),
    ))
    monkeypatch.setattr(agent_task, "load_vl_eval_config", lambda: {})
    monkeypatch.setattr(agent_task, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(agent_task, "resolve_agent_scope", Mock(return_value=SimpleNamespace(
        name="S50 首页", entry_utterance="回到桌面", package="com.example.launcher",
    )))
    monkeypatch.setattr(agent_task, "run_coverage", Mock(side_effect=agent_task.CoverageError("候选列表格式无效")))

    assert agent_task.main() == 1
    result = json.loads(output.getvalue())
    assert result["outcome"] == "error"
    assert result["reason"] == "候选列表格式无效"


def test_discovery_uses_doubao_direct_output_without_modifying_other_requests(monkeypatch):
    emit = Mock()
    chat = Mock(return_value='{"candidates":[]}')
    monkeypatch.setattr(agent_task, "chat_vision", chat)
    config = {"model_id": "doubao-seed-2.1-pro", "extra_body": {"other": True}}

    assert agent_task._ask_vision(config, DISCOVER_PROMPT, {}, [], emit=emit) == {"candidates": []}
    assert chat.call_args.args[0]["extra_body"] == {"other": True, "thinking": {"type": "disabled"}}
    assert config["extra_body"] == {"other": True}
    assert [(event.args[0]["stage"], event.args[0]["state"]) for event in emit.call_args_list] == [
        ("discovery", "started"), ("discovery", "finished"),
    ]

    agent_task._ask_vision(config, READY_PROMPT, {}, [], emit=emit)
    assert chat.call_args.args[0] is config
    explicit = {"model_id": config["model_id"], "extra_body": {"thinking": {"type": "enabled"}}}
    agent_task._ask_vision(explicit, DISCOVER_PROMPT, {}, [], emit=emit)
    assert chat.call_args.args[0] is explicit


def test_model_timeout_is_reported_with_stage_without_remote_error_body(monkeypatch):
    emit = Mock()

    def fail(*_args, **_kwargs):
        raise agent_task.JudgeClientError("private provider response") from TimeoutError("private URL")

    monkeypatch.setattr(agent_task, "chat_vision", fail)
    with pytest.raises(agent_task.AgentTaskError, match="识别页面控件失败：模型请求超时") as error:
        agent_task._ask_vision({}, DISCOVER_PROMPT, {}, [], emit=emit)

    assert "private" not in str(error.value)
    assert emit.call_args.args[0]["stage"] == "discovery"
    assert emit.call_args.args[0]["state"] == "failed"
    assert emit.call_args.args[0]["reason"] == "模型请求超时"


@pytest.mark.parametrize("is_agent_task", [True, False])
def test_cloud_relay_uses_stage_options_only_for_validated_agent_tasks(monkeypatch, capsys, is_agent_task):
    messages = [{"role": "system", "content": DISCOVER_PROMPT}, {"role": "user", "content": "页面截图"}]
    request = {"messages": messages, "agentTask": is_agent_task, "extra_body": {"thinking": {"type": "enabled"}}}
    config = {"model_id": "doubao-seed-2.1-pro"}
    chat = Mock(return_value='{"candidates":[]}')
    monkeypatch.setattr(cloud_model_relay, "sys", SimpleNamespace(stdin=io.StringIO(json.dumps(request))))
    monkeypatch.setattr(cloud_model_relay, "load_vl_eval_config", lambda: config)
    monkeypatch.setattr(cloud_model_relay, "chat_vision", chat)

    cloud_model_relay.main()

    if is_agent_task:
        chat.assert_called_once_with(
            {**config, "extra_body": {"thinking": {"type": "disabled"}}},
            messages, timeout_sec=90, max_tokens=4096,
        )
    else:
        chat.assert_called_once_with(config, messages, timeout_sec=90)
    assert json.loads(capsys.readouterr().out)["choices"][0]["message"]["content"] == '{"candidates":[]}'


def test_cloud_worker_writes_model_events_to_the_job_events_file(tmp_path, monkeypatch):
    input_file = tmp_path / "task-input.json"
    events_file = tmp_path / "events.jsonl"
    config_file = tmp_path / "agent-device.json"
    payload = {"scope": "app", "app": "芒果TV"}
    input_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    output = worker_input(monkeypatch, [
        "--run-dir", str(tmp_path), "--input-file", str(input_file), "--events-file", str(events_file),
        "--config", str(config_file),
    ])
    adb = Mock()
    adb.device_state.return_value = SimpleNamespace(ok=True)
    load_config = Mock(return_value=SimpleNamespace(adb=SimpleNamespace(resolved_serial="test-s50", adb_path="")))
    monkeypatch.setattr(agent_task, "load_config", load_config)
    monkeypatch.setattr(agent_task, "load_vl_eval_config", lambda: {})
    monkeypatch.setattr(agent_task, "AdbClient", Mock(return_value=adb))
    scope = SimpleNamespace(name="芒果TV", entry_utterance="打开芒果TV", package="com.mgtv.auto")
    resolve = Mock(return_value=scope)
    monkeypatch.setattr(agent_task, "resolve_agent_scope", resolve)
    monkeypatch.setattr(agent_task, "chat_vision", Mock(return_value='{"candidates":[]}'))

    def run_coverage(_name, _utterance, _directory, **callbacks):
        assert callbacks["ask"](DISCOVER_PROMPT, {"step": 1}, []) == {"candidates": []}
        callbacks["emit"]({"type": "result", "outcome": "succeeded"})

    monkeypatch.setattr(agent_task, "run_coverage", run_coverage)

    assert agent_task.main() == 0
    load_config.assert_called_once_with(config_file)
    resolve.assert_called_once_with(adb, payload)
    assert not output.getvalue()
    started, finished, result = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines()]
    assert (started["type"], started["stage"], started["state"], started["step"]) == ("model", "discovery", "started", 1)
    assert (finished["state"], finished["step"]) == ("finished", 1)
    assert result == {"type": "result", "outcome": "succeeded"}


def test_voice_worker_synthesizes_and_plays_without_broadcast(tmp_path, monkeypatch):
    output = worker_input(monkeypatch, ["--run-dir", str(tmp_path)], {
        "scope": "app", "app": "芒果TV", "useTextInterface": False, "goal": " 点击艺术字 ",
    })
    adb = Mock()
    adb.device_state.return_value = SimpleNamespace(ok=True)
    config = SimpleNamespace(
        adb=SimpleNamespace(resolved_serial="test-s50", adb_path=""),
        capture=SimpleNamespace(ffmpeg_path="test-ffmpeg"),
        run=SimpleNamespace(wake_enabled=True, wake_wait_sec=2),
        tts=SimpleNamespace(
            backend="edge", voice="zh-CN-XiaoxiaoNeural", rate=0, fallback_sapi=True,
            prefer_library=True, library_dir="test-library",
        ),
    )
    monkeypatch.setattr(agent_task, "load_config", lambda _path: config)
    monkeypatch.setattr(agent_task, "load_vl_eval_config", lambda: {})
    monkeypatch.setattr(agent_task, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(agent_task, "resolve_agent_scope", Mock(return_value=SimpleNamespace(
        name="芒果TV", entry_utterance="打开芒果TV", package="com.mgtv.auto",
    )))
    wake_ready = Mock()
    monkeypatch.setattr(agent_task, "require_wake_audio", wake_ready)
    effects = []
    audio_files = []

    def synthesize(utterance, output_path, **kwargs):
        assert kwargs["backend"] == config.tts.backend
        assert kwargs["voice"] == config.tts.voice
        effects.append(("synthesize", utterance))
        output_path.touch()
        audio_files.append(output_path)
        return SimpleNamespace(backend="edge", path=str(output_path))

    def select_recording(output_path):
        output_path.touch()
        return {"path": str(output_path)}

    def play_audio(path, *, ffmpeg_path):
        assert ffmpeg_path == config.capture.ffmpeg_path
        assert Path(path).is_file()
        effects.append(("play", Path(path).name))

    def run_coverage(name, entry, directory, **callbacks):
        assert (name, entry, directory) == ("芒果TV", "打开芒果TV", tmp_path)
        assert callbacks["text_mode"] is False
        assert callbacks["goal"] == "点击艺术字"
        for utterance in (entry, "点击电影", "点击电影"):
            callbacks["prepare_utterance"](utterance)
            callbacks["send_text"](utterance)
        callbacks["emit"]({"type": "result", "outcome": "succeeded"})

    monkeypatch.setattr(agent_task, "synthesize_with_library", synthesize)
    monkeypatch.setattr(agent_task, "select_wake_audio", select_recording)
    monkeypatch.setattr(agent_task, "play_audio_file", play_audio)
    monkeypatch.setattr(agent_task.time, "sleep", lambda seconds: effects.append(("wait", seconds)))
    monkeypatch.setattr(agent_task, "run_coverage", run_coverage)

    assert agent_task.main() == 0
    adb.send_sec_control_text.assert_not_called()
    wake_ready.assert_called_once()
    assert effects == [
        ("synthesize", "打开芒果TV"), ("play", "wake.wav"), ("wait", 2), ("play", "utterance-01.wav"),
        ("synthesize", "点击电影"), ("play", "wake.wav"), ("wait", 2), ("play", "utterance-02.wav"),
        ("play", "wake.wav"), ("wait", 2), ("play", "utterance-02.wav"),
    ]
    assert all(not file.exists() for file in audio_files)
    assert json.loads(output.getvalue())["outcome"] == "succeeded"


@pytest.mark.parametrize(("options", "message"), [
    ({"useTextInterface": "false"}, "请选择有效的输入方式"),
    ({"goal": "字" * 501}, "任务目标最多填写 500 个字符"),
])
def test_invalid_exploration_options_fail_before_device_setup(tmp_path, monkeypatch, options, message):
    output = worker_input(monkeypatch, ["--run-dir", str(tmp_path)], {"scope": "home", **options})
    load_model = Mock()
    monkeypatch.setattr(agent_task, "load_vl_eval_config", load_model)

    assert agent_task.main() == 1
    load_model.assert_not_called()
    assert message in json.loads(output.getvalue())["reason"]
