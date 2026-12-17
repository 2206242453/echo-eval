"""Offline tests. No credentials or network needed."""
import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest

from echo_eval.aisf import worker, protocol, transport


def packet(kind="UserOutput", sid="same", **data):
    return {"Header": {"ClientSessionId": sid}, "Data": {"MessageType": kind, **data}}


@pytest.mark.parametrize("reply,expected", [
    (packet(), True),
    (packet(StreamStatus="Completed"), True),
    (packet(StreamStatus="Failed"), False),
    (packet(StreamStatus="Streaming"), None),
    (packet("TaskStatusReport", TaskStatus="TaskCompleted"), True),
    (packet("TaskStatusReport", TaskStatus="TaskFailed"), False),
    (packet("TaskStatusReport", TaskStatus="TaskRunning"), None),
    (packet("TaskStatusReport", TaskStatus="TaskCancelled"), False),
    (packet("Ack"), None),
    (packet(sid="other"), None),
    (dict(packet(), RetCode=400), False),
    (packet(Success=False), False),
    ({"Header": {"traceparent":"00-trace-123-01"}, "Data":{"MessageType":"UserOutput"}}, True),
    ({"Header": {"traceparent":"00-trace-123-01", "ClientSessionId":"other"}, "Data":{"MessageType":"UserOutput"}}, None),
    (None, None),
])
def test_correlates_business_response(reply, expected):
    result = worker.classify(reply, "same", "trace")
    assert (result[0] if result else None) is expected


def test_receive_only_counts_once_and_timeout_is_not_success():
    websocket = SimpleNamespace(WebSocketTimeoutException=TimeoutError, ABNF=SimpleNamespace(OPCODE_CLOSE=8, OPCODE_TEXT=1))
    client = Mock()
    client.recv_data.side_effect = [
        (1, b"not-json"), (2, b"blob"), (1, json.dumps(packet(sid="unrelated"))),
        (1, json.dumps(packet("Ack"))), (1, json.dumps(packet())), (1, json.dumps(packet())),
    ]
    assert worker.receive(client, websocket, "same", "trace", 1)[0]
    assert client.recv_data.call_count == 5
    client.recv_data.side_effect = [TimeoutError()]
    assert not worker.receive(client, websocket, "same", "trace", 1)[0]
    client.recv_data.side_effect = [(8, b"")]
    assert not worker.receive(client, websocket, "same", "trace", 1)[0]


def test_replay_recovers_after_error_without_logging_exception(monkeypatch):
    results = []
    stop = threading.Event()
    def log(lane, seq, kind, message):
        results.append((lane, seq, kind, message))
        if kind == "ok":
            stop.set()
    monkeypatch.setattr(worker, "emit", log)
    monkeypatch.setattr(worker, "request", Mock(side_effect=[ValueError("sensitive"), (True, "done")]))
    worker.replay(2, None, None, None, {"timeout":1,"interval":0}, stop)
    assert [r[:3] for r in results if r[2] != "step"] == [(2, 1, "fail"), (2, 2, "ok")]
    assert "sensitive" not in str(results)


def test_slots_keep_photo_mapping_and_reject_duplicate_devices(tmp_path):
    directory = tmp_path / "photo"
    directory.mkdir()
    for n in (1,2):
        (directory / f"{n}.jpg").touch()
    data = {
        "gateway": {"acm_https":"https://gateway.invalid", "gateway_wss":"wss://gateway.invalid",
                    "upload_url":"https://gateway.invalid/upload"},
        "defaults":{"app_name":"test", "sender":"sender","device_category":"2","app_package":"app","text":"default"},
        "profiles":[{"account":"a","device_uuid":"dev"}, {"account":"b","device_uuid":"dev"}],
    }
    (tmp_path / "profiles.json").write_text(json.dumps(data))
    selected = [{"slot":2, "text":"override"}]
    job = protocol.read_plan(tmp_path, selected)[-1][0]
    assert (job[1]["UserName"], job[5], job[6].name) == ("b","override","2.jpg")
    with pytest.raises(ValueError):
        protocol.read_plan(tmp_path, [{"slot":1,"text":""}, *selected])


@pytest.fixture
def pem_plan(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".runtime" / "aisf"
    photos = directory / "photo"
    photos.mkdir(parents=True)
    for i in (1, 2):
        (photos / f"{i}.jpg").touch()
    (photos / "1.uitree.json").write_text('[{"type":"TextView","text":"Play"}]')
    tls = tmp_path / "developer"
    tls.mkdir()
    for name in ("ca.pem", "tls.pem", "tls.key"):
        (tls / name).touch()
    monkeypatch.setenv("AISF_TLS_DIR", str(tls))
    monkeypatch.setenv("AISF_TASK_TOKEN_01", "do-not-reuse")
    config = {
        "gateway": {"acm_https":"https://gateway.invalid", "gateway_wss":"wss://gateway.invalid/ws",
                    "upload_url":"https://gateway.invalid/upload"},
        "defaults":{"app_name":"test", "sender":"sender","device_category":"2","app_package":"app","text":"default"},
        "profiles":[{"account":"legacy","device_uuid":"dev","token_env":"AISF_TASK_TOKEN_01","text":"Play"},
                    {"account":"legacy","device_uuid":"dev","text":"Next"}],
    }
    (directory / "profiles.json").write_text(json.dumps(config))
    monkeypatch.setattr(transport, "tls_context", Mock(return_value=Mock()))
    monkeypatch.setattr(protocol, "read_jpeg", Mock(return_value=b"image"))
    monkeypatch.setitem(sys.modules, "websocket", SimpleNamespace(WebSocket=Mock()))
    return {"interval":1,"timeout":5,"accountMode":"random","runKey":"job_example__1",
            "lanes":[{"slot":i, "text":""} for i in range(1,21)]}


def test_pem_accounts_are_unique_stable_for_resume_and_new_on_rerun(pem_plan):
    jobs, images, _ = worker.prepare(pem_plan)
    assert len(images) == 2
    assert [(j[5], j[6].name) for j in jobs[:3]] == [("Play","1.jpg"), ("Next","2.jpg"), ("Play","1.jpg")]
    names = {j[1]["UserName"] for j in jobs}
    assert len(names) == len({j[4] for j in jobs}) == 20
    assert all(n.startswith("test") for n in names)
    assert all(j[4] in j[1]["DeviceId"] and j[1]["UserName"] in j[3] for j in jobs)
    assert all(not protocol.credential(j[0], "token") for j in jobs)
    resumed = worker.prepare({**pem_plan, "lanes":[{"slot":17, "text":"override"}]})[0][0]
    assert resumed[1] == jobs[16][1] and resumed[5] == "override"
    rerun = worker.prepare({**pem_plan, "runKey":"job_example__2"})[0]
    assert names.isdisjoint(j[1]["UserName"] for j in rerun)
    with pytest.raises(transport.TLSConfigError):
        worker.prepare({**pem_plan, "accountMode":"fixed"})


def test_pem_business_round_preserves_screen_text_and_identity(pem_plan, monkeypatch):
    post = Mock(side_effect=[{"Token":"test-ticket"},{"fileUUID":"fixture-jpeg"}])
    monkeypatch.setattr(protocol, "post_json", post)
    jobs, images, network = worker.prepare(pem_plan)
    post.assert_not_called()
    job = jobs[0]
    identity, context = job[1], network[4]
    client = sys.modules["websocket"].WebSocket.return_value
    monkeypatch.setattr(worker.socket, "create_connection", Mock(return_value=nullcontext(Mock())))
    context.wrap_socket.return_value = nullcontext(Mock())
    monkeypatch.setattr(worker, "receive", Mock(return_value=(True, "ok")))
    assert worker.request(job, images[job[6]], network, 5, Mock())[0]
    auth, upload = (call.args for call in post.call_args_list)
    assert auth[0].path == "/acm/v1/auth"
    assert json.loads(auth[4]) == {"Account":identity["UserName"]}
    assert upload[3]["UserName"] == identity["UserName"]
    assert upload[3]["Token"] == "test-ticket" and b"image" in upload[4]
    assert client.connect.call_args.kwargs["header"]["UserName"] == identity["UserName"]
    packet = json.loads(client.send.call_args.args[0])
    assert packet["Header"]["DeviceId"] == identity["DeviceId"]
    assert packet["Header"]["UserName"] == identity["UserName"]
    assert packet["Header"]["token"] == "test-ticket"
    assert packet["Data"]["UserIntent"] == "33" and packet["Data"]["UserInputText"] == "Play"
    attachment = json.loads(packet["Data"]["UserInputObject"])
    assert attachment["data"]["appName"] == "app"
    assert attachment["data"]["content"] == [{"type":"image","data":"fixture-jpeg"},
                                              {"type":"uitree","data":[{"type":"TextView","text":"Play"}]}]


def test_pem_rejected_account_never_falls_back_to_saved_token(pem_plan, monkeypatch):
    jobs, _, network = worker.prepare(pem_plan)
    profile, identity, app, login = jobs[0][:4]
    post = Mock(side_effect=protocol.GatewayHttpError(403))
    monkeypatch.setattr(protocol, "post_json", post)
    with pytest.raises(protocol.GatewayHttpError):
        protocol.get_token(profile, identity, app, login, network[1], network[4], None, 1)
    post.assert_called_once()


def test_pem_defaults_without_fixed_profiles(pem_plan, tmp_path):
    path = tmp_path / ".runtime" / "aisf" / "profiles.json"
    data = json.loads(path.read_text())
    del data["profiles"]
    path.write_text(json.dumps(data))
    jobs = worker.prepare(pem_plan)[0]
    assert len(jobs) == 20
    assert all(j[5] == "default" for j in jobs)


def test_fixed_credentials_still_use_token_then_password(monkeypatch):
    profile = {"token_env":"AISF_TASK_TOKEN_01", "password_env":"AISF_TASK_PASSWORD_01"}
    monkeypatch.setenv("AISF_TASK_TOKEN_01", "fixture-token")
    monkeypatch.setenv("AISF_TASK_PASSWORD_01", "fixture-password")
    post = Mock(return_value={"Token":"new-fixture-token"})
    monkeypatch.setattr(protocol, "post_json", post)
    auth = transport.endpoint("https://gateway.invalid", ("https",), "ACM")
    args = (profile, {"UserName":"fixture-user","DeviceCategory":"2"}, "app", "login", auth, None, None, 5)
    assert protocol.get_token(*args) == "fixture-token"
    post.assert_not_called()
    monkeypatch.delenv("AISF_TASK_TOKEN_01")
    assert protocol.get_token(*args) == "new-fixture-token"
    assert json.loads(post.call_args.args[4]) == {"Account":"fixture-user","Passwd":"fixture-password"}
    assert post.call_args.args[3]["DeviceId"] == "login"


def test_supervisor_runs_exactly_one_thread_per_job_and_stops_on_eof(monkeypatch):
    slots = [1, 2, 3]
    jobs = [(None,)*6 + (i,) for i in slots]
    monkeypatch.setattr(worker, "prepare", lambda _: (jobs, {i:i for i in slots}, None))
    ready = threading.Barrier(len(slots)+1, timeout=4)
    started, ended = [], []
    def replay(lane, job, jpeg, network, config, stop):
        started.append((lane, jpeg))
        ready.wait()
        stop.wait(4)
        ended.append(lane)
    monkeypatch.setattr(worker, "replay", replay)
    def pipe():
        ready.wait()
        yield "alive\n"
    worker.supervise({}, pipe())
    for thread in threading.enumerate():
        if thread.name.startswith("aisf-"):
            thread.join(2)
    assert sorted(started) == [(i,i) for i in slots]
    assert sorted(ended) == slots
