"""No S50 required. Only the optional codec test invokes a real FFmpeg."""
import io
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from echo_eval import live_capture as live


def config():
    return SimpleNamespace(
        adb=SimpleNamespace(resolved_serial="192.0.2.1:5555", adb_path="configured-adb"),
        capture=SimpleNamespace(scrcpy_path="configured-scrcpy", ffmpeg_path="configured-ffmpeg"),
    )


def process():
    return Mock(poll=Mock(return_value=None), stdout=io.BytesIO(), stdin=None)


def test_scrcpy_uses_matching_binary_private_forward_and_own_cleanup(tmp_path, monkeypatch):
    commands = []
    proc = process()
    popen = Mock(return_value=proc)
    binary = tmp_path / "scrcpy.exe"
    server = tmp_path / "scrcpy-server"
    binary.touch()
    server.touch()
    monkeypatch.delenv("SCRCPY_SERVER_PATH", raising=False)
    monkeypatch.setattr(live, "resolve_scrcpy_bin", lambda path: str(binary))
    monkeypatch.setattr(live.secrets, "randbits", lambda bits: 0x1248)
    monkeypatch.setattr(live.subprocess, "Popen", popen)
    channel, peer = socket.socketpair()
    peer.sendall(b"\0h264")
    sockets = Mock(side_effect=[ConnectionRefusedError(), channel])
    monkeypatch.setattr(live.socket, "create_connection", sockets)

    def command(cmd, *_, **kwargs):
        commands.append(cmd)
        if "--version" in cmd:
            return "scrcpy 5.0.1 <https://github.com/Genymobile/scrcpy>"
        return "34567" if "tcp:0" in cmd else ""

    monkeypatch.setattr(live, "_command", command)
    base = ["configured-adb", "-s", "192.0.2.1:5555"]
    remote = "/data/local/tmp/echo-preview-00001248.jar"
    with peer, pytest.raises(RuntimeError, match="client closed"):
        with live._scrcpy(base, "", threading.Event()) as (child, stream):
            assert child is proc
            assert stream.recv(4) == b"h264"
            assert sockets.call_args.args[0] == ("127.0.0.1", 34567)
            raise RuntimeError("client closed")
    assert channel.fileno() == -1
    proc.terminate.assert_called_once()
    cmd = popen.call_args.args[0]
    assert cmd[:3] == base
    assert cmd[cmd.index("com.genymobile.scrcpy.Server") + 1] == "5.0.1"
    assert {"audio=false", "control=false", "power_on=false", "max_fps=5", "max_size=960",
            "scid=00001248", "video_codec=h264", f"CLASSPATH={remote}"} <= set(cmd)
    assert cmd.index("raw_stream=true") < cmd.index("send_dummy_byte=true")
    assert cmd.index("raw_stream=true") < cmd.index("send_frame_meta=true")
    assert commands[1:] == [
        [*base, "push", str(server), remote],
        [*base, "forward", "tcp:0", "localabstract:scrcpy_00001248"],
        [*base, "forward", "--remove", "tcp:34567"],
        [*base, "shell", "rm", "-f", remote],
    ]


def test_missing_scrcpy_falls_back_and_renews_only_at_time_limit(monkeypatch):
    stop = threading.Event()
    statuses, frames = [], []
    proc1, proc2 = process(), process()
    popen = Mock(side_effect=[proc1, proc2])
    monkeypatch.setattr(live.subprocess, "Popen", popen)
    monkeypatch.setattr(live, "resolve_scrcpy_bin", Mock(side_effect=live.ScrcpyError("hidden path")))
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=Mock(side_effect=[1, 171, 172])))

    def decode(ffmpeg, source, channel, event, on_frame):
        assert channel is None and event is stop and ffmpeg == "configured-ffmpeg"
        if source is proc1:
            raise live._SourceError("time limit")
        on_frame(b"latest")
        stop.set()

    monkeypatch.setattr(live, "_decode", decode)
    live.stream_frames(config(), stop, frames.append, statuses.append)
    assert frames == [b"latest"]
    assert "screenrecord" in statuses[-1] and "hidden path" not in statuses[-1]
    assert popen.call_count == 2
    cmd = popen.call_args.args[0]
    assert cmd[:6] == ["configured-adb", "-s", "192.0.2.1:5555", "exec-out", "screenrecord", "--output-format=h264"]
    assert cmd[-1] == "-"
    for child in (proc1, proc2):
        child.terminate.assert_called_once()
        assert child.stdout.closed


def test_stop_during_scrcpy_handshake_does_not_start_fallback(monkeypatch):
    stop = threading.Event()

    def cancel(*_):
        stop.set()
        raise live._SourceError("cancelled")

    monkeypatch.setattr(live, "_scrcpy", cancel)
    fallback = Mock()
    monkeypatch.setattr(live, "_screenrecord", fallback)
    live.stream_frames(config(), stop, Mock(), Mock())
    fallback.assert_not_called()


def test_stop_interrupts_blocked_setup_command():
    stop = threading.Event()
    timer = threading.Timer(0.15, stop.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(live.LiveCaptureError, match="已停止"):
            live._command([sys.executable, "-c", "import time; time.sleep(5)"], "setup", stop=stop)
        assert time.monotonic() - started < 2
    finally:
        timer.cancel()


def test_scrcpy_packet_lengths_handle_split_reads_and_skip_config_delimiter():
    channel = Mock()
    channel.recv.side_effect = [
        socket.timeout(), struct.pack(">Q", 1 << 62), struct.pack(">I", 3), b"cfg",
        struct.pack(">QI", 1 << 61, 5), b"fr", socket.timeout(), b"ame",
        struct.pack(">QI", 0, 0xffffffff),
    ]
    target = io.BytesIO()
    with pytest.raises(live.LiveCaptureError, match="格式不兼容"):
        live._feed_video(channel, target, threading.Event())
    assert target.getvalue() == b"cfgframe\0\0\0\1\x09\xf0"


def test_screenrecord_failure_does_not_loop(monkeypatch):
    child = process()
    popen = Mock(return_value=child)
    monkeypatch.setattr(live.subprocess, "Popen", popen)
    monkeypatch.setattr(live, "_decode", Mock(side_effect=live._SourceError("录屏不可用")))
    with pytest.raises(live.LiveCaptureError, match="录屏不可用"):
        live._screenrecord(["adb"], "ffmpeg", threading.Event(), Mock())
    popen.assert_called_once()
    child.terminate.assert_called_once()


@pytest.mark.parametrize("data", [
    b"Content-length: 524289\r\n\r\n", b"Content-length: 6\r\n\r\n\xff\xd8\xff\xd9",
    b"Content-length: 5\r\n\r\nabcde", b"Content-length: x\r\n\r\n",
])
def test_rejects_oversized_or_truncated_jpeg(data):
    with pytest.raises(live.LiveCaptureError):
        list(live._read_jpegs(io.BytesIO(data)))


def test_first_frame_timeout_and_decoder_cleanup(monkeypatch):
    child = process()
    release = threading.Event()
    child.stdout.readline = lambda _: release.wait(timeout=2) and b""
    child.terminate.side_effect = release.set
    monkeypatch.setattr(live.subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(live, "_FIRST_FRAME_TIMEOUT", 0)
    with pytest.raises(live.LiveCaptureError, match="首帧超时"):
        live._decode("ffmpeg", process(), None, threading.Event(), Mock())
    child.terminate.assert_called_once()
    assert child.stdout.closed


def test_slow_consumer_gets_only_latest_frame(monkeypatch):
    child = process()
    release = threading.Event()
    child.terminate.side_effect = release.set
    monkeypatch.setattr(live.subprocess, "Popen", Mock(return_value=child))

    def stream(_):
        yield from (b"1", b"2", b"3")
        release.wait(timeout=2)

    monkeypatch.setattr(live, "_read_jpegs", stream)
    stop = threading.Event()
    frames = []

    def on_frame(frame):
        frames.append(frame)
        stop.set()

    live._decode("ffmpeg", process(), None, stop, on_frame)
    assert frames == [b"3"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="optional FFmpeg integration")
def test_real_decoder_emits_live_frame_then_tolerates_idle_socket_and_stops(monkeypatch):
    ffmpeg = shutil.which("ffmpeg")
    clip = subprocess.run([
        ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=5",
        "-frames:v", "1", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-f", "h264", "pipe:1",
    ], capture_output=True, timeout=8)
    if clip.returncode:
        pytest.skip("FFmpeg test fixture requires libx264 and lavfi")
    frames = []
    stop = threading.Event()
    channel, peer = socket.socketpair()
    sample = struct.pack(">QI", 1 << 61, len(clip.stdout)) + clip.stdout
    sender = threading.Thread(target=peer.sendall, args=(sample,), daemon=True)
    monkeypatch.setattr(live, "_FIRST_FRAME_TIMEOUT", 1)
    with channel, peer:
        sender.start()
        # Keep the socket open and idle longer than the first-frame deadline.
        timer = threading.Timer(1.5, stop.set)
        timer.start()
        try:
            started = time.monotonic()
            live._decode(ffmpeg, process(), channel, stop, frames.append)
            assert 1.4 < time.monotonic() - started < 2.5
        finally:
            timer.cancel()
            sender.join(timeout=1)
    assert frames
    for frame in frames:
        assert frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")
        sof = frame.index(b"\xff\xc0")
        assert int.from_bytes(frame[sof + 5:sof + 7], "big") == 540
        assert int.from_bytes(frame[sof + 7:sof + 9], "big") == 960
    assert not any(t.name in ("live-jpeg", "live-h264") for t in threading.enumerate())
