import json
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from echo_eval.cases.excel_cases import CaseStep, EvalCase
from echo_eval.config import apply_runtime_overrides, export_config_dict, load_config, public_run_defaults
from echo_eval.precondition import deterministic
from echo_eval.runner import excel_runner
from echo_eval.runner.voice_capture import SecPerfTimingStream
from echo_eval.time_display import beijing_iso


@pytest.fixture(autouse=True)
def stub_live_device_logcat(monkeypatch, tmp_path):
    stream = Mock(raw=tmp_path / "empty-voice.log")
    stream.raw.write_text("", encoding="utf-8")
    stream.__enter__ = Mock(return_value=stream)
    stream.__exit__ = Mock()
    monkeypatch.setattr(excel_runner, "SecPerfTimingStream", Mock(return_value=stream))
    return stream


def test_secperf_stream_retains_structured_points_without_treating_them_as_voice_events(tmp_path):
    point = "12-22 08:00:00.000  12  34 D SecPerf : epochMs=1000 stage=ACTION event=START"
    voice = 'AISF_VOICE_TIMING: {"event":"ASR_FINAL","observed_at_ms":1000}'
    stream = SecPerfTimingStream(None, tmp_path)
    sdk = 'AISF_TEXT_TIMING: {"node":"FIRST_RESPONSE","since_ms":2637}'
    stream.process = SimpleNamespace(stdout=BytesIO(f"{point}\n{voice}\n{sdk}\nOther: ignored\n".encode()))

    stream._read()

    assert stream.raw.read_text(encoding="utf-8").splitlines() == [point, voice, sdk]
    assert [event["event"] for event in stream.items] == ["ASR_FINAL"]


def test_beijing_timestamp_preserves_subseconds_across_midnight():
    instant = datetime(2026, 12, 9, 23, 59, 59, 876543, tzinfo=timezone(timedelta(hours=-5)))

    formatted = beijing_iso(instant)

    assert formatted == "2026-12-10T12:59:59.876543+08:00"
    assert datetime.fromisoformat(formatted) == instant


def test_judge_frame_anchors_use_device_action_and_utterance_offsets():
    timeline = {
        "record_started_at": "2026-12-09T00:00:00+00:00",
        "steps": [
            {"latency_start_offset_sec": 2.8, "latency": {"action_started_at": "2026-12-09T08:00:01.2+08:00"}},
            {"play_end_offset_sec": 3.1},
            {"latency_start_offset_sec": 5, "broadcast_return_offset_sec": 5.1},
            {"play_end_offset_sec": 30},
            {"play_end_offset_sec": None},
        ],
    }

    assert excel_runner._judge_frame_anchors(timeline, 1, 8) == (2, 4, 6, 7)


def test_same_second_capture_retry_does_not_inherit_old_timing(tmp_path, monkeypatch):
    monkeypatch.setattr(excel_runner, "_run_id", lambda: "20261208_131954")
    root = tmp_path / "captures"
    original = excel_runner._new_capture_dir(root, "DEV-001")
    old_timing = original / "latency_summary.json"
    old_timing.write_text('{"utterances":[{"start_at":"2026-12-08T13:19:54.900Z"}]}', encoding="utf-8")

    rerun = excel_runner._new_capture_dir(root, "DEV-001")

    assert original.name == "20261208_131954_DEV-001"
    assert rerun.name.startswith("20261208_131954_")
    assert rerun.name.endswith("_DEV-001")
    assert rerun != original
    assert not any(rerun.iterdir())
    assert old_timing.is_file()


@pytest.mark.parametrize("cloud_assets", [False, True])
def test_capture_reads_device_clock_on_each_side_of_playback(tmp_path, monkeypatch, cloud_assets):
    config_path = tmp_path / "device.yaml"
    config_path.write_text("adb:\n  host: test-device\n", encoding="utf-8")
    cfg = load_config(config_path)
    cfg.capture.local_dir = str(tmp_path / "captures")
    cfg.run.wake_enabled = False
    cfg.run.head_delay_sec = 0
    cfg.run.return_home_after_case = False
    cfg.asr.enabled = True
    cfg.asr.capture_mode = "offline"
    cfg.asr.window_sec = 2.0
    cfg.mos.enabled = False
    cfg.latency.enabled = False

    events = []
    reference = datetime(2020, 1, 1, tzinfo=timezone.utc)
    timestamps = iter(reference + timedelta(seconds=s) for s in (0, 1.125, 2.875, 4.125, 5))

    def prefetch(case_id, steps, **_):
        events.append(("prefetch", case_id, list(steps)))

    library = SimpleNamespace(prepare=prefetch) if cloud_assets else None
    monkeypatch.setattr(excel_runner, "task_tts_library", lambda _: library)

    def read_clock():
        events.append("device clock")
        return next(timestamps)

    def record(path, **kwargs):
        assert not cfg.adb.adb_path
        assert kwargs["adb_path"] == adb.adb_bin
        events.append("record")
        path.touch()
        return object(), object()

    def play(path, **kwargs):
        events.append(path)

    adb = Mock()
    adb.adb_bin = r"D:\platform-tools\adb.exe"
    adb.device_state.return_value = SimpleNamespace(ok=True)
    adb.read_secperf_log.return_value = "\n".join([
        "epochMs=1577836803100 trace=voice-first stage=ASR event=FINAL source=VOICE text=识别成另一句",
        "epochMs=1577836805300 trace=voice-second stage=ASR event=FINAL source=VOICE text=second",
    ])
    adb.read_secperf_logcat.return_value = ""
    adb.read_voice_timing_log.return_value = ""
    adb.device_system_time.side_effect = read_clock
    snapshots = iter([
        {"media_volume": {"index": 6}, "screen_brightness": {"value": 64}},
        {"media_volume": {"index": 7}, "screen_brightness": {"value": 64}},
        {"media_volume": {"index": 7}, "screen_brightness": {"value": 64}},
        {"media_volume": {"index": 7}, "screen_brightness": {"value": 128}},
    ])

    def read_controls(device):
        assert device is adb
        events.append("device state")
        return next(snapshots)

    monkeypatch.setattr(excel_runner, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(excel_runner, "read_system_snapshot", read_controls)
    monkeypatch.setattr(excel_runner, "prepare_case_precondition", Mock(return_value={}))
    monkeypatch.setattr(excel_runner, "update_case", Mock())
    monkeypatch.setattr(excel_runner, "start_scrcpy_record", record)
    monkeypatch.setattr(excel_runner, "wait_scrcpy_started", Mock())
    monkeypatch.setattr(
        excel_runner, "wait_scrcpy_record",
        lambda *args, **kwargs: events.append("finalize recording") or {"stop_requested": True},
    )
    monkeypatch.setattr(
        excel_runner, "extract_asr_frames_from_video",
        lambda *args, **kwargs: events.append("extract ASR frames") or {},
    )
    elapsed = 0.0

    def wait(seconds):
        nonlocal elapsed
        elapsed += seconds
        events.append(("wait", seconds))

    monkeypatch.setattr(excel_runner, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=wait))
    monkeypatch.setattr(excel_runner, "probe_has_audio", Mock(return_value=False))
    monkeypatch.setattr(
        excel_runner, "synthesize_with_library",
        lambda text, *args, **kwargs: SimpleNamespace(
            path=f"{text}.wav", backend="test", duration_sec=1
        ),
    )
    monkeypatch.setattr(excel_runner, "play_audio_file", play)

    case = EvalCase(
        case_id="DEV-001",
        name="Device-clock playback",
        steps=[CaseStep("first", wait_sec=0), CaseStep("second", wait_sec=0)],
    )
    capture = excel_runner.capture_one_case(case, cfg, case_index=1, case_total=1)

    prefetch_events = [("prefetch", "DEV-001", [(1, "first"), (2, "second")])] if cloud_assets else []
    assert events == prefetch_events + [
        "device clock", "record",
        "device state", "device clock", "first.wav", "device clock", ("wait", 2.0), "device state",
        "device state", "device clock", "second.wav", "device clock", ("wait", 2.0), ("wait", 6.0), "device state",
        "finalize recording", "extract ASR frames", "extract ASR frames",
    ]
    timeline = json.loads((capture.run_dir / "timeline.json").read_text(encoding="utf-8"))
    assert timeline["tail_sec"] == 0
    assert timeline["recording_stop"]["requested"] is True
    assert timeline["clock_source"] == "s50_adb"
    assert timeline["record_started_at"] == beijing_iso(reference)
    assert [step["play_offset_sec"] for step in timeline["steps"]] == [1.125, 4.125]
    assert [step["play_end_offset_sec"] for step in timeline["steps"]] == [2.875, 5]
    assert timeline["steps"][0]["play_ended_at"] == "2020-01-01T08:00:02.875000+08:00"
    summary = json.loads((capture.run_dir / "latency_summary.json").read_text(encoding="utf-8"))
    first_tail, second_tail = summary["asr_tail"]["utterances"]
    assert summary["device_control_start_event"] == "asr_final"
    assert timeline["steps"][0]["latency"]["device_control_started_at"] == first_tail["end_at"]
    assert first_tail["text"] == "first"
    assert first_tail["asr_text"] == "识别成另一句"
    assert first_tail["start_at"] == timeline["steps"][0]["play_ended_at"]
    assert (first_tail["latency_ms"], second_tail["latency_ms"]) == (225.0, 300.0)
    assert summary["asr_tail"]["mean_ms"] == 262.5
    assert not summary["enabled"]
    adb.read_voice_timing_log.assert_called_once()
    log_folder = capture.run_dir / "utterance_logs"
    first_log = (log_folder / "step-1.log").read_text(encoding="utf-8")
    assert "text=识别成另一句" in first_log and "trace=voice-second" not in first_log
    assert "trace=voice-second" in (log_folder / "step-2.log").read_text(encoding="utf-8")
    first, second = (step["device_state"] for step in timeline["steps"])
    assert first["before"]["media_volume"]["index"] == 6
    assert first["after"]["media_volume"]["index"] == 7
    assert second["before"]["screen_brightness"]["value"] == 64
    assert second["after"]["screen_brightness"]["value"] == 128


def test_text_broadcast_uses_intent_start_as_latency_start(tmp_path, monkeypatch, stub_live_device_logcat):
    config_path = tmp_path / "device.yaml"
    config_path.write_text("adb:\n  host: test-device\nrun:\n  use_text_interface: true\n", encoding="utf-8")
    cfg = load_config(config_path)
    cfg.capture.local_dir = str(tmp_path / "captures")
    cfg.run.head_delay_sec = 0
    cfg.run.tail_sec = 1
    cfg.run.return_home_after_case = False
    cfg.asr.enabled = cfg.run.wake_enabled = cfg.latency.enabled = True
    cfg.latency.window_sec = 2
    cfg.mos.enabled = False

    reference = datetime(2020, 1, 1, tzinfo=timezone.utc)
    timestamps = iter(reference + timedelta(seconds=s) for s in (0, 0.25, 0.75, 3, 3.125))
    events = []
    adb = Mock()
    adb.device_state.return_value = SimpleNamespace(ok=True)
    secperf_lines = [
        "epochMs=1577836800550 trace=first stage=INPUT event=START source=ADB_TEXT requestId=adb-asr-one",
        "epochMs=1577836800600 trace=first stage=ASR event=ENTRY requestId=adb-asr-one text=滑动到播客",
        "epochMs=1577836800625 trace=first stage=INTENT event=START textLen=5",
        "epochMs=1577836800650 trace=first stage=CONTROL event=START plan=turn_one",
        "epochMs=1577836800700 trace=first stage=ACTION event=START action=gui_scroll",
        "epochMs=1577836800755 trace=first stage=ACTION event=END action=gui_scroll",
        "epochMs=1577836803100 trace=- stage=INTENT event=START textLen=2",
        "epochMs=1577836803115 trace=- stage=INTENT event=END matched=true actions=[sys_back]",
        "epochMs=1577836803200 trace=- stage=CONTROL event=START plan=turn_two",
        "epochMs=1577836803525 trace=- stage=ACTION event=START action=sys_back",
        "epochMs=1577836803550 trace=- stage=ACTION event=END action=sys_back",
    ]
    adb.read_secperf_logcat.return_value = ""
    adb.read_secperf_log.return_value = ""
    stream = stub_live_device_logcat
    stream.mark.side_effect = lambda: events.append("logcat ready")
    stream.__exit__.side_effect = lambda: events.append("close logcat")

    def read_clock():
        events.append("clock")
        return next(timestamps)

    def record(path, **kwargs):
        assert kwargs["stop_early"] is True
        events.append("record")
        path.touch()
        return object(), object()

    def finish_recording(*args, **kwargs):
        events.append("finalize recording")
        stream.raw.write_text(
            "\n".join(f"01-01 08:00:00.000  12  34 D SecPerf : {line}" for line in secperf_lines),
            encoding="utf-8",
        )
        return {"stop_requested": True}

    adb.device_system_time.side_effect = read_clock
    adb.send_sec_control_text.side_effect = lambda text: events.append(("broadcast", text))
    monkeypatch.setattr(excel_runner, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(excel_runner, "prepare_case_precondition", Mock(return_value={}))
    monkeypatch.setattr(excel_runner, "update_case", Mock())
    monkeypatch.setattr(excel_runner, "start_scrcpy_record", record)
    monkeypatch.setattr(excel_runner, "wait_scrcpy_started", Mock())
    monkeypatch.setattr(excel_runner, "wait_scrcpy_record", finish_recording)
    monkeypatch.setattr(excel_runner, "probe_has_audio", Mock(return_value=False))
    monkeypatch.setattr(excel_runner, "read_system_snapshot", lambda _: events.append("snapshot") or {})
    monkeypatch.setattr(excel_runner.time, "sleep", lambda sec: events.append(("wait", sec)))
    for name in ("select_wake_audio", "synthesize_with_library", "play_audio_file", "extract_asr_frames_from_video", "judge_asr_utterance"):
        monkeypatch.setattr(excel_runner, name, Mock(side_effect=AssertionError(name)))

    case = EvalCase(
        "TEXT-001", "文字指令", steps=[CaseStep("滑动到播客", wait_sec=0), CaseStep("返回", wait_sec=0)],
        expected="进入播客页\n回到上一级",
    )
    capture = excel_runner.capture_one_case(case, cfg, extract_frames_flag=False)
    assert events == [
        "logcat ready", "clock", "record", "snapshot", "clock", ("broadcast", "滑动到播客"), "clock", ("wait", 2.0), "snapshot",
        "snapshot", "clock", ("broadcast", "返回"), "clock", ("wait", 2.0), "snapshot",
        ("wait", 1.0), "finalize recording", "close logcat",
    ]
    timeline = json.loads((capture.run_dir / "timeline.json").read_text(encoding="utf-8"))
    assert timeline["input_mode"] == "text"
    assert timeline["wake"] is None
    step = timeline["steps"][0]
    assert step["broadcast_started_at"] == "2020-01-01T08:00:00.250000+08:00"
    assert step["broadcast_returned_at"] == "2020-01-01T08:00:00.750000+08:00"
    assert step["broadcast_start_offset_sec"] == 0.25
    assert step["broadcast_return_offset_sec"] == 0.75
    assert timeline["recording_stop"]["requested"] is True
    assert capture.tts_meta == []

    judge = Mock(return_value={"passed": True})
    monkeypatch.setattr(excel_runner, "judge_images", judge)
    assert excel_runner.judge_one_capture(capture, cfg).passed is True
    assert judge.call_args.kwargs["case_context"]["input_mode"] == "text"
    summary = json.loads((capture.run_dir / "latency_summary.json").read_text(encoding="utf-8"))
    assert "asr_tail" not in summary
    adb.read_voice_timing_log.assert_not_called()
    assert summary["schema_version"] == 2 and summary["input_mode"] == "text"
    assert summary["start_event"] == "text_intent_start"
    assert summary["end_event"] == "action_start"
    assert summary["mode"] == "secperf"
    assert [row["latency_sec"] for row in summary["utterances"]] == [0.075, 0.425]
    assert [row["device_control_ms"] for row in summary["utterances"]] == [75, 425]
    assert [row["device_received_event"] for row in summary["utterances"]] == ["INPUT START", None]
    assert summary["utterances"][1]["match_source"] == "intent_window"
    assert all("end_to_end_control_ms" not in row for row in summary["utterances"])
    assert summary["utterances"][0]["start_at"] == "2020-01-01T08:00:00.625000+08:00"
    assert summary["utterances"][1]["start_at"] == "2020-01-01T08:00:03.100000+08:00"
    assert [row["actual_path"] for row in summary["utterances"]] == ["fast", "fast"]
    assert summary["utterances"][0]["action_started_at"] == "2020-01-01T08:00:00.700000+08:00"
    assert summary["utterances"][0]["action_ended_at"] == "2020-01-01T08:00:00.755000+08:00"
    report = (capture.run_dir / "report.md").read_text(encoding="utf-8")
    assert "开始意图处理 → 目标动作开始" in report
    assert "end=`2020-01-01T08:00:00.700000+08:00`" in report
    adb.read_secperf_log.assert_not_called()
    adb.read_secperf_logcat.assert_not_called()
    assert summary["log_source"] == "logcat"
    assert not (capture.run_dir / "asr_summary.json").exists()

    prepare_wake = Mock(side_effect=AssertionError("text mode must skip wake audio preparation"))
    monkeypatch.setattr(excel_runner, "_prepare_wake_attempts", prepare_wake)
    monkeypatch.setattr(excel_runner, "load_cases", Mock(return_value=[]))
    with pytest.raises(ValueError, match="未解析到任何用例"):
        excel_runner.run_excel(tmp_path / "test.csv", config_path=config_path)
    prepare_wake.assert_not_called()


@pytest.mark.parametrize(("backend", "text_mode"), [("scrcpy", False), ("screenrecord", True)])
def test_recording_disabled_uses_stills_and_keeps_device_timing(
    tmp_path, monkeypatch, stub_live_device_logcat, backend, text_mode,
):
    config_path = tmp_path / "device.yaml"
    config_path.write_text("adb:\n  host: test-device\n", encoding="utf-8")
    cfg = load_config(config_path)
    assert public_run_defaults(cfg)["recording_enabled"] is True
    apply_runtime_overrides(cfg, {"recording_enabled": False, "use_text_interface": text_mode})
    assert export_config_dict(cfg)["run"]["recording_enabled"] is False
    cfg.capture.backend = backend
    cfg.capture.local_dir = str(tmp_path / "captures")
    cfg.capture.fps = 0
    cfg.run.wake_enabled = cfg.run.return_home_after_case = cfg.run.mute_after_case = False
    cfg.latency.enabled = cfg.asr.enabled = cfg.mos.enabled = True
    cfg.latency.window_sec = 1
    cfg.asr.capture_mode = "offline"
    cfg.mos.source = "video"

    adb = Mock()
    adb.device_state.return_value = SimpleNamespace(ok=True)
    reference = datetime(2020, 1, 1, tzinfo=timezone.utc)
    adb.device_system_time.side_effect = [reference + timedelta(seconds=s) for s in (0, 1, 2)]
    adb.read_voice_timing_log.return_value = ""
    adb.read_secperf_logcat.return_value = ""
    adb.read_secperf_log.return_value = ""
    events = []

    def screenshot(path, **_kwargs):
        events.append(path.name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"example screenshot")
        return path

    adb.screencap_png.side_effect = screenshot
    adb.send_sec_control_text.side_effect = lambda _text: events.append("broadcast")
    adb.has_screenrecord.side_effect = AssertionError("screenrecord must not be required")
    adb.screenrecord_start.side_effect = AssertionError("screenrecord must not start")
    adb.pull.side_effect = AssertionError("no remote video")
    monkeypatch.setattr(excel_runner, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(excel_runner, "prepare_case_precondition", Mock(return_value={}))
    monkeypatch.setattr(excel_runner, "update_case", Mock())
    monkeypatch.setattr(excel_runner, "read_system_snapshot", Mock(return_value={}))
    monkeypatch.setattr(excel_runner, "task_tts_library", Mock(return_value=None))
    monkeypatch.setattr(excel_runner, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(excel_runner, "play_audio_file", lambda *args, **kwargs: events.append("play"))
    monkeypatch.setattr(
        excel_runner, "synthesize_with_library",
        Mock(return_value=SimpleNamespace(path="utterance.wav", backend="test", duration_sec=1)),
    )
    for name in (
        "start_scrcpy_record", "extract_frames", "extract_asr_frames_from_video",
        "probe_has_audio", "start_host_mic_record", "poll_post_speech",
    ):
        monkeypatch.setattr(excel_runner, name, Mock(side_effect=AssertionError(name)))

    if text_mode:
        timing_points = [
            "epochMs=1577836801050 trace=- stage=INTENT event=START textLen=4",
            "epochMs=1577836801100 trace=- stage=INTENT event=END matched=true actions=[sys_volume_up]",
            "epochMs=1577836802220 trace=- stage=CONTROL event=START plan=plan_is_one",
            "epochMs=1577836802350 trace=- stage=ACTION event=START action=sys_volume_up",
            "epochMs=1577836802370 trace=- stage=ACTION event=END action=sys_volume_up",
        ]
    else:
        timing_points = [
            "epochMs=1577836802100 trace=asr-one stage=ASR event=FINAL turn=u-one text=增大音量 suppressed=false",
            "epochMs=1577836802115 trace=u-one stage=TURN event=ASR_FINAL request=voice-one textLen=4",
            "epochMs=1577836802350 trace=u-one stage=CONTROL event=ACTION_START source=LOCAL action=sys_volume_up",
            "epochMs=1577836802370 trace=u-one stage=FEEDBACK event=RECEIVED outcome=LOCAL_SUCCESS success=true code=OK",
        ]
    stub_live_device_logcat.raw.write_text(
        "\n".join(f"01-01 08:00:00.000  12  34 D SecPerf : {line}" for line in timing_points),
        encoding="utf-8",
    )
    case = EvalCase("NO-VIDEO", "增大音量", steps=[CaseStep("增大音量", wait_sec=0)], expected="音量增大")

    capture = excel_runner.capture_one_case(case, cfg, judge_backend="mock")
    result = excel_runner.judge_one_capture(capture, cfg, judge_backend="mock")

    assert result.passed is True
    assert events == ["frame_000000.png", "broadcast" if text_mode else "play", "frame_000001.png"]
    assert capture.timeline["capture_backend"] == "screencap"
    assert "record_started_at" not in capture.timeline and "recording_stop" not in capture.timeline
    assert (capture.timeline["head_delay_sec"], capture.timeline["tail_sec"]) == (0, 0)
    assert not capture.local_video.exists()
    assert capture.latency_summary["log_source"] == "logcat"
    latency = capture.latency_summary["utterances"][0]
    assert latency["device_control_ms"] == (1300 if text_mode else 250), latency
    if not text_mode:
        assert latency["end_to_end_control_ms"] == 350
        assert capture.latency_summary["asr_tail"]["utterances"][0]["asr_text"] == "增大音量"
    meta = json.loads((capture.run_dir / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["frame_count"] == 2
    assert meta["evaluation"]["case_context"]["steps"][0]["evidence_images"] == {
        "before": "frame_000000.png", "after": "frame_000001.png",
    }
    assert meta["asr"]["enabled"] is False
    assert meta["mos"]["utterances"][0]["record_error"] == "录屏已关闭，未采集视频音轨"


@pytest.mark.parametrize("startup_failures", [0, 1, 2])
def test_scrcpy_reapplies_volume_before_sending_case_text(tmp_path, monkeypatch, startup_failures):
    config_path = tmp_path / "device.yaml"
    config_path.write_text("adb:\n  host: test-device\nrun:\n  use_text_interface: true\n", encoding="utf-8")
    cfg = load_config(config_path)
    cfg.capture.local_dir = str(tmp_path / "captures")
    cfg.run.head_delay_sec = cfg.run.tail_sec = 0
    cfg.run.return_home_after_case = False
    cfg.mos.enabled = cfg.latency.enabled = False

    events = []
    current_volume = 40
    reference = datetime(2020, 1, 1, tzinfo=timezone.utc)
    started = reference + timedelta(seconds=startup_failures)

    def set_volume(adb, index):
        nonlocal current_volume
        events.append(("set active volume", index))
        current_volume = index
        return f"set {index}"

    def send_text(text):
        nonlocal current_volume
        events.append(("broadcast", text))
        current_volume += 5

    def start_recording(path, **kwargs):
        events.append(("record", kwargs["require_audio"]))
        path.touch()
        return object(), object()

    wait_attempts = 0

    def wait_for_recording(*args):
        nonlocal wait_attempts
        wait_attempts += 1
        if wait_attempts <= startup_failures:
            raise excel_runner.ScrcpyError("scrcpy exited before recording was ready")
        events.append("recording ready")

    adb = Mock()
    adb.device_state.return_value = SimpleNamespace(ok=True)
    adb.read_secperf_logcat.return_value = adb.read_secperf_log.return_value = ""
    adb.device_system_time.side_effect = [
        reference + timedelta(seconds=i) for i in range(startup_failures)
    ] + [started] * 3
    adb.send_sec_control_text.side_effect = send_text
    monkeypatch.setattr(excel_runner, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(excel_runner, "prepare_case_precondition", Mock(return_value={"steps": [
        {"text": "亮度调到50%", "source": "deterministic:brightness", "ok": True},
        {"text": "音量调到50%", "source": "deterministic:volume", "ok": True},
    ]}))
    monkeypatch.setattr(excel_runner, "start_scrcpy_record", start_recording)
    monkeypatch.setattr(excel_runner, "wait_scrcpy_started", wait_for_recording)
    stop = Mock()
    monkeypatch.setattr(excel_runner, "stop_scrcpy_record", stop)
    monkeypatch.setattr(excel_runner.time, "sleep", Mock())
    monkeypatch.setattr(excel_runner, "wait_scrcpy_record", Mock(return_value={"audio": True}))
    monkeypatch.setattr(excel_runner, "probe_has_audio", Mock(return_value=True))
    monkeypatch.setattr(excel_runner, "update_case", Mock())
    monkeypatch.setattr(
        deterministic, "read_media_volume", lambda adb, **kwargs: SimpleNamespace(
            index=current_volume, minimum=0, maximum=100,
        ),
    )
    monkeypatch.setattr(deterministic, "set_media_volume", set_volume)
    monkeypatch.setattr(
        excel_runner, "read_system_snapshot", lambda adb: {"media_volume": {"index": current_volume}},
    )

    case = EvalCase("SYS2-001", "调高音量", steps=[CaseStep("增大音量", wait_sec=0)])
    if startup_failures == 2:
        with pytest.raises(excel_runner.ScrcpyError, match="before recording was ready"):
            excel_runner.capture_one_case(case, cfg, extract_frames_flag=False)
        assert stop.call_count == 2
        adb.send_sec_control_text.assert_not_called()
        return

    capture = excel_runner.capture_one_case(case, cfg, extract_frames_flag=False)

    assert events == [("record", True)] * (startup_failures + 1) + [
        "recording ready", ("set active volume", 50), ("broadcast", "增大音量"),
    ]
    assert stop.call_count == startup_failures
    assert capture.timeline["record_started_at"] == beijing_iso(started)
    assert capture.timeline["capture_audio"] is True
    assert capture.timeline["steps"][0]["device_state"] == {
        "before": {"media_volume": {"index": 50}},
        "after": {"media_volume": {"index": 55}},
    }
    precondition = json.loads((capture.run_dir / "precondition.json").read_text(encoding="utf-8"))
    assert precondition["recording_volume_steps"] == [{"text": "音量调到50%", "ok": True, "commands": ["set 50"]}]

@pytest.mark.parametrize("wake_check_enabled", [False, True, None])
def test_voice_wake_option_controls_verification_and_two_second_wait(tmp_path, monkeypatch, wake_check_enabled):
    config = tmp_path / "device.json"
    run = {"wake_enabled": True, "wake_wait_sec": 9, "head_delay_sec": 0, "return_home_after_case": False}
    if wake_check_enabled is not None:
        run["wake_check_enabled"] = wake_check_enabled
    config.write_text(json.dumps({
        "adb": {"host": "test-device"},
        "capture": {"local_dir": str(tmp_path / "captures")},
        "run": run,
        "asr": {"enabled": False},
        "latency": {"enabled": False},
        "mos": {"enabled": False},
        "precondition": {"enabled": False},
    }), encoding="utf-8")
    cfg = load_config(config)
    elapsed = 0.0
    played = []
    reference = datetime(2020, 1, 1, tzinfo=timezone.utc)

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def sample_device_time():
        advance(0.125)
        return reference + timedelta(seconds=elapsed)

    def read_controls(_device):
        advance(0.375)
        return {}

    def play(path, **_):
        played.append((path, elapsed))
        advance(0.5)

    def record(path, **_):
        path.touch()
        return object(), object()

    adb = Mock()
    adb.device_state.return_value = SimpleNamespace(ok=True)
    adb.device_system_time.side_effect = sample_device_time
    adb.read_secperf_logcat.return_value = adb.read_secperf_log.return_value = ""
    adb.read_voice_timing_log.return_value = ""
    recording = Mock(side_effect=lambda out: {
        "path": str(out), "duration_sec": 0.5, "name": "Test", "id": "recording",
    })
    check_result = {"ok": True, "status": "ok"}
    vision = Mock(return_value=check_result)
    mock_vision = Mock(return_value=check_result)

    monkeypatch.setattr(excel_runner, "time", SimpleNamespace(
        monotonic=lambda: elapsed, sleep=advance,
    ))
    monkeypatch.setattr(excel_runner, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(excel_runner, "read_system_snapshot", read_controls)
    monkeypatch.setattr(excel_runner, "update_case", Mock())
    monkeypatch.setattr(excel_runner, "start_scrcpy_record", record)
    monkeypatch.setattr(excel_runner, "wait_scrcpy_started", Mock())
    monkeypatch.setattr(excel_runner, "wait_scrcpy_record", Mock(return_value={}))
    monkeypatch.setattr(excel_runner, "probe_has_audio", Mock(return_value=False))
    monkeypatch.setattr(excel_runner, "select_wake_audio", recording)
    monkeypatch.setattr(excel_runner, "evaluate_wake_images", vision)
    monkeypatch.setattr(excel_runner, "evaluate_wake_images_mock", mock_vision)
    monkeypatch.setattr(excel_runner, "synthesize_with_library", Mock(return_value=SimpleNamespace(
        path="first.wav", backend="test", duration_sec=0.5,
    )))
    monkeypatch.setattr(excel_runner, "play_audio_file", play)

    case = EvalCase("VOICE-1", "语音唤醒", steps=[CaseStep("第一句", wait_sec=0)])
    capture = excel_runner.capture_one_case(case, cfg, judge_backend="mock")
    wake = capture.timeline["wake"]
    assert [path for path, _ in played] == [wake["wav"], "first.wav"]
    if wake_check_enabled is False:
        assert played[1][1] - (played[0][1] + 0.5) == pytest.approx(2.125)
        assert wake["wait_sec"] == 2.0
        assert wake["judged"] is False
        assert wake["ok"] is None
        assert wake["max_attempts"] == recording.call_count == 1
        assert not (capture.run_dir / "wake_check").exists()
        adb.screencap_png.assert_not_called()
        vision.assert_not_called()
        mock_vision.assert_not_called()
    else:
        assert wake["judged"] is True
        assert wake["wait_sec"] == 9.0
        assert wake["max_attempts"] == recording.call_count == 2
        assert adb.screencap_png.call_count == 3
        assert vision.call_count == int(wake_check_enabled is True)
        assert mock_vision.call_count == int(wake_check_enabled is None)


@pytest.mark.parametrize("window,tail,ended_early,first_wait,last_wait", [
    pytest.param(None, 0, False, 3, 8, id="last-only-without-metrics"),
    pytest.param(8, 0, False, 8, 8, id="shared-observation-window"),
    pytest.param(12, 2, False, 12, 14, id="longer-window-plus-extra-tail"),
    pytest.param(None, 2, False, 3, 10, id="minimum-plus-extra-tail"),
    pytest.param(None, 0, True, 3, 8, id="recorder-already-exited"),
])
def test_voice_recording_tail(tmp_path, monkeypatch, window, tail, ended_early, first_wait, last_wait):
    config = tmp_path / "device.json"
    config.write_text(json.dumps({
        "adb": {"host": "test-device"},
        "capture": {"local_dir": str(tmp_path / "captures")},
        "run": {"wake_enabled": False, "tail_sec": tail, "head_delay_sec": 0,
                "return_home_after_case": False, "mute_after_case": False},
        "asr": {"enabled": window is not None, "capture_mode": "offline", "window_sec": 8},
        "latency": {"enabled": window is not None, "window_sec": window or 8},
        "mos": {"enabled": False},
        "precondition": {"enabled": False},
        "tts": {"prefer_library": False},
    }), encoding="utf-8")
    cfg = load_config(config)
    elapsed = 0.0
    play_ends = []
    stops = []

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def play(*args, **kwargs):
        advance(0.5)
        play_ends.append(elapsed)

    def record(path, **kwargs):
        path.write_bytes(b"video evidence")
        return object(), object()

    def stop(*args, **kwargs):
        stops.append(elapsed)
        assert 0 < kwargs["timeout_sec"] < start.call_args.kwargs["duration_sec"]
        return {"stop_requested": not ended_early, "ended_early": ended_early, "returncode": 0}

    reference = datetime(2026, 1, 1, tzinfo=timezone.utc)
    adb = Mock()
    adb.device_state.return_value = SimpleNamespace(ok=True)
    adb.device_system_time.side_effect = lambda: reference + timedelta(seconds=elapsed)
    adb.read_secperf_logcat.return_value = adb.read_secperf_log.return_value = adb.read_voice_timing_log.return_value = ""
    start = Mock(side_effect=record)
    monkeypatch.setattr(excel_runner, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=advance))
    monkeypatch.setattr(excel_runner, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(excel_runner, "read_system_snapshot", Mock(return_value={}))
    monkeypatch.setattr(excel_runner, "update_case", Mock())
    monkeypatch.setattr(excel_runner, "start_scrcpy_record", start)
    # Unexpected startup delays must not consume the recording's final observation window.
    monkeypatch.setattr(excel_runner, "wait_scrcpy_started", lambda *_: advance(25))
    monkeypatch.setattr(excel_runner, "wait_scrcpy_record", stop)
    monkeypatch.setattr(excel_runner, "probe_has_audio", Mock(return_value=True))
    monkeypatch.setattr(excel_runner, "extract_asr_frames_from_video", Mock(return_value={}))
    monkeypatch.setattr(excel_runner, "synthesize_with_library", Mock(return_value=SimpleNamespace(
        path="step.wav", backend="test", duration_sec=0.5,
    )))
    monkeypatch.setattr(excel_runner, "play_audio_file", play)

    case = EvalCase("VOICE-2", "语音末句录屏", steps=[CaseStep("第一句", wait_sec=3), CaseStep("第二句", wait_sec=3)])
    capture = excel_runner.capture_one_case(case, cfg, extract_frames_flag=False)

    assert play_ends[1] - 0.5 - play_ends[0] == pytest.approx(first_wait)
    assert stops == pytest.approx([play_ends[1] + last_wait])
    assert start.call_args.kwargs["duration_sec"] > stops[0]
    timeline = json.loads((capture.run_dir / "timeline.json").read_text(encoding="utf-8"))
    assert timeline["recording_stop"]["wait_after_play_sec"] == pytest.approx(last_wait)
    assert timeline["recording_limit_sec"] == start.call_args.kwargs["duration_sec"]
    for field in ("play_returned_at_host", "request_at_host", "finalized_at_host"):
        assert datetime.fromisoformat(timeline["recording_stop"][field]).tzinfo is not None
    assert timeline["recording_stop"]["ended_early"] is ended_early
    assert timeline["recording_stop"]["requested"] is not ended_early
    assert (capture.run_dir / "capture.mp4").read_bytes() == b"video evidence"
