import json
import sys
from contextlib import ExitStack, nullcontext
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from echo_eval import cloud_agent
from echo_eval.cloud_transport import CloudResponseError
from echo_eval.device.adb import AdbError, DeviceState


def test_agent_claims_after_websocket_notification(tmp_path, monkeypatch):
    origin = "ws://192.0.2.10:8780"
    agent_id = "s50-site"
    token = "test-token-" + "0" * 32
    claims = []

    def claim(client, action, **payload):
        assert client.transport.endpoint == origin + "/ws/agent"
        assert client.transport.headers == {"Authorization": f"Bearer {token}", "X-Echo-Agent": agent_id}
        claims.append((action, payload))
        if action == "claim":
            raise KeyboardInterrupt
        return {"ok": True}

    monkeypatch.setattr(sys, "argv", ["cloud_agent", "--cloud", origin, "--work", str(tmp_path)])
    monkeypatch.setenv("ECHO_EVAL_AGENT_ID", agent_id)
    monkeypatch.setenv("ECHO_EVAL_AGENT_TOKEN", token)
    monkeypatch.setattr(cloud_agent, "check_device_status", lambda _: (True, "device ready", "192.0.2.42"))
    monkeypatch.setattr(cloud_agent.CloudClient, "post", claim)
    monkeypatch.setattr(cloud_agent.CloudClient, "state", lambda _: (1, {"ready": bool(claims)}))

    cloud_agent.main()

    assert claims == [(action, {"deviceOk": True, "detail": "device ready", "s50Ip": "192.0.2.42",
                                "envCheckSupported": True, "voiceBatch": cloud_agent.os.name == "nt",
                                                           "voiceprintBatch": cloud_agent.os.name == "nt" and (cloud_agent.REPO_ROOT / "artifacts" / "voiceprints").is_dir(),
                                                           "agentTask": True, "agentTaskCoverage": True, "agentTaskOptions": True, "wakeCheckControl": True, "resumableRun": True, "liveExperience": True, "assistantUpdateSupported": True})
                      for action in ("heartbeat", "claim")]


@pytest.mark.parametrize(("serial", "expected_ip"), [
    ("192.0.2.42:5555", "192.0.2.42"),
    ("[2001:0db8::2]:5555", "2001:db8::2"),
    ("[fe80::21%en0]:5555", "fe80::21"),
    ("127.0.0.1:5555", None),
    ("s50.local:5555", None),
    ("device-usb-id", None),
])
def test_agent_uses_only_confirmed_ip_literal_from_ready_adb_device(monkeypatch, serial, expected_ip):
    adb = SimpleNamespace(device_state=lambda: DeviceState(serial=serial, state="device"))
    monkeypatch.setattr(cloud_agent, "AdbClient", lambda *_args, **_options: adb)
    config = cloud_agent.REPO_ROOT / "configs" / "device.yaml.example"

    ok, detail, ip = cloud_agent.check_device_status(config)

    assert ok is True
    assert ip == expected_ip
    assert cloud_agent.check_device(config) == (ok, detail)


def test_agent_reports_the_ready_state_returned_by_adb_reconnect(monkeypatch):
    probes = iter([None])
    device_ip = "192.0.2.42"
    adb = SimpleNamespace(device_state=lambda: next(probes),
                          connect=lambda **_options: DeviceState(serial=f"{device_ip}:5555", state="device"))
    monkeypatch.setattr(cloud_agent, "AdbClient", lambda *_args, **_options: adb)
    config = cloud_agent.REPO_ROOT / "configs" / "device.yaml.example"

    assert cloud_agent.check_device_status(config) == (True, "现场 S50 ADB 检查完成", device_ip)


def test_agent_clears_address_and_logs_detail_when_adb_cannot_reconnect(monkeypatch, capsys):
    def failed_connect(**_options):
        raise AdbError("mock connection error")

    adb = SimpleNamespace(device_state=lambda: DeviceState(serial="192.0.2.42:5555", state="offline"),
                          connect=failed_connect)
    monkeypatch.setattr(cloud_agent, "AdbClient", lambda *_args, **_options: adb)
    config = cloud_agent.REPO_ROOT / "configs" / "device.yaml.example"

    assert cloud_agent.check_device_status(config) == (False, "现场设备不可用 (AdbError)", None)
    assert "mock connection error" in capsys.readouterr().out


def test_startup_adb_failure_recovers_in_same_session(tmp_path, monkeypatch):
    origin = "ws://192.0.2.10:8780"
    device_ip = "192.0.2.42"
    statuses = iter([(False, "ADB 正在启动", None), (True, "已连接", device_ip)])
    reports = []
    now = 0.0

    def post(_client, action, **payload):
        assert action == "heartbeat"
        reports.append(payload)
        return {"ok": True}

    def wait(_client, _revision, timeout):
        nonlocal now
        if len(reports) == 2:
            raise KeyboardInterrupt
        assert timeout == 3
        now += timeout

    monkeypatch.setattr(sys, "argv", ["cloud_agent", "--cloud", origin, "--work", str(tmp_path)])
    monkeypatch.setenv("ECHO_EVAL_AGENT_TOKEN", "test-token-" + "0" * 32)
    monkeypatch.setattr(cloud_agent, "check_device_status", lambda _path: next(statuses))
    monkeypatch.setattr(cloud_agent.CloudClient, "state", lambda _client: (1, {"ready": False}))
    monkeypatch.setattr(cloud_agent.CloudClient, "post", post)
    monkeypatch.setattr(cloud_agent, "wait_for_change", wait)
    monkeypatch.setattr(cloud_agent.time, "monotonic", lambda: now)

    cloud_agent.main()

    assert reports == [
        {"deviceOk": False, "detail": "ADB 正在启动", "s50Ip": None, "envCheckSupported": True,
         "voiceBatch": cloud_agent.os.name == "nt",
         "voiceprintBatch": cloud_agent.os.name == "nt" and (cloud_agent.REPO_ROOT / "artifacts" / "voiceprints").is_dir(),
         "agentTask": True, "agentTaskCoverage": True, "agentTaskOptions": True, "wakeCheckControl": True, "resumableRun": True, "liveExperience": True, "assistantUpdateSupported": True},
        {"deviceOk": True, "detail": "已连接", "s50Ip": device_ip, "envCheckSupported": True,
         "voiceBatch": cloud_agent.os.name == "nt",
         "voiceprintBatch": cloud_agent.os.name == "nt" and (cloud_agent.REPO_ROOT / "artifacts" / "voiceprints").is_dir(),
         "agentTask": True, "agentTaskCoverage": True, "agentTaskOptions": True, "wakeCheckControl": True, "resumableRun": True, "liveExperience": True, "assistantUpdateSupported": True},
    ]


def test_active_worker_reports_offline_s50_without_reconnecting(tmp_path, monkeypatch):
    class Worker:
        returncode = None

        def poll(self):
            return self.returncode

    class Client:
        def state(self):
            return 1, {"jobId": "job_test", "command": None}

        def post(self, action, **payload):
            if action == "heartbeat":
                messages.append(payload)
                worker.returncode = 0
            return {}

    def get_state(args, *, check, timeout):
        assert args == ["-s", "192.0.2.42:5555", "get-state"]
        assert not check
        assert timeout == 3
        return SimpleNamespace(returncode=1, stdout="offline")

    worker = Worker()
    messages = []
    (tmp_path / "device.json").write_text('{"adb":{"host":"192.0.2.42"}}', encoding="utf-8")
    adb = SimpleNamespace(serial="192.0.2.42:5555", run=get_state)
    monkeypatch.setattr(cloud_agent, "AdbClient", lambda *_args, **_options: adb)
    monkeypatch.setattr(cloud_agent, "HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(cloud_agent, "wait_for_change", lambda *_args: None)
    job = {"id": "job_test", "claimId": "test"}

    assert cloud_agent.monitor_worker(Client(), job, tmp_path, worker, set()) is False
    assert messages == [{"deviceOk": False, "detail": "S50 ADB 未连接", "s50Ip": None, "envCheckSupported": True,
                         "voiceBatch": cloud_agent.os.name == "nt",
                         "voiceprintBatch": cloud_agent.os.name == "nt" and (cloud_agent.REPO_ROOT / "artifacts" / "voiceprints").is_dir(),
                         "agentTask": True, "agentTaskCoverage": True, "agentTaskOptions": True, "wakeCheckControl": True, "resumableRun": True, "liveExperience": True, "assistantUpdateSupported": True}]


def test_resumable_worker_waits_past_90_seconds_for_exact_claim_without_relaunch(tmp_path, monkeypatch):
    job = {"id": "job_test", "claimId": "claim-1", "attempt": 1, "taskType": "sec-control", "resumableRun": True}
    worker = SimpleNamespace(returncode=None)
    worker.poll = lambda: worker.returncode
    pause = tmp_path / "pause"
    clock = 0
    reattached = []

    class Client:
        def state(self):
            # A WebSocket status notification alone cannot resume the worker.
            return 1, {"jobId": job["id"], "command": None}

        def post(self, action, **payload):
            assert action == "confirm-run"
            assert payload == {"id": job["id"], "claimId": job["claimId"], "attempt": 1}
            if clock == 2:
                raise CloudResponseError("/api/agent", 409, {"code": "connection_stale"})
            if clock == 90:
                # A different attempt might already exist remotely. No command in
                # this reply can affect the current worker.
                return {"ok": True, **payload, "attempt": 2, "command": "stop"}
            if 0 < clock < 92:
                raise TimeoutError("测试连接中断")
            return {"ok": True, **payload, "command": None}

        def close(self):
            reattached.append(clock)

    def wait(_client, _revision, timeout):
        nonlocal clock
        assert pause.exists() is (0 < clock < 92)
        assert worker.poll() is None
        if clock == 92:
            worker.returncode = 0
        clock += timeout

    monkeypatch.setattr(cloud_agent.time, "monotonic", lambda: clock)
    monkeypatch.setattr(cloud_agent, "wait_for_change", wait)
    monkeypatch.setattr(cloud_agent, "send_resumable_progress", lambda *_args: None)
    monkeypatch.setattr(cloud_agent, "upload_resumable_case", lambda *_args: set())
    monkeypatch.setattr(cloud_agent, "stopped_process", lambda _worker: pytest.fail("同一执行器必须保留"))

    assert cloud_agent.monitor_worker(Client(), job, tmp_path, worker, set()) is False
    assert reattached == [2]
    assert clock >= 92


def test_resumable_worker_checks_control_while_progress_and_evidence_are_in_flight(tmp_path, monkeypatch):
    job = {"id": "job_test", "claimId": "claim-1", "attempt": 1, "resumableRun": True}
    worker = SimpleNamespace(returncode=None)
    worker.poll = lambda: worker.returncode
    pause = tmp_path / "pause"
    progress_started, media_started, release = Event(), Event(), Event()
    calls = []
    clock = 0.0
    cleanup = []

    class Client:
        def state(self):
            return 1, {"jobId": job["id"], "command": None}

        def post(self, action, **payload):
            assert action == "confirm-run"
            command = {0: None, 2: "pause", 4: None, 6: "stop"}[clock]
            calls.append(command)
            if clock == 2:
                assert progress_started.is_set() and media_started.is_set()
                assert not release.is_set()
                release.set()
            return {"ok": True, **payload, "command": command}

    def wait(_client, _revision, timeout):
        nonlocal clock
        if clock == 0:
            assert progress_started.wait(4) and media_started.wait(4)
        assert pause.exists() is (clock == 2)
        clock += timeout

    def fail_transfer(started):
        started.set()
        assert release.wait(4)
        raise TimeoutError("测试上传超时")

    def stop(current):
        assert current is worker
        assert calls == [None, "pause", None, "stop"]
        current.returncode = 2
        cleanup.append("stopped")

    monkeypatch.setattr(cloud_agent.time, "monotonic", lambda: clock)
    monkeypatch.setattr(cloud_agent, "wait_for_change", wait)
    monkeypatch.setattr(cloud_agent, "send_resumable_progress", lambda *_args: fail_transfer(progress_started))
    monkeypatch.setattr(cloud_agent, "upload_resumable_case", lambda *_args: fail_transfer(media_started))
    monkeypatch.setattr(cloud_agent, "stopped_process", stop)
    monkeypatch.setattr(cloud_agent, "cleanup_case_apps", lambda _: cleanup.append("cleaned"))
    assert cloud_agent.monitor_worker(Client(), job, tmp_path, worker, set()) is True
    assert cleanup == ["stopped", "cleaned"]


@pytest.mark.parametrize("latest_state", [{}, {"jobId": "job_test", "command": "stop"}])
def test_resumable_worker_keeps_pause_on_newer_disconnect_or_stop(tmp_path, monkeypatch, latest_state):
    job = {"id": "job_test", "claimId": "claim-1", "attempt": 1, "resumableRun": True}
    worker = SimpleNamespace(returncode=None)
    worker.poll = lambda: worker.returncode
    pause = tmp_path / "pause"
    clock = 0
    state = (1, {"jobId": job["id"], "command": None})

    class Client:
        def state(self):
            return state

        def post(self, action, **payload):
            nonlocal state
            assert action == "confirm-run"
            if clock == 0:
                # The previous confirmation is overtaken before the caller
                # can act. Even an available socket cannot clear the pause.
                state = 2, latest_state
            return {"ok": True, **payload, "command": None}

    def wait(_client, _revision, timeout):
        nonlocal clock, state
        assert pause.exists() is (clock == 0)
        if clock == 0:
            state = 3, {"jobId": job["id"], "command": None}
        else:
            worker.returncode = 0
        clock += timeout

    monkeypatch.setattr(cloud_agent.time, "monotonic", lambda: clock)
    monkeypatch.setattr(cloud_agent, "wait_for_change", wait)
    monkeypatch.setattr(cloud_agent, "send_resumable_progress", lambda *_args: None)
    monkeypatch.setattr(cloud_agent, "upload_resumable_case", lambda *_args: set())
    monkeypatch.setattr(cloud_agent, "stopped_process", lambda _worker: pytest.fail("需要确认停止指令"))
    assert cloud_agent.monitor_worker(Client(), job, tmp_path, worker, set()) is False


def test_resumable_worker_stops_when_claim_is_revoked(tmp_path, monkeypatch):
    job = {"id": "job_test", "claimId": "claim-1", "attempt": 1, "resumableRun": True}
    worker = SimpleNamespace(poll=lambda: None)
    client = SimpleNamespace(state=lambda: (1, {"jobId": job["id"]}))
    stopped = []

    def post(action, **_payload):
        assert action == "confirm-run"
        raise CloudResponseError("/api/agent", 409, {"code": "claim_lost"})

    client.post = post
    monkeypatch.setattr(cloud_agent, "stopped_process", stopped.append)
    with pytest.raises(CloudResponseError) as raised:
        cloud_agent.monitor_worker(client, job, tmp_path, worker, set())
    assert cloud_agent.terminal_cloud_error(raised.value)
    assert stopped == [worker]
    assert (tmp_path / "pause").exists()


@pytest.mark.parametrize(("negotiated", "command"), [(False, "pause"), (True, "pause"), (True, None)])
def test_worker_start_checks_pause_before_launch(tmp_path, monkeypatch, negotiated, command):
    class Client:
        def download(self, job, kind, dest):
            assert kind == "dataset"
            dest.write_text("case_id\ntest\n", encoding="utf-8")

        def post(self, action, **payload):
            assert action == ("confirm-run" if negotiated else "progress")
            return {**payload, "ok": True, "command": command}

    marker = tmp_path / "active.json"
    job = {"id": "job_test", "extension": ".csv", "claimId": "test", "backend": "mock",
           "attempt": 1, "resumableRun": negotiated,
           "caseIds": ["含逗号,用例", "case-two"],
           "params": {"use_text_interface": True}}
    launched = object()

    def popen(args, *, env, **kwargs):
        assert (tmp_path / "pause").exists()
        assert cloud_agent.read_json(marker)["state"] == "executing"
        assert args[-2:] == ["--case-ids-file", str(tmp_path / "case-ids.json")]
        assert json.loads((tmp_path / "case-ids.json").read_text(encoding="utf-8")) == job["caseIds"]
        assert env["ECHO_EVAL_APP_CLEANUP_FILE"] == str(tmp_path / "case-apps.json")
        return launched

    monkeypatch.setattr(cloud_agent.subprocess, "Popen", popen)
    config = cloud_agent.REPO_ROOT / "configs" / "device.yaml.example"
    with ExitStack() as resources:
        assert cloud_agent.start_worker(Client(), job, tmp_path, config, marker, resources=resources) is launched


@pytest.mark.parametrize(("params", "uses_relay"), [
    ({}, False),
    ({"wake_check_enabled": False}, False),
    ({"wake_check_enabled": True}, True),
    ({"wake_check_enabled": True, "wake_enabled": False}, False),
    ({"wake_check_enabled": True, "use_text_interface": True}, False),
])
def test_mock_job_uses_cloud_model_only_for_enabled_wake_check(tmp_path, monkeypatch, params, uses_relay):
    marker = tmp_path / "active.json"
    job = {"id": "job_test", "taskType": "sec-control", "extension": ".csv", "claimId": "test",
           "attempt": 1, "backend": "mock", "params": params}
    worker = SimpleNamespace(returncode=0)
    relay = ("http://127.0.0.1:1/v1", "temporary-key")
    selected = []
    model_requests = []

    def request(method, path, *, body, timeout):
        model_requests.append((method, path, body))
        return {"choices": []}

    class Client(cloud_agent.CloudClient):
        def post(self, action, **payload):
            if action == "finish":
                assert payload["exitCode"] == 0, payload.get("error")
            return {}

        def download(self, job, kind, dest=None):
            if kind == "dataset":
                dest.write_text("case_id\ntest\n", encoding="utf-8")
            return {}

    def local_proxy(*_args):
        selected.append(relay)
        return nullcontext(relay)

    def launch(args, *, env, **_kwargs):
        assert args[-2:] == ["--backend", "mock"]
        override = cloud_agent.read_json(marker.parent / job["id"] / "1" / "device.json")
        assert override["run"].get("wake_check_enabled") is params.get("wake_check_enabled")
        if uses_relay:
            profile = cloud_agent.read_json(Path(env["VL_EVAL_CONFIG"]))["models"]["vl_eval"]
            assert profile["base_url"] == relay[0]
            body = {"messages": [{"role": "user", "content": "verify wake"}]}
            assert client.model(job, body) == {"choices": []}
            assert "profile" not in body
        else:
            assert not selected
        return worker

    monkeypatch.delenv("VL_EVAL_CONFIG", raising=False)
    client = Client("ws://192.0.2.10", "s50-site", "test-token")
    monkeypatch.setattr(client.transport, "request", request)
    monkeypatch.setattr(cloud_agent, "local_model_proxy", local_proxy)
    monkeypatch.setattr(cloud_agent.subprocess, "Popen", launch)
    monkeypatch.setattr(cloud_agent, "monitor_worker", lambda *_args: False)
    monkeypatch.setattr(cloud_agent, "upload_results", lambda *_args, **_kwargs: set())

    config = cloud_agent.REPO_ROOT / "configs" / "device.yaml.example"
    cloud_agent.run_claim(client, {"job": job, "state": "claimed"}, marker, config, recover=False)

    expected = [("POST", "/api/agent/model/job_test/test/chat/completions",
                 {"profile": "wake", "messages": [{"role": "user", "content": "verify wake"}]})]
    assert selected == ([relay] if uses_relay else [])
    assert model_requests == (expected if uses_relay else [])


@pytest.mark.parametrize(("text_mode", "prefer_library"), [(False, True), (False, False), (True, True)])
def test_claim_prepares_dataset_and_wake_without_eager_tts_sync(tmp_path, monkeypatch, text_mode, prefer_library):
    downloads = []
    marker = tmp_path / "active.json"
    job = {"id": "job_test", "attempt": 1, "claimId": "test", "taskType": "sec-control",
           "extension": ".csv", "backend": "mock",
           "params": {"use_text_interface": text_mode, "tts_prefer_library": prefer_library, "wake_enabled": True}}
    folder = tmp_path / job["id"] / "1"
    should_fetch_tts = not text_mode and prefer_library
    expected_startup = [("dataset", "")] if text_mode else [("dataset", ""), ("wake", ""), ("wake", "test.wav")]
    worker = SimpleNamespace(returncode=0)
    child_env = {}

    class Client:
        def download(self, _job, kind, dest=None, name=""):
            downloads.append((kind, name))
            if kind == "wake" and dest is None:
                return {"files": ["test.wav"]}
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"fixture")
            return {}

        def post(self, action, **payload):
            if action == "finish":
                assert payload.get("exitCode") == 0, payload.get("error")
            return {}

    def launch(_args, *, env, **_kwargs):
        assert downloads == expected_startup
        assert "ECHO_EVAL_AGENT_TOKEN" not in env
        assert ("ECHO_EVAL_TTS_FETCH_URL" in env) is should_fetch_tts
        assert ("ECHO_EVAL_TTS_FETCH_TOKEN" in env) is should_fetch_tts
        assert cloud_agent.read_json(folder / "device.json")["tts"]["library_dir"] == str(folder / "tts")
        child_env.update(env)
        return worker

    def monitor(*_args):
        assert downloads == expected_startup
        if should_fetch_tts:
            request = Request(
                child_env["ECHO_EVAL_TTS_FETCH_URL"], data=b'{"name":"case.wav"}',
                headers={"Authorization": f"Bearer {child_env['ECHO_EVAL_TTS_FETCH_TOKEN']}"},
            )
            with build_opener(ProxyHandler({})).open(request, timeout=2) as response:
                assert response.status == 204
            assert (folder / "tts" / "case.wav").read_bytes() == b"fixture"
        return False

    monkeypatch.setenv("ECHO_EVAL_AGENT_TOKEN", "test-only")
    monkeypatch.setattr(cloud_agent.subprocess, "Popen", launch)
    monkeypatch.setattr(cloud_agent, "monitor_worker", monitor)
    monkeypatch.setattr(cloud_agent, "upload_results", lambda *_args, **_kwargs: set())
    config = cloud_agent.REPO_ROOT / "configs" / "device.yaml.example"

    cloud_agent.run_claim(Client(), {"job": job, "state": "claimed"}, marker, config, recover=False)

    assert downloads == expected_startup + ([("tts", "case.wav")] if should_fetch_tts else [])
    if should_fetch_tts:
        with pytest.raises(URLError):
            build_opener(ProxyHandler({})).open(child_env["ECHO_EVAL_TTS_FETCH_URL"], timeout=1)


def test_finished_upload_preserves_case_even_when_video_exceeds_limit(tmp_path, monkeypatch):
    class Client:
        def __init__(self):
            self.uploads = []
            self.messages = []

        def upload(self, job, case_id, name, file):
            self.uploads.append(name)

        def post(self, action, **payload):
            self.messages.append((action, payload))
            return {"ok": True}

    monkeypatch.setattr(cloud_agent, "MAX_EVIDENCE_BYTES", 2)
    job = {"id": "job_test", "attempt": 1, "claimId": "test"}
    folder = tmp_path / job["id"] / "1"
    case = folder / "captures" / "example"
    case.mkdir(parents=True)
    (case / "case.json").write_text("{}", encoding="utf-8")
    (case / "capture.mp4").write_bytes(b"oversized")
    cloud_agent.write_json(folder / "progress.json", {"cases": [
        {"case_id": "reported", "status": "passed"},
        {"case_id": "new", "status": "passed", "run_dir": str(case)},
    ]})
    client = Client()
    marker = tmp_path / "active.json"
    existing = {"job": job, "state": "finished", "exitCode": 0, "uploadedCases": ["reported"]}

    cloud_agent.run_claim(client, existing, marker, tmp_path / "unused.yaml", recover=False)

    assert client.uploads == ["case.json"]
    action, data = client.messages[0]
    assert action == "progress"
    assert [row["case_id"] for row in data["results"]] == ["new"]
    assert data["results"][0]["passed"] is True
    assert "capture.mp4" in data["results"][0]["evidence_warning"]
    assert client.messages[1][0] == "finish"
    assert not marker.exists()


def test_stop_runs_site_app_cleanup_after_worker_exits(tmp_path, monkeypatch):
    events = []

    class Worker:
        returncode = None

        def poll(self):
            return self.returncode

    class Client:
        def state(self):
            return 1, {"jobId": "job_test", "command": "stop"}

        def post(self, action, **payload):
            if action == "progress":
                return {"command": "stop"}
            assert payload["stopped"] is True
            events.append("finished")

    worker = Worker()
    job = {"id": "job_test", "attempt": 1, "claimId": "test"}

    def stop(process):
        process.returncode = 2
        events.append("stopped")

    def start(client, job, folder, config, marker, relay, *, resources):
        (folder / "case-apps.json").touch()
        return worker

    def cleanup(cfg, journal):
        assert worker.poll() == 2
        assert cfg.endswith("device.json")
        assert journal.endswith("case-apps.json")
        events.append("cleaned")

    monkeypatch.setattr(cloud_agent, "start_worker", start)
    monkeypatch.setattr(cloud_agent, "stopped_process", stop)
    monkeypatch.setattr(cloud_agent, "cleanup_interrupted_job", cleanup)
    cloud_agent.run_claim(Client(), {"job": job, "state": "claimed"}, tmp_path / "active.json",
                          tmp_path / "device.yaml", recover=False)
    assert events == ["stopped", "cleaned", "finished"]


@pytest.mark.parametrize("scoped", [False, True])
def test_agent_task_uses_laptop_config_and_uploads_images_before_final_events(tmp_path, monkeypatch, scoped):
    config = tmp_path / "field-device.yaml"
    config.touch()
    marker = tmp_path / "active.json"
    job = {"id": "job_task", "attempt": 1, "claimId": "test", "taskType": "agent-task", "backend": "vl",
           "task": "打开音乐"}
    folder = marker.parent / job["id"] / "1"
    expected_input = {"task": job["task"]}
    image = "initial.png"
    if scoped:
        expected_input = {"scope": "app", "app": "网易云音乐"}
        job["selection"] = expected_input
        image = "initial-01-01.png"
    initial = {"type": "screenshot", "step": 0, "image": image}
    result = {"type": "result", "outcome": "succeeded", "reason": "已打开音乐"}
    observed = []

    class Client:
        def post(self, action, **payload):
            if action == "progress":
                return {}
            assert action == "finish"
            assert payload["agentTaskEvents"] == [initial, result]
            assert payload["exitCode"] == 0
            observed.append("finished")
            return {"ok": True}

        def upload(self, _job, case_id, name, file):
            assert case_id == "agent-task"
            assert name == image
            assert file.read_bytes() == b"test-png"
            observed.append("uploaded")

    def spawn(args, **options):
        assert args[args.index("--config") + 1] == str(config.resolve())
        assert json.loads(Path(args[args.index("--input-file") + 1]).read_text(encoding="utf-8")) == expected_input
        relay = Path(options["env"]["VL_EVAL_CONFIG"])
        assert json.loads(relay.read_text(encoding="utf-8"))["models"]["vl_eval"]["base_url"] == "http://127.0.0.1:1/v1"
        (folder / image).write_bytes(b"test-png")
        (folder / "events.jsonl").write_text(json.dumps(initial) + "\n" + json.dumps(result) + "\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, poll=lambda: 0)

    monkeypatch.setattr(cloud_agent, "local_model_proxy", lambda *_: nullcontext(("http://127.0.0.1:1/v1", "dummy")))
    monkeypatch.setattr(cloud_agent.subprocess, "Popen", spawn)
    cloud_agent.run_claim(Client(), {"job": job, "state": "claimed"}, marker, config, recover=False)
    assert observed == ["uploaded", "finished"]
    assert not marker.exists()
    assert not (folder / "relay-model.json").exists()


def test_agent_task_can_finish_a_stopped_attempt_without_relaunching(tmp_path, monkeypatch):
    marker = tmp_path / "active.json"
    job = {"id": "job_task", "attempt": 1, "claimId": "test", "taskType": "agent-task"}
    folder = marker.parent / job["id"] / "1"
    folder.mkdir(parents=True)
    initial = {"type": "screenshot", "step": 0, "image": "initial.png"}
    (folder / "initial.png").touch()
    (folder / "events.jsonl").write_text(json.dumps(initial) + '\n{"type":"screen', encoding="utf-8")
    assignment = {"job": job, "state": "finished", "stopped": True, "exitCode": 2}
    cloud_agent.write_json(marker, assignment)
    observed = []

    class Client:
        def upload(self, _job, case_id, image, _file):
            observed.append((case_id, image))

        def post(self, action, **payload):
            assert action == "finish" and payload["stopped"]
            assert payload["agentTaskEvents"] == [initial]
            observed.append("finished")
            return {"ok": True}

    def no_spawn(*_args):
        pytest.fail("A stopped task must not be relaunched.")

    monkeypatch.setattr(cloud_agent, "start_agent_task_worker", no_spawn)
    cloud_agent.run_claim(Client(), assignment, marker, tmp_path / "unused.yaml", recover=False)
    assert observed == [("agent-task", "initial.png"), "finished"]
    assert not marker.exists()
