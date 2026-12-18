import hashlib
import io
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import URLError

import pytest

from echo_eval import cloud_agent
from echo_eval.assistant_update import MAX_APK_BYTES, PACKAGE, perform_update
from echo_eval.device.adb import AdbTimeoutError


def package(manifest=True):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        if manifest:
            archive.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00manifest")
        archive.writestr("classes.dex", b"test")
    return data.getvalue()


def setup_update(data=None):
    if data is None:
        data = package()
    ip = "192.168.8.100"
    job = dict(id="update", claimId="ticket", s50Ip=ip, size=len(data), sha256=hashlib.sha256(data).hexdigest())
    client = Mock()
    client.download.side_effect = lambda job, kind, path: path.write_bytes(data)
    client.post.return_value = {"ok": True}
    adb = Mock(serial=ip + ":5555")
    adb.device_state.return_value = SimpleNamespace(serial=adb.serial, ok=True)
    adb.shell.return_value = subprocess.CompletedProcess([], 0, "package:/data/app/base.apk")
    adb.run.side_effect = [
        subprocess.CompletedProcess([], 0, b"Performing Streamed Install\r\nSuccess\r\n", b""),
        subprocess.CompletedProcess([], 0, b"  versionName=2.5.0\r\n", b""),
    ]
    return client, job, adb, ip, Mock()


def test_update_uses_selected_device_and_fixed_package_then_cleans_file():
    args = setup_update()
    client, job, adb, *_ = args
    status, message = perform_update(*args)
    assert status == "completed" and "2.5.0" in message
    apk = client.download.call_args.args[-1]
    client.download.assert_called_once_with(job, "assistant-apk", apk)
    client.post.assert_called_once_with("assistant-install", id="update", claimId="ticket")
    adb.shell.assert_called_once_with("pm path " + PACKAGE, timeout=5, check=False)
    assert adb.run.call_args_list[0].args[0] == [
        "-s", adb.serial, "install", "-r", "--pkg", "com.huawei.aisf.voiceassistant", str(apk),
    ]
    assert not apk.parent.exists()


@pytest.mark.parametrize("invalid", ["ip", "size", "sha", "zip", "manifest", "offline", "serial", "missing", "expired", "network"])
def test_invalid_or_unconfirmed_update_never_installs(invalid):
    args = setup_update({"zip": b"not an apk", "manifest": package(False)}.get(invalid))
    client, job, adb, *_ = args
    if invalid == "ip":
        job["s50Ip"] = "192.168.8.101"
    if invalid == "size":
        job["size"] = MAX_APK_BYTES + 1
    if invalid == "sha":
        job["sha256"] = "0" * 64
    if invalid == "offline":
        adb.device_state.return_value.ok = False
    if invalid == "serial":
        adb.device_state.return_value.serial = "other"
    if invalid == "missing":
        adb.shell.return_value.stdout = ""
    if invalid == "expired":
        client.post.return_value = {"ok": False}
    if invalid == "network":
        client.download.side_effect = URLError("network")
    assert perform_update(*args)[0] == "failed"
    adb.run.assert_not_called()
    if invalid in ("size", "ip"):
        client.download.assert_not_called()
    else:
        assert not client.download.call_args.args[-1].exists()


@pytest.mark.parametrize("output,status,detail", [
    (b"Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]", "failed", "签名"),
    (b"Failure [INSTALL_FAILED_VERSION_DOWNGRADE]", "failed", "低于"),
    (b"Failure [INSTALL_FAILED_INVALID_APK: inconsistent with com.other]", "failed", "包名"),
    (b"Error: Unknown option: --pkg", "failed", "不支持"),
    (b"error: device offline", "unknown", "核实"),
    (None, "unknown", "180"),
])
def test_install_error_never_replays_or_uninstalls(output, status, detail):
    args = setup_update()
    adb = args[2]
    adb.run.side_effect = [subprocess.CompletedProcess([], 1, b"", output) if output else AdbTimeoutError("timeout")]
    result, message = perform_update(*args)
    assert result == status and detail in message
    assert adb.run.call_count == 1


def test_only_receipt_is_retried(monkeypatch):
    client, job, adb, *_ = setup_update()
    client.post.side_effect = [{"update": job}, URLError("lost reply"), {"ok": True}]
    settings = SimpleNamespace(adb=SimpleNamespace(resolved_serial=adb.serial, adb_path=None))
    monkeypatch.setattr(cloud_agent, "load_config", lambda path: settings)
    monkeypatch.setattr(cloud_agent, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(cloud_agent, "publish_status", Mock())
    monkeypatch.setattr(cloud_agent.time, "sleep", Mock())
    execute = Mock(return_value=("completed", "ok"))
    monkeypatch.setattr(cloud_agent, "perform_update", execute)
    cloud_agent.run_assistant_update(client, Path("test.yaml"), job["id"])
    execute.assert_called_once()
    assert [c.args[0] for c in client.post.call_args_list] == ["assistant-claim", "assistant-finish", "assistant-finish"]
    assert client.post.call_args_list[-1] == client.post.call_args_list[-2]
