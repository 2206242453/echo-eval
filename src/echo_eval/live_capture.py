"""S50 video preview and one-shot fallback frames, never recorded to disk."""
from __future__ import annotations

import os
import re
import secrets
import socket
import struct
import subprocess
import threading
import time
from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from echo_eval.capture.frames import FrameExtractError, resolve_ffmpeg
from echo_eval.capture.scrcpy_record import ScrcpyError, resolve_scrcpy_bin
from echo_eval.config import AppConfig
from echo_eval.device.adb import AdbClient, AdbError, _adb_env

# The S50 (hi3781v730) produces valid but black H.264 at 960x600.
# Capture at the verified 1024x640 and scale only the outgoing JPEG to 960.
_SCRCPY_MAX_SIZE = 1024
_PREVIEW_LONG_EDGE = 960
_FPS = 5
_MAX_JPEG = 512 * 1024
_FIRST_FRAME_TIMEOUT = 8.0
_SCREENRECORD_FIRST_FRAME_TIMEOUT = 3.0
_SNAPSHOT_TIMEOUT = 5.0
_SNAPSHOT_INTERVAL = 1.0
_SCALE = (f"scale={_PREVIEW_LONG_EDGE}:{_PREVIEW_LONG_EDGE}:"
          "force_original_aspect_ratio=decrease:force_divisible_by=2:flags=bilinear")
_RECORD_SECONDS = 170
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class LiveCaptureError(RuntimeError):
    """Safe to display to the operator."""


class _SourceError(LiveCaptureError):
    """An error for which switching to screenrecord may help."""


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        with suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait(timeout=1)


def _command(
    argv: list[str], reason: str, *, timeout: float = 3, stop: threading.Event | None = None,
) -> str:
    if stop and stop.is_set():
        raise _SourceError("已停止预览")
    try:
        with subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=_adb_env(), creationflags=_NO_WINDOW,
        ) as proc:
            deadline = time.monotonic() + timeout
            try:
                while True:
                    if stop and stop.is_set():
                        raise _SourceError("已停止预览")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _SourceError(reason + "（超时）")
                    try:
                        output, _ = proc.communicate(timeout=min(0.15, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if proc.returncode:
                    raise _SourceError(reason)
                return output.decode("utf-8", errors="replace").strip()
            finally:
                _terminate(proc)
    except (OSError, subprocess.SubprocessError) as exc:
        raise _SourceError(reason) from exc


def _cleanup(argv: list[str]) -> None:
    with suppress(_SourceError):
        _command(argv, "清理取流资源失败", timeout=0.75)


def _server_files(path: str, stop: threading.Event) -> tuple[str, Path]:
    try:
        binary = Path(resolve_scrcpy_bin(path)).resolve()
    except ScrcpyError as exc:
        raise _SourceError("未找到 scrcpy") from exc
    version = _command([str(binary), "--version"], "无法读取 scrcpy 版本", stop=stop)
    match = re.search(r"\bscrcpy (\d+\.\d+(?:\.\d+)?)(?=\s|$)", version)
    if not match or int(match[1].split(".")[0]) < 2:
        raise _SourceError("scrcpy 版本不支持独立视频流")
    for server in (
        Path(os.environ.get("SCRCPY_SERVER_PATH", "")),
        binary.with_name("scrcpy-server"),
        binary.parent.parent / "share" / "scrcpy" / "scrcpy-server",
    ):
        if server.is_file():
            return match[1], server
    raise _SourceError("缺少与 scrcpy 配套的 scrcpy-server 文件")


def _connect(port: int, proc: subprocess.Popen, stop: threading.Event) -> socket.socket:
    # ADB can accept and immediately close connections before app_process is ready.
    # The single dummy byte identifies a successful connection, even on a static screen.
    deadline = time.monotonic() + 6
    while not stop.is_set() and proc.poll() is None and time.monotonic() < deadline:
        channel = None
        try:
            channel = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            if channel.recv(1) == b"\0":
                return channel
        except OSError:
            pass
        if channel is not None:
            channel.close()
        stop.wait(0.1)
    raise _SourceError("未能建立 scrcpy 视频通道")


@contextmanager
def _scrcpy(adb: list[str], path: str, stop: threading.Event) -> Iterator[tuple[subprocess.Popen, socket.socket]]:
    version, server = _server_files(path, stop)
    # Unique socket and remote file, independent of another scrcpy on the same S50.
    scid = f"{secrets.randbits(31):08x}"
    remote = f"/data/local/tmp/echo-preview-{scid}.jar"
    with ExitStack() as stack:
        if stop.is_set():
            raise _SourceError("已停止预览")
        stack.callback(_cleanup, [*adb, "shell", "rm", "-f", remote])
        _command([*adb, "push", str(server), remote], "推送 scrcpy-server 失败", stop=stop)
        if stop.is_set():
            raise _SourceError("已停止预览")
        # Let forward return its allocated port even if stop is signalled mid-command.
        port = _command([*adb, "forward", "tcp:0", f"localabstract:scrcpy_{scid}"],
                        "建立 ADB 端口转发失败", timeout=1)
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) <= 65535:
            raise _SourceError("ADB 未返回有效的转发端口")
        stack.callback(_cleanup, [*adb, "forward", "--remove", f"tcp:{port}"])
        if stop.is_set():
            raise _SourceError("已停止预览")
        # scrcpy 2.0 predates the raw_stream option. Suppress its announcements
        # explicitly, or the first device name is parsed as a packet length.
        stream_options = (["send_device_meta=false", "send_codec_meta=false"]
                          if version.split(".")[:2] == ["2", "0"] else ["raw_stream=true"])
        cmd = [
            *adb, "shell", "-T", f"CLASSPATH={remote}", "app_process", "/",
            "com.genymobile.scrcpy.Server", version, f"scid={scid}", "tunnel_forward=true",
            "audio=false", "control=false", "power_on=false", "cleanup=false",
            *stream_options, "send_dummy_byte=true", "send_frame_meta=true", "video_codec=h264",
            f"max_size={_SCRCPY_MAX_SIZE}", f"max_fps={_FPS}", "video_bit_rate=2000000",
        ]
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW, env=_adb_env(),
            )
        except OSError as exc:
            raise _SourceError("无法启动 scrcpy 服务") from exc
        stack.callback(_terminate, proc)
        channel = stack.enter_context(_connect(int(port), proc, stop))
        yield proc, channel


def _decoder_cmd(ffmpeg: str) -> list[str]:
    # Use passthrough instead of an FPS filter, which can hold the last image
    # indefinitely while the Android encoder is idle.
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-probesize", "32",
        "-flags", "low_delay", "-threads", "1", "-f", "h264", "-i", "pipe:0",
        "-map", "0:v:0", "-an", "-vf", _SCALE,
        "-fps_mode", "passthrough", "-c:v", "mjpeg", "-q:v", "7", "-threads", "1",
        "-flush_packets", "1", "-f", "mpjpeg", "pipe:1",
    ]


def _read_jpegs(stream: BinaryIO) -> Iterator[bytes]:
    # Multipart lengths avoid false JPEG boundaries inside metadata and cap memory.
    while line := stream.readline(256):
        if not line.lower().startswith(b"content-length:"):
            continue
        size = line.partition(b":")[2].strip()
        if not size.isdigit() or not 4 <= int(size) <= _MAX_JPEG or stream.readline(4).strip():
            raise LiveCaptureError("FFmpeg 返回的视频帧长度异常")
        frame = stream.read(int(size))
        if len(frame) != int(size) or not frame.startswith(b"\xff\xd8") or not frame.endswith(b"\xff\xd9"):
            raise LiveCaptureError("FFmpeg 视频帧不完整")
        yield frame


def _feed_video(channel: socket.socket, target: BinaryIO, closing: threading.Event) -> None:
    # Windows shutdown from another thread need not interrupt recv.
    channel.settimeout(0.2)

    def receive(size: int, *, allow_idle: bool = False) -> bytearray:
        packet = bytearray()
        last_data = time.monotonic()
        while len(packet) < size:
            if closing.is_set():
                raise ConnectionAbortedError
            try:
                chunk = channel.recv(min(65536, size - len(packet)))
            except socket.timeout:
                if (allow_idle and not packet) or time.monotonic() - last_data < _FIRST_FRAME_TIMEOUT:
                    continue
                raise _SourceError("scrcpy 视频帧接收超时")
            if not chunk:
                raise ConnectionAbortedError
            packet.extend(chunk)
            last_data = time.monotonic()
        return packet

    while not closing.is_set():
        # scrcpy Streamer.writeFrameMeta: 64-bit PTS/flags + 32-bit payload length.
        flags, size = struct.unpack(">QI", receive(12, allow_idle=True))
        if not 0 < size <= 4 * 1024 * 1024:
            raise _SourceError("scrcpy 视频帧格式不兼容")
        target.write(receive(size))
        # Delimit a complete picture so FFmpeg displays it immediately, even
        # if a static screen never emits a second frame. Skip codec config.
        if flags not in (1 << 62, 1 << 63):
            target.write(b"\0\0\0\1\x09\xf0")
        target.flush()


def _decode(
    ffmpeg: str, source: subprocess.Popen, channel: socket.socket | None,
    stop: threading.Event, on_frame: Callable[[bytes], None],
) -> None:
    try:
        decoder = subprocess.Popen(
            _decoder_cmd(ffmpeg), stdin=subprocess.PIPE if channel else source.stdout,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW,
        )
    except OSError as exc:
        raise LiveCaptureError("无法启动 FFmpeg，请检查现场 Agent 的 FFmpeg 路径") from exc
    latest: deque[bytes] = deque(maxlen=1)
    errors: list[LiveCaptureError] = []
    closing = threading.Event()

    def feed() -> None:
        try:
            _feed_video(channel, decoder.stdin, closing)
        except _SourceError as exc:
            errors.append(exc)
        except (OSError, ValueError):
            errors.append(_SourceError("scrcpy 视频通道已断开"))

    def drain() -> None:
        try:
            for frame in _read_jpegs(decoder.stdout):
                latest.append(frame)
        except LiveCaptureError as exc:
            errors.append(exc)
        except (OSError, ValueError):
            pass
        errors.append(_SourceError("视频解码中断，请检查 S50 和 FFmpeg"))

    workers = [threading.Thread(target=drain, name="live-jpeg", daemon=True)]
    if channel:
        workers.append(threading.Thread(target=feed, name="live-h264", daemon=True))
    try:
        for worker in workers:
            worker.start()
        # screenrecord has no packet lengths. FFmpeg may hold a single
        # picture indefinitely on an idle screen, waiting for the next NAL.
        first_timeout = _FIRST_FRAME_TIMEOUT
        if channel is None:
            first_timeout = min(first_timeout, _SCREENRECORD_FIRST_FRAME_TIMEOUT)
        deadline = time.monotonic() + first_timeout
        next_frame = 0.0
        while not stop.wait(0.03):
            now = time.monotonic()
            if latest and now >= next_frame:
                on_frame(latest.pop())
                next_frame = now + 1 / _FPS
            if errors:
                raise errors[0]
            if source.poll() is not None:
                raise _SourceError(f"录屏进程已退出（{source.returncode}），请检查 ADB 与录屏权限")
            if decoder.poll() is not None:
                raise _SourceError(f"视频解码进程已退出（{decoder.returncode}），请检查 FFmpeg 的 H.264 支持")
            if not next_frame and now > deadline:
                raise _SourceError("等待 S50 首帧超时，请检查设备连接及录屏权限")
    finally:
        closing.set()
        if channel:
            with suppress(OSError):
                channel.shutdown(socket.SHUT_RDWR)
        _terminate(decoder)
        for worker in workers:
            if worker.is_alive():
                worker.join(timeout=1)
        for pipe in (decoder.stdin, decoder.stdout):
            if pipe:
                with suppress(OSError):
                    pipe.close()


def _screenrecord(
    adb: list[str], ffmpeg: str, stop: threading.Event, on_frame: Callable[[bytes], None],
) -> None:
    cmd = [
        *adb, "exec-out", "screenrecord", "--output-format=h264", "--bit-rate", "2000000",
        "--time-limit", str(_RECORD_SECONDS), "-",
    ]
    while not stop.is_set():
        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=_adb_env(), creationflags=_NO_WINDOW,
            )
        except OSError as exc:
            raise LiveCaptureError("无法启动 ADB，请检查现场 Agent 的 ADB 路径") from exc
        try:
            _decode(ffmpeg, proc, None, stop, on_frame)
        except _SourceError:
            # Android screenrecord has a finite duration. Only roll over near that limit.
            if not stop.is_set() and time.monotonic() - started < _RECORD_SECONDS - 3:
                raise
        finally:
            _terminate(proc)
            proc.stdout.close()


def _tools(cfg: AppConfig) -> tuple[list[str], str]:
    try:
        adb = AdbClient(cfg.adb.resolved_serial, cfg.adb.adb_path)
        ffmpeg = resolve_ffmpeg(cfg.capture.ffmpeg_path)
    except (ValueError, AdbError) as exc:
        raise LiveCaptureError("请检查现场 Agent 的 S50 地址和 ADB 路径") from exc
    except FrameExtractError as exc:
        raise LiveCaptureError("现场 Agent 未找到 FFmpeg，请安装或配置路径") from exc
    return [adb.adb_bin, "-s", adb.serial], ffmpeg


def snapshot_jpeg(cfg: AppConfig, stop: threading.Event) -> bytes:
    """Get one scaled frame via ADB. Cancellation never stops the parent session."""
    if stop.is_set():
        raise LiveCaptureError("已停止预览")
    adb, ffmpeg = _tools(cfg)
    # Stream PNG directly to FFmpeg instead of buffering the full screenshot
    # in Python. Decode one bounded image, never a movie or sequence.
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
        "-max_pixels", "16777216", "-f", "image2pipe", "-c:v", "png", "-i", "pipe:0",
        "-frames:v", "1", "-vf", _SCALE, "-c:v", "mjpeg", "-q:v", "7", "-threads", "1",
        "-f", "image2pipe", "pipe:1",
    ]
    deadline = time.monotonic() + _SNAPSHOT_TIMEOUT
    with ExitStack() as stack:
        try:
            source = stack.enter_context(subprocess.Popen(
                [*adb, "exec-out", "screencap", "-p"], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_adb_env(), creationflags=_NO_WINDOW,
            ))
        except OSError as exc:
            raise LiveCaptureError("无法启动 ADB 截图，请检查现场 Agent 的 ADB 路径") from exc
        stack.callback(_terminate, source)
        if stop.is_set():
            raise LiveCaptureError("已停止预览")
        try:
            decoder = stack.enter_context(subprocess.Popen(
                cmd, stdin=source.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            ))
        except OSError as exc:
            raise LiveCaptureError("无法启动截图转换，请检查现场 Agent 的 FFmpeg 路径") from exc
        stack.callback(_terminate, decoder)
        source.stdout.close()
        while not stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LiveCaptureError("读取 S50 截图超时，请检查 ADB 连接和设备响应")
            try:
                frame, _ = decoder.communicate(timeout=min(0.1, remaining))
            except subprocess.TimeoutExpired:
                continue
            except OSError as exc:
                raise LiveCaptureError("读取截图失败，请检查现场 FFmpeg 和 ADB") from exc
            if source.poll() not in (None, 0):
                raise LiveCaptureError(f"ADB 截图失败（{source.returncode}），请确认 S50 已连接并允许截图")
            if decoder.returncode or not frame:
                raise LiveCaptureError("未能转换 S50 截图，请检查设备截图权限及 FFmpeg 的 PNG 和 MJPEG 支持")
            if not frame.startswith(b"\xff\xd8") or not frame.endswith(b"\xff\xd9") or len(frame) > _MAX_JPEG:
                raise LiveCaptureError("S50 截图格式异常或超过大小限制")
            return frame
        raise LiveCaptureError("已停止预览")


def _snapshot_preview(
    cfg: AppConfig, stop: threading.Event,
    on_frame: Callable[[bytes], None], on_status: Callable[[str], None],
) -> None:
    failures = 0
    while not stop.is_set():
        try:
            frame = snapshot_jpeg(cfg, stop)
        except LiveCaptureError as exc:
            if stop.is_set():
                return
            failures += 1
            if failures >= 2:
                raise LiveCaptureError(f"视频流和截图预览均不可用。{exc}") from exc
            on_status(f"{exc}，稍后重试截图")
        else:
            if stop.is_set():
                return
            failures = 0
            on_frame(frame)
        stop.wait(_SNAPSHOT_INTERVAL)


def stream_frames(
    cfg: AppConfig, stop: threading.Event,
    on_frame: Callable[[bytes], None], on_status: Callable[[str], None],
) -> None:
    """Run until stopped. Deliver only the newest JPEG, serially on this thread."""
    if stop.is_set():
        return
    base, ffmpeg = _tools(cfg)
    on_status(f"正在连接 S50 的 scrcpy 视频流（采集长边 {_SCRCPY_MAX_SIZE}，预览长边 {_PREVIEW_LONG_EDGE}）")
    try:
        with _scrcpy(base, cfg.capture.scrcpy_path, stop) as (proc, channel):
            _decode(ffmpeg, proc, channel, stop, on_frame)
    except LiveCaptureError as exc:
        if stop.is_set():
            return
        on_status(f"scrcpy 取流失败。{exc}，正在改用 Android screenrecord 视频流")
        try:
            _screenrecord(base, ffmpeg, stop, on_frame)
        except LiveCaptureError as fallback_error:
            if stop.is_set():
                return
            on_status(f"screenrecord 取流失败。{fallback_error}，已切换为 ADB 截图预览（每秒最多 1 帧）")
            _snapshot_preview(cfg, stop, on_frame, on_status)
