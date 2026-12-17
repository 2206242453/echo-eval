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


@pytest.mark.parametrize("version", ["2.0", "5.0.1"])
def test_scrcpy_uses_matching_binary_private_forward_and_own_cleanup(tmp_path, monkeypatch, version):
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
            return f"scrcpy {version} <https://github.com/Genymobile/scrcpy>"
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
    assert cmd[cmd.index("com.genymobile.scrcpy.Server") + 1] == version
    assert {"audio=false", "control=false", "power_on=false", "max_fps=5", "max_size=1024",
            "scid=00001248", "video_codec=h264", f"CLASSPATH={remote}"} <= set(cmd)
    decoder = live._decoder_cmd("ffmpeg")
    assert decoder[decoder.index("-vf") + 1].startswith("scale=960:960:")
    if version == "2.0":
        assert {"send_codec_meta=false", "send_device_meta=false"} <= set(cmd)
        assert "raw_stream=true" not in cmd
    else:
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


def test_snapshot_preview_retries_once_and_stops_without_an_extra_image(monkeypatch):
    stop = threading.Event()
    stub = Mock(side_effect=[live.LiveCaptureError("截图超时"), b"frame A", b"frame B"])
    monkeypatch.setattr(live, "snapshot_jpeg", stub)
    monkeypatch.setattr(live, "_scrcpy", Mock(side_effect=live._SourceError("版本无法识别")))
    monkeypatch.setattr(live, "_screenrecord", Mock(side_effect=live._SourceError("录屏不可用")))
    waits, frames, statuses = [], [], []
    monkeypatch.setattr(stop, "wait", waits.append)

    def receive(frame):
        frames.append(frame)
        if len(frames) == 2:
            stop.set()

    live.stream_frames(config(), stop, receive, statuses.append)
    assert frames == [b"frame A", b"frame B"]
    assert stub.call_count == 3
    assert len(waits) >= 2 and all(interval >= 1 for interval in waits)
    assert "scrcpy" in statuses[0] and "screenrecord" in statuses[1]
    assert "截图预览" in statuses[2] and "重试" in statuses[3]


def test_snapshot_preview_reports_persistent_failure_and_skips_cancelled_capture(monkeypatch):
    stop = threading.Event()
    monkeypatch.setattr(live, "_SNAPSHOT_INTERVAL", 0.001)
    failed = Mock(side_effect=live.LiveCaptureError("设备未连接"))
    monkeypatch.setattr(live, "snapshot_jpeg", failed)
    with pytest.raises(live.LiveCaptureError, match="截图预览均不可用.*设备未连接"):
        live._snapshot_preview(config(), stop, Mock(), Mock())
    assert failed.call_count == 2
    assert not stop.is_set()
    stop.set()
    live._snapshot_preview(config(), stop, Mock(), Mock())
    assert failed.call_count == 2


def test_manual_snapshot_never_opens_adb_after_stop(monkeypatch):
    popen = Mock()
    monkeypatch.setattr(live.subprocess, "Popen", popen)
    stop = threading.Event()
    stop.set()
    with pytest.raises(live.LiveCaptureError, match="已停止"):
        live.snapshot_jpeg(config(), stop)
    popen.assert_not_called()


def test_snapshot_command_failure_hides_executable_and_private_paths(monkeypatch):
    commands = []

    def launch(args, **kwargs):
        commands.append(args)
        raise OSError("unavailable /private/home/device")

    monkeypatch.setattr(live.subprocess, "Popen", launch)
    stop = threading.Event()
    with pytest.raises(live.LiveCaptureError, match="ADB") as error:
        live.snapshot_jpeg(config(), stop)
    assert "private" not in str(error.value)
    assert commands == [["configured-adb", "-s", "192.0.2.1:5555", "exec-out", "screencap", "-p"]]
    assert not stop.is_set()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="optional FFmpeg integration")
@pytest.mark.parametrize("cancel", [True, False])
def test_blocked_snapshot_reaps_both_processes_on_cancel_or_timeout(monkeypatch, cancel):
    adb = [sys.executable, "-B", "-c", "import time; time.sleep(8)"]
    ffmpeg = shutil.which("ffmpeg")
    monkeypatch.setattr(live, "_tools", lambda _: (adb, ffmpeg))
    monkeypatch.setattr(live, "_SNAPSHOT_TIMEOUT", 4 if cancel else 0.2)
    children = []
    launch = subprocess.Popen

    def track(*args, **kwargs):
        child = launch(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(live.subprocess, "Popen", track)
    stop = threading.Event()
    timer = threading.Timer(0.2, stop.set)
    if cancel:
        timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(live.LiveCaptureError, match="已停止" if cancel else "超时"):
            live.snapshot_jpeg(config(), stop)
    finally:
        timer.cancel()
    assert time.monotonic() - started < 2
    assert stop.is_set() == cancel
    assert len(children) == 2 and all(p.poll() is not None and p.stdout.closed for p in children)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="optional FFmpeg integration")
def test_static_screenrecord_without_next_picture_falls_back_to_live_screenshot(monkeypatch):
    # A real Annex-B picture with no following delimiter. Keep stdout open,
    # just as screenrecord does when the device is completely static.
    ffmpeg = shutil.which("ffmpeg")
    sample = subprocess.run([
        ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "color=black:s=320x180:r=1",
        "-frames:v", "1", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-f", "h264", "pipe:1",
    ], capture_output=True, timeout=8)
    if sample.returncode:
        pytest.skip("FFmpeg test fixture requires libx264 and lavfi")
    png = subprocess.check_output([
        ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=1280x720:r=1",
        "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1",
    ], timeout=8)
    fake_adb = [
        sys.executable, "-B", "-c",
        "import sys,time\n"
        "if 'screenrecord' in sys.argv:\n"
        f" sys.stdout.buffer.write({sample.stdout!r}); sys.stdout.flush(); time.sleep(10)\n"
        "elif 'screencap' in sys.argv:\n"
        f" sys.stdout.buffer.write({png!r})\n",
    ]
    monkeypatch.setattr(live, "_tools", lambda _: (fake_adb, ffmpeg))
    monkeypatch.setattr(live, "_scrcpy", Mock(side_effect=live._SourceError("scrcpy 未就绪")))
    monkeypatch.setattr(live, "_SCREENRECORD_FIRST_FRAME_TIMEOUT", 0.5)
    statuses, frames = [], []
    stop = threading.Event()

    def receive(frame):
        frames.append(frame)
        stop.set()

    live.stream_frames(config(), stop, receive, statuses.append)
    assert "截图预览" in statuses[-1]
    assert len(frames) == 1
    frame = frames[0]
    assert frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")
    sof = frame.index(b"\xff\xc0")
    assert int.from_bytes(frame[sof + 5:sof + 7], "big") == 540
    assert int.from_bytes(frame[sof + 7:sof + 9], "big") == 960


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
