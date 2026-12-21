from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
import sys
import json
import pytest
from contextlib import ExitStack
from pathlib import Path

from echo_eval import cloud_agent
from echo_eval.cloud_agent import case_rows
from echo_eval.runner import cloud_voice
from echo_eval.runner import dialogue_voice
from echo_eval.judge import dialogue_quality, model_settings


@pytest.mark.parametrize("mode,timeouts", [("adb", 0), ("voice", 1), ("adb", 2)])
def test_worker_wakes_once_before_two_questions(tmp_path, monkeypatch, mode, timeouts):
    from unittest.mock import MagicMock

    played = []
    sound = SimpleNamespace(SND_FILENAME=1, SND_NODEFAULT=2,
                            PlaySound=lambda file, flags: played.append(Path(file).name))
    monkeypatch.setitem(sys.modules, "winsound", sound)
    wav = tmp_path / "sample.wav"
    wav.write_bytes(b"fake")
    args = SimpleNamespace(wake_mode=mode, wake=wav, audio_dir=tmp_path, observe=1, wake_timeout=1)
    rows = [SimpleNamespace(input_text="question", turn=n, metadata={}) for n in (1, 2)]
    case = SimpleNamespace(case_id="145", rounds=rows)
    stream = MagicMock()
    stream.items = []
    stream.mark.return_value = 0
    stream.detected_key.return_value = None
    stream.wait_voice_wake.return_value = dict(event="WAKE_ACCEPTED", request_id="fresh", device_pid=23)
    receipt = "INSTRUMENTATION_RESULT: command=wake\nINSTRUMENTATION_RESULT: outcome=OPENED\n" \
              "INSTRUMENTATION_RESULT: connected=true\nINSTRUMENTATION_RESULT: pid=23\nINSTRUMENTATION_CODE: -1"
    adb = stream.adb
    adb.serial = "test"
    attempts = []
    def shell(cmd, **kw):
        if cmd.startswith("pidof "):
            attempts.append(kw["timeout"])
            if len(attempts) <= timeouts:
                raise dialogue_voice.AdbTimeoutError("pidof")
            return SimpleNamespace(stdout="23", stderr="", returncode=0)
        return SimpleNamespace(stdout=receipt, stderr="", returncode=0)
    adb.shell.side_effect = shell
    monkeypatch.setattr(dialogue_voice.progress, "update_case", Mock())
    monkeypatch.setattr(dialogue_voice, "log_cursor", Mock(return_value=(0, None)))
    monkeypatch.setattr(dialogue_voice, "audio_file", Mock(return_value=wav))
    monkeypatch.setattr(dialogue_voice, "CaseTimingStream", Mock(return_value=stream))
    monkeypatch.setattr(dialogue_voice, "WindowsMicrophone", lambda _: nullcontext(SimpleNamespace(levels=[])))
    monkeypatch.setattr(dialogue_voice, "ensure_wake_service", Mock(return_value=dict(pid=23, already_running=True)))
    monkeypatch.setattr(dialogue_voice, "read_players", Mock(return_value=[]))
    monkeypatch.setattr(dialogue_voice, "wait_for_reply", Mock(return_value=("follow_up_ready", [])))
    monkeypatch.setattr(dialogue_voice, "analyze_first_sound", Mock())
    wake = None
    seen = set()
    for row in rows:
        result = dialogue_voice.capture_case(args, case, 1, tmp_path / str(row.turn), seen, True,
                                             row=row, inherited_wake=wake, session_adb=adb, close_at_end=False,
                                             wait_after_missing_asr=False)
        assert result["question_playback_completed"]
        wake = result["wake_event"]
    assert result["inherited_session"]
    assert attempts == [5] * (timeouts + 1)
    stream.wait_voice_wake.assert_called_once()
    commands = [c.args[0] for c in adb.shell.call_args_list if "adbVoice wake" in c.args[0]]
    assert len(commands) == int(mode == "adb")
    assert played == (["wake.wav"] if mode == "voice" else []) + ["question.wav", "question.wav"]


def test_direct_adb_wake_requires_new_admission():
    stream = Mock()
    stream.adb.shell.return_value = SimpleNamespace(returncode=0, stderr="", stdout=(
        "INSTRUMENTATION_RESULT: command=wake\nINSTRUMENTATION_RESULT: outcome=OPENED\n"
        "INSTRUMENTATION_RESULT: connected=true\nINSTRUMENTATION_RESULT: pid=23\nINSTRUMENTATION_CODE: -1"))
    stream.wait_voice_wake.return_value = None
    result = {}
    assert dialogue_voice.adb_dialogue_wake(stream, 7, set(), 23, result, Mock()) is None
    assert not result["adb_wake"]["ok"]
    assert "WAKE_ACCEPTED" in result["adb_wake"]["error"]


@pytest.mark.parametrize("changed", [True, False])
def test_pid_failure_at_followup_controls_batch(tmp_path, monkeypatch, changed):
    from unittest.mock import MagicMock
    voice = dialogue_voice
    wav = tmp_path / "stub.wav"
    wav.write_bytes(b"test")
    args = SimpleNamespace(output=tmp_path, excel=wav, no_quality=True, audio_dir=tmp_path, observe=1)
    progress = tmp_path / "progress.json"
    monkeypatch.setenv("ECHO_EVAL_PROGRESS_FILE", str(progress))
    monkeypatch.setitem(sys.modules, "winsound", Mock())
    rows = [SimpleNamespace(turn=n, input_text="问句", metadata={}) for n in (1, 2, 3)]
    cases = [SimpleNamespace(case_id="12", rounds=rows), SimpleNamespace(case_id="38", rounds=rows[:1])]
    monitor = MagicMock()
    monitor.items = []
    monitor.mark.return_value = 0
    monitor.adb.serial = "test"
    results = [voice.AdbTimeoutError("pidof") for _ in range(3)]
    if changed:
        results[-1] = SimpleNamespace(returncode=0, stdout="42", stderr="")
    monitor.adb.shell.side_effect = results
    monkeypatch.setattr(voice, "DialogueMonitor", lambda *_: nullcontext(monitor))
    monkeypatch.setattr(voice, "connected_adb", lambda _: monitor.adb)
    monkeypatch.setattr(voice, "load_batch", lambda _: cases)
    monkeypatch.setattr(voice, "check_input_effects", Mock())
    monkeypatch.setattr(voice, "audio_file", lambda *_: wav)
    monkeypatch.setattr(voice, "shell_bytes", lambda *a, **kw: "1000")
    monkeypatch.setattr(voice, "wait_followup", lambda *a, **kw: "可追问")
    monkeypatch.setattr(voice, "analyze_first_sound", Mock())
    original = voice.capture_case
    calls = []
    def capture(args, case, index, directory, seen, strict, before_wake, **kw):
        calls.append((case.case_id, kw.get("row", rows[0]).turn))
        if not before_wake:
            return original(args, case, index, directory, seen, strict, before_wake, **kw)
        directory.mkdir(parents=True)
        before_wake()
        wake = dict(request_id=case.case_id, device_pid=23 if index == 1 else 42)
        if index == 1:
            kw["before_question"](wake)
        return dict(outcome="reply_unconfirmed", note="未匹配到正文", turn=1,
                    question_playback_completed=True, wake_event=wake)
    monkeypatch.setattr(voice, "capture_case", capture)
    voice.run(args)
    assert calls == [("12", 1), ("12", 2)] + ([("38", 1)] if changed else [])
    assert [c.kwargs["timeout"] for c in monitor.adb.shell.call_args_list] == [5, 5, 5]
    state = json.loads(progress.read_bytes())
    summary = json.loads(next(tmp_path.glob("voice-*/summary.json")).read_bytes())
    if changed:
        assert not summary["stop_reason"] and summary["results"][0]["outcome"] == "pid_changed"
        monitor.wait_ready.assert_not_called()
    else:
        assert state["phase"] == "pid_timeout" and "用例 12 第 2 轮" in state["phase_label"]
        assert "连续 3 次超时" in summary["stop_reason"]
        assert summary["remaining_case_ids"] == ["38"]


def test_rerun_scope_uses_original_voice_manifest(tmp_path):
    from zipfile import ZipFile
    from echo_eval.cases.cloud_voice_dataset import case_ids

    path = tmp_path / "dataset.zip"
    with ZipFile(path, "w") as out:
        out.writestr("nested/CASES.csv", "id,turn,expected_text\n79,1,first\n3,1,next\n79,2,follow-up\n12,1,last\n")
    assert case_ids(path) == ["79", "3", "12"]
    assert case_ids(path, "12,79") == ["79", "12"]
    with ZipFile(path, "a") as out:
        out.writestr("other/cases.csv", "id,turn,expected_text\n1,1,other\n")
    with pytest.raises(ValueError, match="cases.csv"):
        case_ids(path)


def test_audio_settings_mask_and_preserve_key(tmp_path, monkeypatch):
    path = tmp_path / "models.json"
    path.write_text('{"models":{}}', encoding="utf8")
    monkeypatch.setenv("VL_EVAL_CONFIG", str(path))
    entry = model_settings.public_model_settings()["models"]["audio_mos"]
    with pytest.raises(model_settings.ModelSettingsValidationError):
        model_settings.save_model_settings("audio_mos", entry)
    public = model_settings.save_model_settings("audio_mos", dict(entry, api_key="audio-test-key"))
    masked = public["models"]["audio_mos"]
    assert masked["api_key"] == "********"
    model_settings.save_model_settings("audio_mos", dict(masked, model_id="new-model"))
    assert dialogue_quality.configured(path, "audio_mos")["api_key"] == "audio-test-key"
    with pytest.raises(model_settings.ModelSettingsValidationError):
        model_settings.save_model_settings("audio_mos", dict(masked, base_url="https://example.org/audio"))


@pytest.mark.parametrize("cloud_audio", [True, False])
def test_worker_selects_cloud_audio_only_when_configured(tmp_path, monkeypatch, cloud_audio):
    client = Mock()
    client.post.return_value = {}
    job = dict(id="job_test", extension=".zip", claimId="test", taskType="dialogue-voice", backend="vl")
    if cloud_audio:
        job["audioMosModel"] = "configured-model"
    monkeypatch.setattr(cloud_agent, "dataset_dir", lambda *a: tmp_path)
    monkeypatch.delenv("ECHO_EVAL_AUDIO_PROFILE", raising=False)
    launch = Mock()
    monkeypatch.setattr(cloud_agent.subprocess, "Popen", launch)
    with ExitStack() as resources:
        cloud_agent.start_worker(client, job, tmp_path, cloud_agent.REPO_ROOT/"configs/device.yaml.example",
                                 tmp_path/"marker.json", ("http://127.0.0.1:18181/v1", "short-lived-token"),
                                 resources=resources)
    env = launch.call_args.kwargs["env"]
    profiles = json.loads(Path(env["VL_EVAL_CONFIG"]).read_text("utf8"))["models"]
    assert "vl_eval" in profiles
    if cloud_audio:
        assert env["ECHO_EVAL_AUDIO_PROFILE"] == "audio_mos"
        assert profiles["audio_mos"]["model_id"] == "configured-model"
        assert profiles["audio_mos"]["api_key"] == "short-lived-token"
        assert profiles["audio_mos"]["base_url"].endswith("/v1/audio-mos")
    else:
        assert "audio_mos" not in profiles and "ECHO_EVAL_AUDIO_PROFILE" not in env


def test_dialogue_text_reads_saved_web_profile(tmp_path, monkeypatch):
    path = tmp_path / "test-model.json"
    path.write_text(json.dumps({"models": {"vl_eval": {}}}), encoding="utf8")
    monkeypatch.setenv("VL_EVAL_CONFIG", str(path))
    model_settings.save_model_settings("vl_eval", {
        "model_id": "test-model", "base_url": "http://127.0.0.1:1234/v1", "api_key": "test-only",
    })
    model = dialogue_quality.configured(path, "vl_eval")
    assert model["model_id"] == "test-model"
    monkeypatch.setattr(dialogue_quality, "chat_vision", lambda *args, **kwargs: json.dumps({
        **dict.fromkeys(dialogue_quality.DIMENSIONS, 4), "reason": "test",
    }))
    assert dialogue_quality.request_score(model, "text", {"question": "test"})["score"] == 80


def test_upload_failed_and_stopped_voice_case(tmp_path):
    case = tmp_path / "captures" / "voice-test" / "1"
    expected = {"turn-1/steps/microphone.wav", "turn-1/voice.json", "turn-1/timeline.json"}
    for name in expected | {"turn-1/steps/question.wav", "turn-1/device.log", "screen/capture.mp4", "screen/capture-status.json", "screen/screen.mp4"}:
        file = case / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    client = Mock()
    job = {"taskType": "dialogue-voice"}
    row = {"case_id": "12", "status": "running", "run_dir": str(case)}
    progress = {"cases": [row]}
    assert not case_rows(client, job, tmp_path, progress, set())
    assert case_rows(client, job, tmp_path, progress, set(), final=True)[0]["passed"] is None
    assert {call.args[2] for call in client.upload.call_args_list} == expected
    client.reset_mock()
    job["voiceCaseVideo"] = True
    expected.update(("capture.mp4", "capture-status.json"))
    row["status"] = "failed"
    assert not case_rows(client, job, tmp_path, progress, {"12"})
    assert case_rows(client, job, tmp_path, progress, set())[0]["passed"] is False
    assert {call.args[2] for call in client.upload.call_args_list} == expected


def test_upload_secperf_logs_for_a_case_with_an_execution_error(tmp_path):
    case = tmp_path / "captures" / "failed-secperf"
    expected = {"utterance_logs/step-1.log", "utterance_logs/step-2.log", "latency_summary.json"}
    for name in expected | {"utterance_logs/unrelated.log", "s50-timing.log"}:
        file = case / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    client = Mock()
    progress = {"cases": [{"case_id": "12", "status": "error", "run_dir": str(case)}]}
    assert case_rows(client, {}, tmp_path, progress, set())[0]["passed"] is None
    assert {call.args[2] for call in client.upload.call_args_list} == expected


@pytest.mark.parametrize("video", [True, False])
def test_cloud_capture_enables_live_scoring(tmp_path, monkeypatch, video):
    dest = tmp_path / "captures"
    monkeypatch.setattr(sys, "argv", ["worker", "--data", str(tmp_path / "dataset.csv"),
                                     "--config", "device.json", "--output", str(dest), "--case-id", "12"])
    cfg = SimpleNamespace(adb=SimpleNamespace(resolved_serial="S50", adb_path="adb"),
                          capture=SimpleNamespace(dialogue_case_video=video, dialogue_reply_quiet_sec=9,
                                                  dialogue_auto_disable_mic_effects=not video))
    monkeypatch.setattr(cloud_voice, "load_config", lambda _: cfg)
    monkeypatch.setattr(cloud_voice, "voice_serial_lock", lambda _: nullcontext())
    monkeypatch.setattr(cloud_voice, "find_model_config_path", lambda: tmp_path / "model.yaml")
    def capture(args):
        assert args.case_video is video and args.reply_quiet_seconds == 9
        assert args.turn_wait_seconds == cloud_voice.TURN_WAIT_SECONDS
        assert args.auto_disable_mic_effects is (not video)
        assert args.case_id == "12" and args.wait_for_quality and args.wake.is_file()
        assert not getattr(args, "no_quality", False)
        assert args.quality_model_config == tmp_path / "model.yaml"
        assert args.audio_dir == tmp_path / "audio"
        return 1
    monkeypatch.setattr(cloud_voice, "run", capture)
    assert cloud_voice.main() == 1


def test_live_voice_report_upload_retries_and_only_publishes_changes(tmp_path):
    from urllib.error import URLError
    q = tmp_path / "captures/voice-test/quality"
    q.mkdir(parents=True)
    summary = q / "summary.json"
    summary.write_text('{"processed_rounds":1}')
    versions, published = {}, []
    client = Mock()
    client.upload.side_effect = URLError("offline")
    job = {"taskType": "dialogue-voice"}
    def sync():
        cloud_agent.upload_results(client, job, tmp_path, {}, set(), live_versions=versions)
    with pytest.raises(URLError):
        sync()
    assert not versions
    client.upload.side_effect = lambda job, case, name, file: published.append((name, json.loads(file.read_bytes())))
    sync()
    sync()
    summary.write_text('{"processed_rounds":12}')
    sync()
    assert published == [("batch/quality/summary.json", {"processed_rounds": n}) for n in (1, 12)]


def test_offline_worker_stops_after_grace(tmp_path, monkeypatch):
    from urllib.error import URLError
    now = [0.0]
    client = Mock()
    client.state.return_value = (1, {})
    client.post.side_effect = URLError("offline")
    worker = Mock()
    worker.poll.return_value = None
    stop = Mock()
    def wait(*args):
        assert (tmp_path / "pause").exists()
        now[0] += 10
        assert now[0] <= 60
    monkeypatch.setattr(cloud_agent.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cloud_agent, "wait_for_change", wait)
    monkeypatch.setattr(cloud_agent, "stopped_process", stop)
    assert cloud_agent.monitor_worker(client, {"id": "job_test", "claimId": "test"}, tmp_path, worker, set())
    assert now[0] == 60
    stop.assert_called_once_with(worker)


@pytest.mark.parametrize("strategy", [None, "auto", "balanced", "three-first"])
def test_voiceprint_job_reaches_runner_only_when_requested(tmp_path, monkeypatch, strategy):
    job = dict(id="job_test", extension=".zip", claimId="test", taskType="dialogue-voice", backend="vl")
    if strategy:
        job["params"] = dict(dialogue_voiceprint=True, voiceprint_grouping=strategy)
    client = Mock()
    client.post.return_value = {}
    monkeypatch.setattr(cloud_agent, "dataset_dir", lambda *a: tmp_path)
    launch = Mock()
    monkeypatch.setattr(cloud_agent.subprocess, "Popen", launch)
    with ExitStack() as resources:
        cloud_agent.start_worker(client, job, tmp_path, cloud_agent.REPO_ROOT/"configs/device.yaml.example",
                                 tmp_path/"marker.json", ("http://127.0.0.1:18181/v1", "test-token"),
                                 resources=resources)
    cmd = launch.call_args.args[0]
    monkeypatch.setattr(sys, "argv", cmd[cmd.index("echo_eval.runner.cloud_voice"):])
    monkeypatch.setattr(cloud_voice, "voice_serial_lock", lambda _: nullcontext())
    runner = Mock(return_value=0)
    monkeypatch.setattr(cloud_voice, "run", runner)
    assert cloud_voice.main() == 0
    args = runner.call_args.args[0]
    assert args.voiceprint_dir == (cloud_voice.REPO_ROOT / "artifacts/voiceprints" if strategy else None)
    assert args.voiceprint_grouping == (strategy or "auto")
