import json
import os
import shutil
import subprocess
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from echo_eval.config import load_config
from echo_eval import desktop_runtime
from echo_eval.desktop_settings import (
    DesktopSettings,
    desktop_device_config,
    load_desktop_settings,
    save_desktop_settings,
)


TOKEN = "test-only-" + "a" * 35
SAMPLE = DesktopSettings(" s50-cloud.example:8744 ", " field-1 ", TOKEN, " 192.0.2.10 ")


def make_baseline(tmp_path, name="device.yaml"):
    configs = tmp_path / "configs"
    configs.mkdir()
    path = configs / name
    path.write_text(
        'adb:\n  host: "192.0.2.4"\n  serial: "192.0.2.5:12345"\n  adb_path: "adb-lab.exe"\n'
        'capture:\n  fps: 3\n  backend: screenrecord\n  ffmpeg_path: "ffmpeg-lab.exe"\n'
        '  scrcpy_path: "scrcpy-lab.exe"\n',
        encoding="utf-8",
    )
    return path


def test_example_does_not_prefill_an_s50_address(tmp_path):
    make_baseline(tmp_path, "device.yaml.example")
    settings = load_desktop_settings(tmp_path)
    assert settings.device_host == ""
    assert settings.device_port == 5555
    assert settings.cloud_address == ""
    assert settings.ffmpeg_path == "ffmpeg-lab.exe"


@pytest.mark.parametrize(("field", "value", "message"), [
    ("cloud_address", "root@example.com", "云端地址"),
    ("cloud_address", "ws://example.com:99999", "云端地址"),
    ("cloud_address", "ws://example.com/another-path", "云端地址"),
    ("agent_id", "field agent", "Agent ID"),
    ("token", "short", "Agent 令牌"),
    ("device_host", "192.0.2.10:5555", "S50 地址"),
    ("device_port", 0, "S50 端口"),
    ("device_port", 5555.5, "S50 端口"),
])
def test_invalid_settings_are_rejected_before_writing(tmp_path, field, value, message):
    with pytest.raises(ValueError, match=message):
        save_desktop_settings(tmp_path, replace(SAMPLE, **{field: value}))
    assert not (tmp_path / ".runtime").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_encrypt_and_load_settings_without_overwriting_original_config(tmp_path):
    baseline = make_baseline(tmp_path)
    original_bytes = baseline.read_bytes()
    inherited = load_desktop_settings(tmp_path)
    assert (inherited.device_host, inherited.device_port) == ("192.0.2.5", 12345)
    settings = replace(SAMPLE, device_port=" 5556 ", adb_path=inherited.adb_path, ca_file=" lab-root.crt ",
                       dialogue_case_video=False, dialogue_reply_quiet_sec=8,
                       ffmpeg_path=inherited.ffmpeg_path, scrcpy_path=inherited.scrcpy_path)
    normalized = save_desktop_settings(tmp_path, settings)
    assert normalized.cloud_address == "wss://s50-cloud.example:8744"
    assert normalized.ca_file == "lab-root.crt"
    assert normalized.agent_id == "field-1"
    assert normalized.device_port == 5556
    assert load_desktop_settings(tmp_path) == normalized
    saved = (tmp_path / ".runtime" / "desktop-settings.json").read_text(encoding="utf-8")
    assert TOKEN not in saved
    assert TOKEN not in repr(normalized)
    assert "encrypted_token" in json.loads(saved)
    derived_path = desktop_device_config(tmp_path)
    assert TOKEN not in derived_path.read_text(encoding="utf-8")
    derived = load_config(derived_path)
    assert (derived.capture.dialogue_case_video, derived.capture.dialogue_reply_quiet_sec) == (False, 8)
    assert derived.adb.serial is None
    assert derived.adb.resolved_serial == "192.0.2.10:5556"
    assert derived.adb.adb_path == "adb-lab.exe"
    assert derived.capture.backend == "screenrecord"
    assert derived.capture.fps == 3
    assert derived.capture.ffmpeg_path == "ffmpeg-lab.exe"
    assert derived.capture.scrcpy_path == "scrcpy-lab.exe"
    assert baseline.read_bytes() == original_bytes


def test_desktop_only_overrides_agent_ca_when_selected(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_EVAL_CA_FILE", "environment.crt")
    monkeypatch.setattr(desktop_runtime, "save_desktop_settings", lambda _root, settings: settings)
    monkeypatch.setattr(desktop_runtime, "desktop_device_config", lambda root: root / "device.json")
    launch = Mock(return_value=SimpleNamespace(poll=lambda: 0))
    monkeypatch.setattr(desktop_runtime.subprocess, "Popen", launch)
    controller = desktop_runtime.AgentController(tmp_path)
    controller.start(SAMPLE)
    assert launch.call_args.kwargs["env"]["ECHO_EVAL_CA_FILE"] == "environment.crt"
    controller.start(replace(SAMPLE, ca_file="chosen.crt"))
    assert launch.call_args.kwargs["env"]["ECHO_EVAL_CA_FILE"] == "chosen.crt"
    assert os.environ["ECHO_EVAL_CA_FILE"] == "environment.crt"


@pytest.mark.skipif(os.name != "nt", reason="Export-Clixml uses Windows DPAPI")
def test_imports_existing_powershell_credential(tmp_path):
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if powershell is None:
        pytest.skip("PowerShell unavailable")
    baseline = make_baseline(tmp_path)
    runtime = baseline.parent.parent / ".runtime"
    runtime.mkdir()
    script = (
        "$ErrorActionPreference = 'Stop'; $secret = [System.Security.SecureString]::new(); "
        "foreach ($char in $env:ECHO_EVAL_TEST_TOKEN.ToCharArray()) { $secret.AppendChar($char) }; "
        "$settings = [pscustomobject]@{Server = 'http://cloud.example'; ServerPort = 8780; "
        "Credential = [pscredential]::new('legacy-agent', $secret)}; "
        "$settings | Export-Clixml -LiteralPath 'agent-settings.xml'"
    )
    subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                   env={**os.environ, "ECHO_EVAL_TEST_TOKEN": TOKEN}, cwd=runtime, check=True, capture_output=True)
    settings = load_desktop_settings(tmp_path)
    assert settings.cloud_address == "ws://cloud.example"
    assert settings.agent_id == "legacy-agent"
    assert settings.token == TOKEN
    assert not (runtime / "desktop-settings.json").exists()


def test_restarting_agent_displays_only_current_session_log(tmp_path, monkeypatch):
    pytest.importorskip("tkinter")
    from echo_eval.agent_gui import AgentDesktop

    settings = replace(SAMPLE, cloud_address="ws://cloud.example:8744", agent_id="field-1")
    monkeypatch.setattr(desktop_runtime, "save_desktop_settings", lambda _root, settings: settings)
    monkeypatch.setattr(desktop_runtime, "desktop_device_config", lambda root: root / "device.json")
    monkeypatch.setattr(desktop_runtime.subprocess, "Popen", Mock(return_value=SimpleNamespace(poll=lambda: 0)))
    controller = desktop_runtime.AgentController(tmp_path)
    desktop = AgentDesktop.__new__(AgentDesktop)
    desktop.controller = controller
    desktop.log_version = None
    desktop.log = Mock()
    desktop.log.yview.return_value = (0.2, 0.5)

    controller.start(settings)
    old_log = controller.log_path
    old_log.write_text("旧日志\n", encoding="utf-8")
    desktop._read_log()
    desktop.log.insert.assert_called_once_with("end", "旧日志\n")

    controller.start(settings)
    new_log = controller.log_path
    new_log.write_text("新日志\n", encoding="utf-8")
    old_stat = old_log.stat()
    os.utime(new_log, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    desktop._read_log()

    assert old_log.read_text(encoding="utf-8") == "旧日志\n"
    assert new_log != old_log
    desktop.log.delete.assert_called_with("1.0", "end")
    desktop.log.insert.assert_called_with("end", "新日志\n")
    assert desktop.log.see.call_count == 2
