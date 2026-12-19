"""Unit tests for scrcpy capture config and command building."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from echo_eval.capture import scrcpy_record, screenrecord
from echo_eval.capture.scrcpy_record import ScrcpyError, ScrcpyRecording, build_scrcpy_cmd, wait_scrcpy_started
from echo_eval.config import load_config
from echo_eval.runner.excel_runner import _mos_use_video_deferred


def test_build_scrcpy_cmd_includes_aac_for_huawei():
    out = Path("/tmp/echo_eval_scrcpy_test.mp4")
    cmd = build_scrcpy_cmd(
        scrcpy_bin="scrcpy",
        serial="192.168.1.2:5555",
        out_mp4=out,
        duration_sec=20,
        audio_codec="aac",
        audio_encoder="OMX.google.aac.encoder",
        require_audio=True,
    )
    assert "--no-window" in cmd
    assert "--no-playback" in cmd
    assert "--require-audio" in cmd
    assert "--audio-codec=aac" in cmd
    assert "--audio-encoder=OMX.google.aac.encoder" in cmd
    assert any(c.startswith("--record=") for c in cmd)
    assert "--time-limit=20" in cmd
    assert not any(c.startswith("--audio-source=") for c in cmd)


def test_device_example_defaults_scrcpy(tmp_path: Path):
    example = Path("configs/device.yaml.example")
    assert example.is_file()
    dest = tmp_path / "device.yaml"
    dest.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    cfg = load_config(dest)
    assert cfg.capture.backend == "scrcpy"
    assert cfg.capture.use_scrcpy
    assert cfg.capture.scrcpy_audio_codec == "aac"
    assert cfg.mos.source == "video"
    assert cfg.mos.ignore_non_speech is True
    assert _mos_use_video_deferred(cfg) is True

    cfg.capture.backend = "screenrecord"
    # source=video still defers even without scrcpy
    assert _mos_use_video_deferred(cfg) is True
    cfg.mos.source = "auto"
    assert _mos_use_video_deferred(cfg) is False
    cfg.mos.source = "host_mic"
    assert _mos_use_video_deferred(cfg) is False


def test_wait_scrcpy_started_requires_nonempty_recording(tmp_path, monkeypatch):
    output = tmp_path / "capture.mp4"
    output.touch()
    meta = ScrcpyRecording(str(output), 1, 0, 10, [])
    proc = Mock()
    proc.poll.return_value = None
    sleep = Mock(side_effect=lambda _: output.write_bytes(b"header"))
    monkeypatch.setattr(scrcpy_record.time, "sleep", sleep)

    wait_scrcpy_started(proc, meta)

    sleep.assert_called_once()


def test_wait_scrcpy_started_fails_when_recording_never_begins(tmp_path):
    meta = ScrcpyRecording(str(tmp_path / "capture.mp4"), 1, 0, 10, [])
    proc = Mock()
    proc.poll.return_value = None

    with pytest.raises(ScrcpyError, match="初始化录屏超时"):
        wait_scrcpy_started(proc, meta, timeout_sec=0)

    proc.poll.return_value = proc.returncode = 1
    proc.communicate.return_value = ("", "encoder failed")
    with pytest.raises(ScrcpyError, match="encoder failed"):
        wait_scrcpy_started(proc, meta)


@pytest.mark.parametrize("exit_before_stop,signal_failed", [(False, False), (True, False), (False, True)])
def test_scrcpy_stop_status_for_usable_mp4(tmp_path, monkeypatch, exit_before_stop, signal_failed):
    output = tmp_path / "capture.mp4"
    output.write_bytes(b"recording")
    meta = ScrcpyRecording(str(output), 1, 0, 120, [], stop_early=True)
    proc = Mock(returncode=0)
    proc.poll.return_value = 0 if exit_before_stop else None
    proc.communicate.return_value = ("", "")
    interrupt = Mock(side_effect=OSError("signal failed") if signal_failed else None)
    monkeypatch.setattr(scrcpy_record, "_interrupt_scrcpy", interrupt)
    monkeypatch.setattr(scrcpy_record, "probe_has_audio", Mock(return_value=True))
    result = scrcpy_record.wait_scrcpy_record(proc, meta, timeout_sec=15)
    assert result["ok"]
    assert result["ended_early"] is exit_before_stop
    assert result["stop_requested"] is not (exit_before_stop or signal_failed)
    assert bool(result["stop_warning"]) is (exit_before_stop or signal_failed)
    assert interrupt.call_count == int(not exit_before_stop)
    proc.communicate.assert_called_once_with(timeout=15)


def test_scrcpy_timeout_distinguishes_stop_from_initialization(tmp_path, monkeypatch):
    meta = ScrcpyRecording(str(tmp_path / "capture.mp4"), 1, 0, 83, [], stop_early=True)
    proc = Mock()
    proc.poll.return_value = None
    proc.communicate.side_effect = [subprocess.TimeoutExpired("scrcpy", 15), ("", "")]
    monkeypatch.setattr(scrcpy_record, "_interrupt_scrcpy", Mock())
    with pytest.raises(ScrcpyError, match="已请求停录.*15 秒"):
        scrcpy_record.wait_scrcpy_record(proc, meta, timeout_sec=15)
    proc.kill.assert_called_once_with()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console control events")
def test_agent_worker_can_stop_recorder_in_its_own_console(tmp_path):
    # Use the Agent's process flags in a separate worker. Only replace scrcpy
    # itself so Windows must deliver the real Ctrl+C to the recorder child.
    worker = r'''
import sys
from pathlib import Path
from unittest.mock import patch
from echo_eval.capture import scrcpy_record as capture

out = Path(sys.argv[1])
recorder = """
import signal, sys, time
from pathlib import Path
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
Path(sys.argv[1]).write_bytes(b'ready')
time.sleep(20)
sys.exit(3)
"""
cmd = [sys.executable, "-c", recorder, str(out)]
with patch.object(capture, "build_scrcpy_cmd", return_value=cmd):
    proc, meta = capture.start_scrcpy_record(
        out, serial="test", scrcpy_path=sys.executable, duration_sec=20, stop_early=True,
    )
try:
    capture.wait_scrcpy_started(proc, meta, timeout_sec=5)
    with patch.object(capture, "probe_has_audio", return_value=True):
        result = capture.wait_scrcpy_record(proc, meta, timeout_sec=4)
    assert result["stop_requested"] and result["returncode"] == 0
finally:
    if proc.poll() is None:
        capture.stop_scrcpy_record(proc)
'''
    src = str(Path(scrcpy_record.__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [src, os.getenv("PYTHONPATH")]))}
    result = subprocess.run(
        [sys.executable, "-c", worker, str(tmp_path / "recording.mp4")],
        env=env, capture_output=True, text=True, errors="replace", timeout=25,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr


def test_record_session_passes_resolved_client_to_scrcpy(tmp_path, monkeypatch):
    config_path = tmp_path / "device.json"
    config_path.write_text('{"adb":{"host":"test-device"},"capture":{"backend":"scrcpy"}}', encoding="utf-8")
    config = load_config(config_path)
    config.capture.local_dir = str(tmp_path / "captures")
    adb = Mock(adb_bin=r"D:\platform-tools\adb.exe")
    adb.device_state.return_value = SimpleNamespace(ok=True)
    command = Mock(return_value=SimpleNamespace(pid=12))
    monkeypatch.setattr(scrcpy_record, "resolve_scrcpy_bin", lambda _: "scrcpy")
    monkeypatch.setattr(scrcpy_record.subprocess, "Popen", command)
    monkeypatch.setenv("ADB", r"C:\bundled\adb.exe")

    def finish_recording(_proc, meta, **_kwargs):
        Path(meta.path).write_bytes(b"capture")

    monkeypatch.setattr(screenrecord, "wait_scrcpy_record", finish_recording)
    monkeypatch.setattr(screenrecord, "probe_has_audio", lambda *_args, **_kwargs: True)
    screenrecord.record_session(config, client=adb, extract=False, play_audio=False)

    assert config.adb.adb_path == ""
    assert command.call_args.kwargs["env"]["ADB"] == adb.adb_bin
