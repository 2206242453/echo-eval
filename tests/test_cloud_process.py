from __future__ import annotations

import errno
import importlib.util
import os
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location("cloud_process", Path(__file__).parents[1] / "scripts" / "cloud_process.py")
assert spec and spec.loader
cloud_process = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cloud_process)


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["node", "cloud-server.mjs"], "web"),
        (["node", "--env-file=../.env", "cloud-server.mjs"], "web"),
        (["node", "--env-file", "../.env", "./cloud-server.mjs"], "web"),
        (["node", "-e", "cloud-server.mjs"], None),
        (["node", "elsewhere.mjs", "cloud-server.mjs"], None),
        (["node", "--env-file=../another.env", "cloud-server.mjs"], None),
    ],
)
def test_web_command_requires_actual_script_argument(tmp_path, args, expected):
    cwd = tmp_path / "web"
    assert cloud_process.command_service(tmp_path, cwd, Path("node"), args) == expected
    assert cloud_process.command_service(tmp_path, tmp_path / "other", Path("node"), args) is None
    assert cloud_process.command_service(tmp_path, cwd, Path("other"), args) is None


@pytest.mark.parametrize("config_name", ["Caddyfile.public-ip", "Caddyfile.https"])
def test_caddy_requires_launcher_command_and_environment(tmp_path, config_name):
    cwd = tmp_path / "web"
    config = tmp_path / "configs" / config_name
    args = ["caddy", "run", "--config", str(config), "--adapter", "caddyfile"]
    assert cloud_process.command_service(tmp_path, cwd, Path("caddy"), args) == "proxy"
    assert cloud_process.command_service(tmp_path, cwd, Path("caddy"), ["caddy", "start", *args[2:]]) is None
    assert cloud_process.command_service(tmp_path, cwd, Path("caddy"), args + ["--resume"]) is None
    other = ["caddy", "run", "--config", str(tmp_path / "other" / config_name), "--adapter", "caddyfile"]
    assert cloud_process.command_service(tmp_path, cwd, Path("caddy"), other) is None

    env = b"\0".join((
        b"ECHO_EVAL_ROOT=" + os.fsencode(tmp_path),
        b"ECHO_EVAL_MODE=cloud",
        b"ECHO_EVAL_CADDY_ADMIN=off",
        b"XDG_DATA_HOME=" + os.fsencode(tmp_path / ".runtime" / "caddy-data"),
    ))
    assert cloud_process.environment_matches("proxy", tmp_path, env)
    assert not cloud_process.environment_matches("proxy", tmp_path, env.replace(b"caddy-data", b"other"))
    assert not cloud_process.environment_matches("proxy", tmp_path, b"")
    assert cloud_process.environment_matches("web", tmp_path, b"")
    assert not cloud_process.environment_matches("web", tmp_path, b"ECHO_EVAL_ROOT=another-checkout")


def test_read_start_time_handles_parens_and_excludes_zombie(tmp_path):
    stat = tmp_path / "stat"
    fields = b" ".join([b"0"] * 18 + [b"314", b"0"])
    stat.write_bytes(b"23 (test ) with spaces) S " + fields)
    assert cloud_process.read_start_time(tmp_path) == 314
    stat.write_bytes(b"23 (test ) with spaces) Z " + fields)
    assert cloud_process.read_start_time(tmp_path) is None


def test_signal_checks_same_identity_and_fallback_is_graceful(tmp_path, monkeypatch):
    original = cloud_process.ProcessIdentity("web", 1)
    reused = cloud_process.ProcessIdentity("web", 2)
    pending = cloud_process.Process(34, original, None)
    signals = []
    monkeypatch.setattr(cloud_process.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(cloud_process, "identify", lambda *_: reused)
    cloud_process.send_if_owned(tmp_path, tmp_path, pending, cloud_process.signal.SIGTERM)
    assert signals == []

    monkeypatch.setattr(cloud_process, "identify", lambda *_: original)
    cloud_process.send_if_owned(tmp_path, tmp_path, pending, 9)
    assert signals == []
    cloud_process.send_if_owned(tmp_path, tmp_path, pending, cloud_process.signal.SIGTERM)
    assert signals == [(34, cloud_process.signal.SIGTERM)]


def test_stop_escalates_only_pinned_process_and_closes_descriptor(tmp_path, monkeypatch):
    for pid in ("17", "21", "29"):
        (tmp_path / pid).mkdir()
    identities = {
        "17": cloud_process.ProcessIdentity("web", 10),
        "21": cloud_process.ProcessIdentity("proxy", 11),
    }
    descriptor = os.open(__file__, os.O_RDONLY)
    received = []
    monkeypatch.setattr(cloud_process, "identify", lambda _, path: identities.get(path.name))
    monkeypatch.setattr(cloud_process, "open_pidfd", lambda pid: descriptor if pid == 17 else None)
    monkeypatch.setattr(cloud_process, "send_if_owned", lambda _, __, process, sig: received.append((process.pid, sig)))
    monkeypatch.setattr(cloud_process, "wait_for_exit", lambda _, pending, timeout: pending if timeout == 6 else [])
    monkeypatch.setattr(cloud_process.signal, "SIGKILL", 9, raising=False)

    cloud_process.stop(tmp_path, tmp_path)

    assert set(received[:2]) == {(17, cloud_process.signal.SIGTERM), (21, cloud_process.signal.SIGTERM)}
    assert received[2:] == [(17, cloud_process.signal.SIGKILL)]
    with pytest.raises(OSError) as error:
        os.fstat(descriptor)
    assert error.value.errno == errno.EBADF
