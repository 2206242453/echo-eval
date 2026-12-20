import json
import subprocess
import sys
from unittest.mock import Mock

from echo_eval import cloud_agent, cloud_env_check


def test_environment_checks_use_active_config_and_never_record_or_play(tmp_path, monkeypatch):
    config = tmp_path / "desktop-device.json"
    serial = "192.0.2.42:54200"
    config.write_text(json.dumps({
        "adb": {"host": "192.0.2.42", "port": 54200, "adb_path": "site-adb"},
        "capture": {"backend": "screenrecord", "ffmpeg_path": "site-ffmpeg"},
        "run": {"use_text_interface": True},
        "tts": {"backend": "file", "lookup_dir": str(tmp_path)},
        "mos": {"enabled": False},
    }), encoding="utf-8")
    adb_commands, tool_commands = [], []

    def adb_run(args, *, check=True, timeout):
        adb_commands.append(tuple(args))
        assert timeout == 4
        if args == ["version"]:
            return subprocess.CompletedProcess(args, 0, "Android Debug Bridge version 1.0.41\n", "")
        assert not check and args[:2] == ["-s", serial]
        if args[2:] == ["get-state"]:
            return subprocess.CompletedProcess(args, 0, "device\n", "")
        assert args[2:] == ["shell", "command -v screenrecord || which screenrecord"]
        return subprocess.CompletedProcess(args, 0, "/system/bin/screenrecord\n", "")

    def make_adb(_serial, *, adb_path):
        assert adb_path == "site-adb"
        return Mock(run=adb_run, adb_bin=adb_path)

    def execute(args, *, timeout, **_options):
        tool_commands.append(tuple(args))
        assert timeout == 4 and args[1:] == ["-version"]
        return subprocess.CompletedProcess(args, 0, f"{args[0]} version test", "")

    monkeypatch.setattr(cloud_env_check, "AdbClient", make_adb)
    monkeypatch.setattr(cloud_env_check.subprocess, "run", execute)
    monkeypatch.setattr(cloud_env_check, "_resolve_ffprobe", lambda _ffmpeg: "site-ffprobe")
    monkeypatch.setattr(cloud_env_check, "_resolve_ffplay", lambda _ffmpeg: "site-ffplay")

    result = cloud_env_check.inspect_agent_environment(config)
    items = {row["key"]: row for row in result.items}

    assert result.ready_serial == serial
    assert {"python", "config", "adb", "device", "ffmpeg", "ffprobe", "screenrecord", "audio", "tts", "mos"} == items.keys()
    assert "desktop-device.json" in items["config"]["detail"]
    assert all(item["ok"] for item in items.values())
    assert not items["audio"]["required"] and not items["tts"]["required"]
    assert "未实际外放" in items["audio"]["detail"]
    assert "未启动录屏" in items["screenrecord"]["detail"]
    assert adb_commands == [("version",), ("-s", serial, "get-state"),
                            ("-s", serial, "shell", "command -v screenrecord || which screenrecord")]
    assert tool_commands == [("site-ffmpeg", "-version"), ("site-ffprobe", "-version"), ("site-ffplay", "-version")]


def test_environment_report_redacts_tokens_and_bounds_tool_failures(monkeypatch):
    token = "test-token-" + "x" * 40
    monkeypatch.setenv("ECHO_EVAL_AGENT_TOKEN", token)
    assert token not in cloud_env_check._public_detail(token + " \n" + "x" * 900)
    assert len(cloud_env_check._public_detail("x" * 900)) == 400
    monkeypatch.setattr(cloud_env_check.subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("ffmpeg", 4)))
    ok, detail = cloud_env_check._probe_program("ffmpeg", "-version")
    assert not ok and "4 秒" in detail


def test_agent_performs_check_requested_while_device_is_offline(tmp_path, monkeypatch):
    config = tmp_path / "desktop-device.json"
    check_id = "check-123"
    items = [{"key": "device", "label": "S50", "ok": False, "detail": "offline", "required": True}]
    calls = []

    def state(_client):
        return 1, {"ready": False, "envCheckId": check_id} if calls else {"ready": False}

    def post(_client, action, **kwargs):
        calls.append((action, kwargs))
        return {"ok": True}

    def inspect(path):
        assert path == config
        return cloud_env_check.EnvironmentReport(items)

    def stop_after_reports(_client, _revision, _timeout):
        assert len(calls) == 4
        raise KeyboardInterrupt

    monkeypatch.setattr(sys, "argv", ["cloud_agent", "--cloud", "ws://192.0.2.10:8780", "--work", str(tmp_path),
                                      "--config", str(config)])
    monkeypatch.setenv("ECHO_EVAL_AGENT_TOKEN", "test-token-" + "x" * 40)
    monkeypatch.setattr(cloud_agent.CloudClient, "post", post)
    monkeypatch.setattr(cloud_agent.CloudClient, "state", state)
    monkeypatch.setattr(cloud_agent, "check_device_status", lambda _: (False, "device offline", None))
    monkeypatch.setattr(cloud_agent, "inspect_agent_environment", inspect)
    monkeypatch.setattr(cloud_agent, "wait_for_change", stop_after_reports)

    cloud_agent.main()

    assert calls == [
        ("heartbeat", {"deviceOk": False, "detail": "device offline", "s50Ip": None, "envCheckSupported": True,
                       "voiceBatch": cloud_agent.os.name == "nt",
                       "voiceprintBatch": cloud_agent.os.name == "nt" and (cloud_agent.REPO_ROOT / "artifacts" / "voiceprints").is_dir(),
                       "agentTask": True, "agentTaskCoverage": True, "agentTaskOptions": True, "wakeCheckControl": True, "resumableRun": True, "liveExperience": True, "assistantUpdateSupported": True}),
        ("env-check-claim", {"checkId": check_id}),
        ("env-check-finish", {"checkId": check_id, "items": items}),
        ("heartbeat", {"deviceOk": False, "detail": "S50 ADB 未连接，请查看环境检查结果。", "s50Ip": None,
                       "envCheckSupported": True, "voiceBatch": cloud_agent.os.name == "nt",
                                                  "voiceprintBatch": cloud_agent.os.name == "nt" and (cloud_agent.REPO_ROOT / "artifacts" / "voiceprints").is_dir(),
                                                  "agentTask": True, "agentTaskCoverage": True, "agentTaskOptions": True, "wakeCheckControl": True, "resumableRun": True, "liveExperience": True, "assistantUpdateSupported": True}),
    ]


def test_environment_check_does_not_run_when_server_declines_claim(tmp_path, monkeypatch):
    inspector = Mock()
    monkeypatch.setattr(cloud_agent, "inspect_agent_environment", inspector)
    client = Mock()
    client.post.return_value = {"ok": False}

    assert cloud_agent.run_environment_check(client, tmp_path / "device.yaml", "check-123") is None
    client.post.assert_called_once_with("env-check-claim", checkId="check-123")
    inspector.assert_not_called()
