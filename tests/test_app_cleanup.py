from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from echo_eval.cases.excel_cases import CaseStep, EvalCase
from echo_eval.config import load_config
from echo_eval.device.adb import AdbError
from echo_eval.device.app_cleanup import CaseAppCleanup
from echo_eval.precondition import PreconditionSkip
from echo_eval.runner import excel_runner


@pytest.fixture
def capture_device(tmp_path, monkeypatch):
    config_path = tmp_path / "device.yaml"
    config_path.write_text("adb:\n  host: test-device\nrun:\n  use_text_interface: true\n", encoding="utf-8")
    packages_path = tmp_path / "packages.yaml"
    packages_path.write_text("packages:\n  芒果TV: com.example.media\n", encoding="utf-8")
    cfg = load_config(config_path)
    cfg.capture.local_dir = str(tmp_path / "captures")
    cfg.precondition.packages_path = str(packages_path)
    cfg.precondition.cache_dir = str(tmp_path / "cache")
    cfg.precondition.step_settle_sec = 0
    cfg.run.head_delay_sec = cfg.run.tail_sec = cfg.run.return_home_wait_sec = 0
    cfg.mos.enabled = cfg.latency.enabled = False
    monkeypatch.setenv("ECHO_EVAL_APP_CLEANUP_FILE", str(tmp_path / "case-apps.json"))

    events = []
    adb = Mock()
    adb.device_state.return_value = SimpleNamespace(ok=True)
    adb.read_secperf_logcat.return_value = adb.read_secperf_log.return_value = ""
    adb.device_system_time.return_value = datetime(2026, 12, 2, tzinfo=timezone.utc)
    adb.press_home.side_effect = lambda: events.append("home")
    adb.force_stop.side_effect = lambda package, **kwargs: events.append(("stop", package))
    adb.launch_package.side_effect = lambda package, **kwargs: events.append(("launch", package)) or "am start"
    adb.shell.side_effect = lambda cmd, **kwargs: events.append(("cached", cmd))
    adb.send_sec_control_text.side_effect = lambda text: events.append(("text", text))

    def start_recording(path, **kwargs):
        path.touch()
        return object(), object()

    monkeypatch.setattr(excel_runner, "AdbClient", Mock(return_value=adb))
    stream = Mock(raw=tmp_path / "s50-timing.log")
    stream.raw.touch()
    stream.__enter__ = Mock(return_value=stream)
    stream.__exit__ = Mock()
    monkeypatch.setattr(excel_runner, "SecPerfTimingStream", Mock(return_value=stream))
    monkeypatch.setattr(excel_runner, "read_system_snapshot", Mock(return_value={}))
    monkeypatch.setattr(excel_runner, "update_case", Mock())
    monkeypatch.setattr(excel_runner, "start_scrcpy_record", start_recording)
    monkeypatch.setattr(excel_runner, "wait_scrcpy_started", Mock())
    monkeypatch.setattr(excel_runner, "wait_scrcpy_record", lambda *a, **kw: events.append("record saved") or {})
    monkeypatch.setattr(excel_runner, "probe_has_audio", Mock(return_value=True))
    return cfg, events


@pytest.mark.parametrize("precondition", [True, False])
@pytest.mark.parametrize("mute_after_case", [False, True])
def test_each_case_cleans_up_after_recording(capture_device, tmp_path, monkeypatch, precondition, mute_after_case):
    cfg, events = capture_device
    cfg.run.mute_after_case = mute_after_case
    for stream in ("system_volume", "media_volume"):
        monkeypatch.setattr(excel_runner, f"set_{stream}",
                            lambda adb, index, stream=stream: events.append((stream, index)) or stream)
    for case_id in ("APP-1", "APP-2"):
        case = EvalCase(
            case_id,
            "打开芒果TV",
            steps=[CaseStep("点击热播" if precondition else "打开芒果TV", wait_sec=0)],
            precondition_steps=["打开芒果TV"] if precondition else [],
            object_name="芒果TV",
        )
        capture = excel_runner.capture_one_case(case, cfg)
        assert capture.timeline["app_cleanup"] == [{"package": "com.example.media", "ok": True}]
        if mute_after_case:
            assert capture.timeline["volume_reset_after_case"] == {
                stream: {"ok": True, "index": 0, "command": stream}
                for stream in ("system_volume", "media_volume")
            }
        else:
            assert "volume_reset_after_case" not in capture.timeline
        assert not (tmp_path / "case-apps.json").exists()

    first_open, second_open = [("launch", "com.example.media")], [("cached", "am start")]
    if not precondition:
        first_open, second_open = [], []
    command = "点击热播" if precondition else "打开芒果TV"
    end = [("text", command), "record saved", ("stop", "com.example.media"), "home"]
    if mute_after_case:
        end.extend([("system_volume", 0), ("media_volume", 0)])
    assert events == ["home", *first_open, *end, "home", *second_open, *end]


def test_precondition_failure_still_cleans_up(capture_device, tmp_path, monkeypatch):
    cfg, events = capture_device
    cfg.run.mute_after_case = True
    monkeypatch.setattr(excel_runner, "set_system_volume", Mock(side_effect=AdbError("device busy")))
    monkeypatch.setattr(excel_runner, "set_media_volume", lambda adb, index: events.append(("media_volume", index)))
    case = EvalCase("APP-1", "预置回放失败", precondition_steps=["打开芒果TV", "点击不存在的按钮"])
    with pytest.raises(PreconditionSkip):
        excel_runner.capture_one_case(case, cfg)
    assert events == ["home", ("launch", "com.example.media"), ("stop", "com.example.media"), ("media_volume", 0)]
    assert not (tmp_path / "case-apps.json").exists()


@pytest.mark.parametrize("foreground", ["com.example.media", "com.example.launcher", "com.android.systemui"])
def test_interrupted_launch_recovers_the_foreground_app(tmp_path, foreground):
    adb = Mock()
    adb.shell.side_effect = [
        SimpleNamespace(stdout="topResumedActivity: ActivityRecord{aa u0 com.example.launcher/.Home t1}"),
        SimpleNamespace(stdout=f"topResumedActivity: ActivityRecord{{bb u0 {foreground}/.Page t2}}"),
        SimpleNamespace(stdout="priority=0\ncom.example.launcher/.Home\n"),
    ]
    journal = tmp_path / "case-apps.json"
    CaseAppCleanup(journal).begin_foreground_check(adb)

    assert journal.is_file()
    CaseAppCleanup(journal).stop(adb)
    if foreground == "com.example.media":
        adb.force_stop.assert_called_once_with(foreground, timeout=3)
    else:
        adb.force_stop.assert_not_called()
    assert not journal.exists()


def test_failed_force_stop_is_kept_for_retry(tmp_path):
    adb = Mock()
    adb.force_stop.side_effect = [AdbError("device busy"), None]
    journal = tmp_path / "case-apps.json"
    cleanup = CaseAppCleanup(journal)
    cleanup.remember("com.example.media")
    assert cleanup.stop(adb) == [{"package": "com.example.media", "ok": False, "error": "device busy"}]
    assert CaseAppCleanup(journal).stop(adb) == [{"package": "com.example.media", "ok": True}]
    assert not journal.exists()
