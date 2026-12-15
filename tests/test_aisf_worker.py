"""Offline tests. No credentials or network needed."""
import json
from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest

from echo_eval.aisf import worker, protocol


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
