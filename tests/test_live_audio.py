"""Exercise the streaming protocol without opening a real playback device."""
import ctypes as ct
import json
import threading
from types import SimpleNamespace

import pytest
from websockets.sync.server import serve

from echo_eval import live_agent, live_audio


PACKET = bytes(range(256)) * 2 + bytes(128)


class FakeWinMM:
    def __init__(self):
        self.events = []
        self.in_flight = []
        self.audio = []
        self.auto_return = False
        self.open_error = self.write_error = 0

    def waveOutOpen(self, handle, device, fmt, *args):
        self.events.append("open")
        assert device == 0xFFFFFFFF
        assert bytes(fmt._obj) == bytes.fromhex("0100 0100 803e0000 007d0000 0200 1000 0000")
        return self.open_error

    def waveOutPrepareHeader(self, handle, header, size):
        self.events.append("prepare")
        assert size == (48 if ct.sizeof(ct.c_void_p) == 8 else 32)
        return 0

    def waveOutWrite(self, handle, header, size):
        self.events.append("write")
        h = header._obj
        self.audio.append(ct.string_at(h.lpData, h.dwBufferLength))
        self.in_flight.append(h)
        if self.auto_return:
            h.dwFlags |= 1
        return self.write_error

    def waveOutUnprepareHeader(self, handle, header, size):
        self.events.append("unprepare")
        assert header._obj.dwFlags & 1
        self.in_flight.remove(header._obj)
        return 0

    def waveOutReset(self, handle):
        self.events.append("reset")
        for h in self.in_flight:
            h.dwFlags |= 1
        return 0

    def waveOutClose(self, handle):
        self.events.append("close")
        assert not self.in_flight
        return 0


@pytest.fixture
def device(monkeypatch):
    driver = FakeWinMM()
    monkeypatch.setattr(live_audio, "_winmm", lambda: driver)
    return driver


@pytest.mark.parametrize("end", ["drain", "cancel", "disconnect"])
def test_real_websocket_streams_before_stop_and_keeps_preview(monkeypatch, device, end):
    stop = threading.Event()
    phases, frames, spoken, requests = [], [], [], []

    def capture(cfg, cancelled, on_frame, on_status):
        on_frame(b"frame")
        cancelled.wait(5)

    def gateway(ws):
        requests.append(ws.request)
        ws.send('{"type":"ready"}')
        for raw in ws:
            if isinstance(raw, bytes):
                frames.append(raw)
                if raw == b"snapshot":
                    ws.send(PACKET[:12])
                    ws.send('{"type":"mic-stop","utteranceId":"live"}')
                continue
            event = json.loads(raw)
            phase = event["phase"]
            uid = event.get("utteranceId")
            phases.append((phase, uid))
            if phase == "ready":
                ws.send(b"ignored before start")
                ws.send('{"type":"mic-start","utteranceId":"live"}')
            elif phase == "mic-ready":
                ws.send('{"type":"mic-start","utteranceId":"live"}')
                ws.send('{"type":"speak","utteranceId":"busy","text":"busy"}')
                ws.send('{"type":"mic-cancel","utteranceId":"stale"}')
                ws.send(PACKET)
            elif phase == "playing":
                if end == "disconnect":
                    return
                if end == "cancel":
                    ws.send(PACKET)
                    ws.send('{"type":"mic-cancel","utteranceId":"live"}')
                else:
                    ws.send('{"type":"refresh"}')
            elif phase == "done" and uid == "live":
                ws.send(PACKET)
                ws.send('{"type":"speak","utteranceId":"next","text":"next"}')
            elif phase == "done" and uid == "next":
                ws.send('{"type":"stop"}')
                return

    device.auto_return = end == "drain"
    monkeypatch.setattr(live_agent, "load_config", lambda _: None)
    monkeypatch.setattr(live_agent, "stream_frames", capture)
    monkeypatch.setattr(live_agent, "snapshot_jpeg", lambda *_: b"snapshot")
    monkeypatch.setattr(live_agent, "_speak", lambda cfg, request, *_: spoken.append(request["text"]))
    with serve(gateway, "127.0.0.1", 0) as server:
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            origin = f"ws://127.0.0.1:{server.socket.getsockname()[1]}"
            worker = threading.Thread(target=live_agent.run_live_session, daemon=True, args=(
                origin, "s50", {"id": "id", "token": "token"}, None, stop, print,
            ))
            worker.start()
            worker.join(timeout=5)
            assert not worker.is_alive()
        finally:
            stop.set()
            server.shutdown()
            listener.join(timeout=2)

    assert requests[0].headers["x-echo-live-pcm"] == "1"
    assert ("error", "busy") in phases
    assert [p for p, uid in phases if uid == "live"] == (
        ["mic-ready", "playing"] + ([] if end == "disconnect" else ["done"])
    )
    assert device.events.count("open") == 1 and device.events[-1] == "close"
    assert device.events.count("reset") == (0 if end == "drain" else 1)
    assert spoken == ([] if end == "disconnect" else ["next"])
    if end == "drain":
        assert frames == [b"frame", b"snapshot"]
        assert device.audio == [PACKET, PACKET[:12]]
    else:
        assert device.audio[0] == PACKET and not device.in_flight


def test_synthesis_blocks_incoming_microphone(monkeypatch, device):
    messages = []
    stop = threading.Event()
    socket = SimpleNamespace(send=lambda value: messages.append(json.loads(value)))
    session = live_agent._Session(socket, None, stop, print)
    session.ready.set()
    monkeypatch.setattr(live_agent, "_speak", lambda *_: stop.wait(2))
    session._accept({"type": "speak", "utteranceId": "one"})
    speaker = session.speaker
    session._accept({"type": "mic-start", "utteranceId": "two"})
    stop.set()
    speaker.join(timeout=1)
    assert messages[0]["phase"] == "error" and messages[0]["utteranceId"] == "two"
    assert not device.events


def test_cancel_can_interrupt_a_drain_while_video_sender_is_blocked(device):
    blocked, release, ready, done = (threading.Event() for _ in range(4))
    stop = threading.Event()

    def send(raw):
        if isinstance(raw, bytes):
            blocked.set()
            release.wait(3)
            return
        phase = json.loads(raw)["phase"]
        if phase == "mic-ready":
            ready.set()
        if phase == "done":
            done.set()

    session = live_agent._Session(SimpleNamespace(send=send), None, stop, print)
    session.ready.set()
    sender = threading.Thread(target=session._send_frames, daemon=True)
    sender.start()
    try:
        session._on_frame(b"jpeg")
        assert blocked.wait(1)
        session._accept({"type": "mic-start", "utteranceId": "one"})
        assert ready.wait(1)
        stream = session.pcm
        for _ in range(8):
            stream.feed(PACKET)
        stream.finish()
        for _ in range(100):
            if len(device.audio) == live_audio._DRIVER_PACKETS:
                break
            done.wait(0.01)
        assert len(device.audio) == live_audio._DRIVER_PACKETS and not done.is_set()
        stream.finish(cancel=True)
        assert done.wait(1)
        assert device.events[-1] == "close" and "reset" in device.events
        assert len(device.audio) == live_audio._DRIVER_PACKETS
    finally:
        stop.set()
        release.set()
        sender.join(timeout=1)


@pytest.mark.parametrize("packets", [[b""], [b"x"], [PACKET + b"xx"], [PACKET[:4], PACKET]])
def test_invalid_packets_fail_without_playing(device, packets):
    stream = live_audio.PcmStream("one")
    for packet in packets:
        stream.feed(packet)
    with pytest.raises(live_audio.PcmError, match="数据格式"):
        stream.play(threading.Event(), lambda *_: None)
    assert device.events == ["open", "close"]


def test_queue_and_timeouts_are_bounded(monkeypatch, device):
    stream = live_audio.PcmStream("one")
    for _ in range(100):
        stream.feed(PACKET)
    assert len(stream._packets) == live_audio._MAX_PACKETS
    with pytest.raises(live_audio.PcmError, match="积压过多"):
        stream.play(threading.Event(), lambda *_: None)
    monkeypatch.setattr(live_audio, "_IDLE_SECONDS", 0)
    with pytest.raises(live_audio.PcmError, match="长时间未收到"):
        live_audio.PcmStream("two").play(threading.Event(), lambda *_: None)
    monkeypatch.setattr(live_audio, "_DRIVER_TIMEOUT", 0)
    stream = live_audio.PcmStream("three")
    stream.feed(PACKET)
    stream.finish()
    with pytest.raises(live_audio.PcmError, match="音频输出超时"):
        stream.play(threading.Event(), lambda *_: None)
    assert device.events[-3:] == ["reset", "unprepare", "close"]


def test_ready_only_after_open_and_write_failure_releases_device(device):
    messages = []
    socket = SimpleNamespace(send=lambda value: messages.append(json.loads(value)))
    session = live_agent._Session(socket, None, threading.Event(), print)
    device.open_error = 2
    session._run_speech({"utteranceId": "a"}, live_audio.PcmStream("a"))
    assert [(m["phase"], m["utteranceId"]) for m in messages] == [("error", "a")]
    device.open_error, device.write_error = 0, 7
    stream = live_audio.PcmStream("b")
    stream.feed(PACKET)
    session._run_speech({"utteranceId": "b"}, stream)
    assert [m["phase"] for m in messages[1:]] == ["mic-ready", "error"]
    assert device.events[-3:] == ["reset", "unprepare", "close"]
