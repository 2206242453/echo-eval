import base64
import io
import json
import sys
import threading
import wave
from contextlib import nullcontext
from queue import Queue
from types import SimpleNamespace

import pytest
from websockets.sync.server import serve

from echo_eval import cloud_agent, live_agent
from echo_eval.config import load_config
from echo_eval.stimulus import audio, tts


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "device.json"
    path.write_text('{"tts":{"prefer_library":true,"rate":2},"run":{"wake_text":"你好小翼"}}', encoding="utf-8")
    return path


def wake_audio():
    data = io.BytesIO()
    with wave.open(data, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(bytes(3200))
    return data.getvalue()


@pytest.mark.parametrize("recorded", [True, False])
def test_live_command_is_generated_each_time_before_waking(monkeypatch, config, recorded):
    actions = []
    generated_paths = []
    stop = threading.Event()
    recording = wake_audio()

    def synthesize(text, path, **options):
        actions.append(("generate", text, options["backend"], options["voice"], options["rate"]))
        generated_paths.append(path)
        path.write_bytes(text.encode())
        return SimpleNamespace(backend="edge")

    def play(path, **options):
        assert options["stop_event"] is stop
        actions.append(("play", path.read_bytes()))

    monkeypatch.setattr(live_agent, "synthesize", synthesize)
    monkeypatch.setattr(live_agent, "play_audio_file", play)
    monkeypatch.setattr(stop, "wait", lambda seconds: actions.append(("wait", seconds)))
    req = {"text": "增加音量", "voice": "zh-CN-YunxiNeural", "wake": True}
    if recorded:
        req["wakeWav"] = base64.b64encode(recording).decode()
    for _ in range(2):
        live_agent._speak(load_config(config), req, stop, lambda *_: None)
    expected = [("generate", "增加音量", "edge", req["voice"], 2)]
    if not recorded:
        expected.append(("generate", "你好小翼", "edge", req["voice"], 2))
    expected.extend([("play", recording if recorded else "你好小翼".encode()), ("wait", 2),
                     ("play", "增加音量".encode())])
    assert actions == expected * 2
    assert all(not path.parent.exists() for path in generated_paths)


@pytest.mark.parametrize("request_data", [
    {"text": " "}, {"text": "字" * 201}, {"text": "测试", "voice": "file"},
    {"text": "测试", "voice": 1}, {"text": "测试", "wake": "false"},
])
def test_bad_requests_do_not_start_synthesis(monkeypatch, config, request_data):
    monkeypatch.setattr(live_agent, "synthesize", lambda *_, **__: pytest.fail("unexpected synthesis"))
    with pytest.raises(ValueError):
        live_agent._speak(load_config(config), request_data, threading.Event(), lambda *_: None)


def test_stop_between_wake_and_command_never_plays_the_command(monkeypatch, config):
    stop = threading.Event()
    played = []
    monkeypatch.setattr(live_agent, "synthesize", lambda *_, **__: SimpleNamespace(backend="edge"))
    monkeypatch.setattr(live_agent, "play_audio_file", lambda path, **_: played.append(path.name))

    def status(phase, message):
        if phase == "waiting":
            stop.set()

    live_agent._speak(load_config(config), {"text": "你好", "wake": True}, stop, status)
    assert played == ["wake.wav"]
    assert stop.is_set()


def test_sapi_handles_utterance_as_data_only(tmp_path, monkeypatch):
    text = "我想听‘昨天’的歌，名字里有 ' 和 $ 号。"
    voice = "语音测试"
    path = tmp_path / "临时 ' 录音.wav"

    def run(cmd, **kwargs):
        assert text not in cmd[-1] and voice not in cmd[-1] and str(path) not in cmd[-1]
        assert kwargs["input"].isascii()
        assert json.loads(kwargs["input"]) == {"text": text, "voice": voice, "output": str(path.resolve()), "rate": 1}
        path.write_bytes(wake_audio())
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(tts, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(tts.subprocess, "run", run)
    result = tts.synthesize_sapi(text, path, voice=voice, rate=1)
    assert result.duration_sec == 0.1 and result.text == text


@pytest.mark.parametrize("end", ["stop", "disconnect", "finish"])
def test_live_ws_streams_during_synthesis_and_never_replays(config, monkeypatch, end):
    stop = threading.Event()
    synthesizing = threading.Event()
    release = threading.Event()
    requests = []
    statuses = []
    frames = []
    played = []
    generated = []
    session = {"id": "live-1", "token": "x" * 64}

    def capture(cfg, cancelled, on_frame, on_status):
        on_frame(b"\xff\xd8first\xff\xd9")
        if synthesizing.wait(3):
            on_frame(b"\xff\xd8second\xff\xd9")
        cancelled.wait(5)

    def synthesize(text, path, **options):
        generated.append(text)
        synthesizing.set()
        if end == "finish":
            release.wait(4)
        else:
            # A synthesizer that returns after a UI stop or socket disconnect
            # must not leak audio into the next test.
            stop.wait(4)
        return SimpleNamespace(backend="edge")

    def gateway(socket):
        requests.append(socket.request)
        socket.send('{"type":"ready"}')
        for raw in socket:
            if isinstance(raw, bytes):
                frames.append(raw)
            else:
                event = json.loads(raw)
                statuses.append((event["phase"], event.get("utteranceId")))
                if event["phase"] == "ready":
                    for uid in ("one", "one", "busy"):
                        socket.send(json.dumps({"type": "speak", "text": "增大音量", "utteranceId": uid, "wake": False}))
                if event["phase"] == "done":
                    socket.send('{"type":"stop"}')
                    return
            if len(frames) == 2 and ("error", "busy") in statuses:
                if end == "finish":
                    release.set()
                else:
                    if end == "stop":
                        socket.send('{"type":"stop"}')
                    return

    monkeypatch.setattr(live_agent, "stream_frames", capture)
    monkeypatch.setattr(live_agent, "synthesize", synthesize)
    monkeypatch.setattr(live_agent, "play_audio_file", lambda path, **_: played.append(path.name))
    with serve(gateway, "127.0.0.1", 0) as server:
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            origin = f"ws://127.0.0.1:{server.socket.getsockname()[1]}"
            worker = threading.Thread(target=live_agent.run_live_session, daemon=True,
                                      args=(origin, "s50-1", session, config, stop, print))
            worker.start()
            worker.join(timeout=6)
            assert not worker.is_alive()
        finally:
            stop.set()
            server.shutdown()
            listener.join(timeout=2)

    assert len(requests) == 1
    assert requests[0].path == "/ws/live-agent"
    assert requests[0].headers["x-echo-agent"] == "s50-1"
    assert requests[0].headers["x-echo-live-id"] == session["id"]
    assert requests[0].headers["x-echo-live-token"] == session["token"]
    assert requests[0].headers["x-echo-live-refresh"] == "1"
    assert frames == [b"\xff\xd8first\xff\xd9", b"\xff\xd8second\xff\xd9"]
    assert generated == ["增大音量"]
    assert played == (["command.wav"] if end == "finish" else [])
    assert (("done", "one") in statuses) == (end == "finish")
    assert ("error", "busy") in statuses


def test_handshake_retries_only_before_ready(config, monkeypatch):
    key = {"id": "live-1", "token": "never_log_this"}
    stop = threading.Event()
    logs, attempts, started = [], [], []

    def connect(*args, **kwargs):
        attempts.append(kwargs["open_timeout"])
        if len(attempts) == 1:
            raise ConnectionRefusedError(key["token"])

        def hello(timeout):
            if len(attempts) == 2:
                raise TimeoutError(key["token"])
            return '{"type":"ready"}'

        return nullcontext(SimpleNamespace(recv=hello))

    def run(self):
        started.append(True)
        raise TimeoutError(key["token"])

    monkeypatch.setattr(live_agent, "connect", connect)
    monkeypatch.setattr(live_agent._Session, "run", run)
    monkeypatch.setattr(live_agent, "_HANDSHAKE_ATTEMPTS", 5)
    monkeypatch.setattr(stop, "wait", lambda delay: False)
    live_agent.run_live_session("ws://localhost", "s50", key, config, stop, logs.append)
    assert stop.is_set() and len(attempts) == 3 and started == [True]
    assert sum("准备重试" in line for line in logs) == 2
    assert key["token"] not in "".join(logs)


@pytest.mark.parametrize("cancel", [True, False])
def test_handshake_budget_and_stop(config, monkeypatch, cancel):
    now, attempts = [0.0], []
    stop = threading.Event()

    def connect(*args, **kwargs):
        attempts.append(kwargs["open_timeout"])
        now[0] += kwargs["open_timeout"]
        raise TimeoutError()

    def wait(delay):
        now[0] += delay
        if cancel:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(live_agent, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(live_agent, "connect", connect)
    monkeypatch.setattr(stop, "wait", wait)
    live_agent.run_live_session("ws://localhost", "s50", {"id": "test", "token": "a"}, config, stop, print)
    assert stop.is_set() and len(attempts) == (1 if cancel else 3)
    assert now[0] < 15


def test_refresh_does_not_block_speech_video_or_stop(config, monkeypatch):
    stop, refreshing, stopped, spoken = (threading.Event() for _ in range(4))
    requests, frames = Queue(), Queue()
    messages, logs, snaps = [], [], []

    def snapshot(cfg, cancelled):
        snaps.append(1)
        refreshing.set()
        if cancelled.wait(3):
            stopped.set()
        return b"late-refresh"

    def capture(cfg, cancelled, on_frame, on_status):
        on_status("正在获取视频")
        if refreshing.wait(3):
            on_frame(b"private-screen")
        cancelled.wait(4)

    def send(raw):
        if isinstance(raw, bytes):
            frames.put(raw)
        else:
            event = json.loads(raw)
            messages.append(event)
            if event["phase"] == "done":
                spoken.set()

    channel = SimpleNamespace(send=send, recv=lambda timeout: requests.get(timeout=4))
    session = live_agent._Session(channel, load_config(config), stop, logs.append)
    monkeypatch.setattr(live_agent, "snapshot_jpeg", snapshot)
    monkeypatch.setattr(live_agent, "stream_frames", capture)
    monkeypatch.setattr(live_agent, "_speak", lambda *args: None)
    monkeypatch.setattr(live_agent, "_REFRESH_INTERVAL", 0)
    worker = threading.Thread(target=session.run, daemon=True)
    worker.start()
    try:
        requests.put('{"type":"refresh"}')
        assert frames.get(timeout=2) == b"private-screen"
        assert session.ready.wait(1)
        requests.put('{"type":"refresh"}')
        requests.put('{"type":"speak","utteranceId":"one","text":"保密"}')
        assert spoken.wait(1) and not stop.is_set()
    finally:
        requests.put('{"type":"stop"}')
        worker.join(timeout=2)
    assert stopped.is_set() and not worker.is_alive() and not session.refresh.is_alive()
    assert snaps == [1] and frames.empty()
    assert any("正在获取视频" in s for s in logs)
    assert any("首帧" in s and "14 字节" in s for s in logs)
    assert all("private-screen" not in s and "保密" not in s for s in logs)
    assert all(evt["phase"] != "error" for evt in messages)


def test_refresh_failed_and_repeated_requests_are_nonfatal(config, monkeypatch):
    messages, logs, snaps = [], [], []
    now = [1.0]

    def snapshot(cfg, stop):
        snaps.append(1)
        if len(snaps) == 1:
            raise live_agent.LiveCaptureError("ADB 等待超时")
        return b"refreshed"

    monkeypatch.setattr(live_agent, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(live_agent, "snapshot_jpeg", snapshot)
    socket = SimpleNamespace(send=lambda raw: messages.append(json.loads(raw)))
    session = live_agent._Session(socket, load_config(config), threading.Event(), logs.append)
    session._request_refresh()
    session.refresh.join(timeout=1)
    assert not session.stop.is_set() and session.frame is None
    assert "ADB 等待超时" in messages[-1]["message"]
    session._request_refresh()
    assert len(snaps) == 1
    now[0] += 2
    session._request_refresh()
    session.refresh.join(timeout=1)
    assert snaps == [1, 1] and session.frame == b"refreshed"
    assert all(evt["phase"] == "info" for evt in messages)
    assert any("手动刷新完成" in line for line in logs)


def test_safe_capture_failure_logged_and_reported(config, monkeypatch):
    messages, logs = [], []

    def capture(*args):
        raise live_agent.LiveCaptureError("未找到 FFmpeg")

    monkeypatch.setattr(live_agent, "stream_frames", capture)
    socket = SimpleNamespace(send=lambda raw: messages.append(json.loads(raw)))
    session = live_agent._Session(socket, load_config(config), threading.Event(), logs.append)
    session._capture()
    assert session.stop.is_set()
    assert "未找到 FFmpeg" in logs[-1]
    assert messages[-1]["phase"] == "error" and messages[-1]["message"] == "未找到 FFmpeg"


def test_main_prioritizes_live_session_and_keeps_heartbeat(monkeypatch, tmp_path):
    session = {"id": "session", "token": "test"}
    reports = []
    sessions = []
    stopped = threading.Event()
    state = {"ready": True}

    def post(client, action, **body):
        assert action == "heartbeat" and body["liveExperience"] is True
        reports.append(action)
        if len(reports) == 1:
            state.update(liveSession=session, envCheckId="check")
        elif len(reports) == 2:
            state.clear()
        else:
            raise KeyboardInterrupt
        return {"ok": True}

    def run(origin, agent_id, live, config, stop, log):
        sessions.append(live)
        if stop.wait(2):
            stopped.set()

    monkeypatch.setattr(sys, "argv", ["cloud_agent", "--cloud", "ws://127.0.0.1", "--work", str(tmp_path)])
    monkeypatch.setenv("ECHO_EVAL_AGENT_TOKEN", "a" * 40)
    monkeypatch.setattr(cloud_agent, "check_device_status", lambda *_, **__: (True, "ready", None))
    monkeypatch.setattr(cloud_agent.CloudClient, "state", lambda _: (1, state.copy()))
    monkeypatch.setattr(cloud_agent.CloudClient, "post", post)
    monkeypatch.setattr(cloud_agent, "run_live_session", run)
    monkeypatch.setattr(cloud_agent, "HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(cloud_agent, "wait_for_change", lambda *_: None)
    cloud_agent.main()
    assert reports == ["heartbeat"] * 3
    assert sessions == [session] and stopped.is_set()


def test_live_ffplay_can_be_interrupted(config, monkeypatch):
    stop = threading.Event()
    terminated = []
    player = SimpleNamespace(poll=lambda: None, wait=lambda timeout: None,
                             terminate=lambda: terminated.append(True))

    def launch(*_, **__):
        stop.set()
        return nullcontext(player)

    monkeypatch.setattr(audio, "_resolve_ffplay", lambda _: "ffplay")
    monkeypatch.setattr(audio.subprocess, "Popen", launch)
    audio.play_audio_file(config, stop_event=stop)
    assert terminated == [True]
