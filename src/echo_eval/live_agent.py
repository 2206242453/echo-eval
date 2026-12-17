"""Interactive S50 preview and one-at-a-time, on-site speech playback."""
from __future__ import annotations

import base64
import io
import json
import re
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Callable

from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.sync.client import ClientConnection

from echo_eval.cloud_transport import AgentTLSError, connect
from echo_eval.config import AppConfig, load_config
from echo_eval.live_audio import PcmError, PcmStream, pcm_supported
from echo_eval.live_capture import LiveCaptureError, snapshot_jpeg, stream_frames
from echo_eval.stimulus.audio import AudioPlayError, play_audio_file
from echo_eval.stimulus.tts import DEFAULT_EDGE_VOICE, TtsError, synthesize


_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_VOICE = re.compile(r"zh-CN-[A-Za-z]{1,50}Neural")
_MAX_WAKE_BYTES = 2 * 1024 * 1024
_REFRESH_INTERVAL = 1.0
_HANDSHAKE_ATTEMPTS = 3
_HANDSHAKE_BUDGET = 12.0


def valid_session(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(value.get(key), str) and _ID.fullmatch(value[key]) for key in ("id", "token")
    )


def _write_wake(encoded: str, path: Path) -> None:
    raw = base64.b64decode(encoded, validate=True)
    if not 0 < len(raw) <= _MAX_WAKE_BYTES:
        raise ValueError("wake size")
    with wave.open(io.BytesIO(raw), "rb") as wav:
        count = wav.getnframes()
        if not 0 < count <= wav.getframerate() * 60:
            raise ValueError("wake duration")
        if len(wav.readframes(count)) != count * wav.getnchannels() * wav.getsampwidth():
            raise ValueError("truncated wake audio")
    path.write_bytes(raw)


def _speak(cfg: AppConfig, request: dict, stop: threading.Event, status: Callable[[str, str], None]) -> None:
    text = request.get("text")
    voice = request.get("voice") or DEFAULT_EDGE_VOICE
    if (not isinstance(text, str) or not 0 < len(text.strip()) <= 200
            or not isinstance(voice, str) or (voice != "sapi" and not _VOICE.fullmatch(voice))
            or not isinstance(request.get("wake", False), bool)):
        raise ValueError("invalid speech request")
    if voice == "sapi" and not sys.platform.startswith("win"):
        raise TtsError("SAPI 仅支持 Windows")

    def generate(content: str, path: Path) -> None:
        # Always synthesize at the laptop after receiving this utterance. This
        # deliberately bypasses batch voice assets, even for a repeated text.
        result = synthesize(
            content, path, backend="sapi" if voice == "sapi" else "edge",
            voice="" if voice == "sapi" else voice, rate=cfg.tts.rate,
            ffmpeg_path=cfg.capture.ffmpeg_path, fallback_sapi=cfg.tts.fallback_sapi,
        )
        if result.backend == "edge_fallback_sapi":
            status("info", "所选音色不可用，已使用现场 Windows 系统语音。")

    def play(path: Path) -> None:
        if not stop.is_set():
            play_audio_file(path, ffmpeg_path=cfg.capture.ffmpeg_path, stop_event=stop)

    with tempfile.TemporaryDirectory(prefix="echo-live-") as tmp:
        command = Path(tmp) / "command.wav"
        wake = Path(tmp) / "wake.wav"
        status("synthesizing", "现场笔记本正在合成指令语音。")
        if stop.is_set():
            return
        generate(text.strip(), command)
        if stop.is_set():
            return
        if request.get("wake"):
            if request.get("wakeWav") is not None:
                _write_wake(request["wakeWav"], wake)
            else:
                status("synthesizing", "正在现场合成唤醒词。")
                if stop.is_set():
                    return
                generate(cfg.run.wake_text, wake)
            if stop.is_set():
                return
            status("waking", "正在播放唤醒词。")
            play(wake)
            if stop.is_set():
                return
            status("waiting", "唤醒词已播完，等待 2 秒。")
            if stop.wait(2):
                return
        status("playing", "正在外放指令语音。")
        play(command)


class _Session:
    def __init__(self, socket: ClientConnection, cfg: AppConfig, stop: threading.Event, log: Callable[[str], None]):
        self.socket = socket
        self.cfg = cfg
        self.stop = stop
        self.log = log
        self.ready = threading.Event()
        self.condition = threading.Condition()
        self.frame: bytes | None = None
        self.speaker: threading.Thread | None = None
        self.pcm: PcmStream | None = None
        self.playing: tuple[PcmStream, str] | None = None
        self.refresh: threading.Thread | None = None
        self.next_refresh = 0.0
        self.seen: set[str] = set()

    def status(self, phase: str, message: str, uid: str = "") -> None:
        if self.stop.is_set():
            return
        payload = {"type": "status", "phase": phase, "message": message[:300]}
        if uid:
            payload["utteranceId"] = uid
        try:
            self.socket.send(json.dumps(payload, ensure_ascii=False))
        except (ConnectionClosed, OSError):
            self.stop.set()

    def _on_frame(self, frame: bytes) -> None:
        # Never queue up old views when the site uplink is slower than capture.
        with self.condition:
            if self.stop.is_set():
                return
            self.frame = frame
            self.condition.notify()

    def _send_frames(self) -> None:
        try:
            while not self.stop.is_set():
                with self.condition:
                    self.condition.wait_for(
                        lambda: self.frame is not None or self.playing is not None or self.stop.is_set(), timeout=0.2,
                    )
                    frame, self.frame = self.frame, None
                    playing, self.playing = self.playing, None
                if playing and playing[0] is self.pcm:
                    self.status("playing", playing[1], playing[0].uid)
                if frame is None or self.stop.is_set():
                    continue
                self.socket.send(frame)
                if not self.ready.is_set():
                    self.ready.set()
                    self.log(f"已向云端发送 S50 首帧（{len(frame)} 字节）。")
                    self.status("ready", "已收到 S50 画面，可以发送语音。")
        except (ConnectionClosed, OSError) as exc:
            if not self.stop.is_set():
                self.log(f"发送 S50 画面失败（{type(exc).__name__}）。")
            self.stop.set()

    def _info(self, message: str) -> None:
        if not self.stop.is_set():
            self.log(f"实时画面：{message}")
            self.status("info", message)

    def _capture(self) -> None:
        try:
            stream_frames(self.cfg, self.stop, self._on_frame, self._info)
            if not self.stop.is_set():
                raise LiveCaptureError("S50 画面已中断，请重新连接。")
        except Exception as exc:
            if not self.stop.is_set():
                message = str(exc) if isinstance(exc, LiveCaptureError) else "无法获取 S50 画面，请检查现场 ADB 连接和录屏工具。"
                self.log(f"实时画面获取失败（{type(exc).__name__}）：{message}")
                self.status("error", message)
        finally:
            self.stop.set()

    def _snapshot(self) -> None:
        # Use the same latest-frame buffer as the video sender, even before the
        # first video frame. Failure of this optional capture is non-fatal.
        try:
            self._info("正在手动刷新 S50 画面。")
            if self.stop.is_set():
                return
            frame = snapshot_jpeg(self.cfg, self.stop)
            self._on_frame(frame)
            self._info(f"手动刷新完成，已获取 S50 画面（{len(frame)} 字节）。")
        except Exception as exc:
            message = str(exc) if isinstance(exc, LiveCaptureError) else f"截图失败（{type(exc).__name__}）"
            self._info(f"手动刷新失败，{message}。视频流继续运行。")

    def _request_refresh(self) -> None:
        # Called only from the reader. Coalesce repeated clicks without
        # blocking reception of a stop or an utterance.
        now = time.monotonic()
        if self.stop.is_set() or now < self.next_refresh or (self.refresh and self.refresh.is_alive()):
            return
        self.next_refresh = now + _REFRESH_INTERVAL
        self.refresh = threading.Thread(target=self._snapshot, name="echo-live-refresh", daemon=True)
        self.refresh.start()

    def _run_speech(self, request: dict, pcm: PcmStream | None) -> None:
        uid = request["utteranceId"]
        phase = "done"

        def status(stage: str, message: str) -> None:
            if pcm and stage == "playing":
                # Never block the audio pump behind an in-flight JPEG send.
                with self.condition:
                    self.playing = (pcm, message)
                    self.condition.notify()
                return
            self.status(stage, message, uid)

        try:
            if pcm:
                message = pcm.play(self.stop, status)
            else:
                _speak(self.cfg, request, self.stop, status)
                message = "指令语音已播放完毕。"
        except Exception as exc:
            phase = "error"
            self.log(f"实时体验播报失败（{type(exc).__name__}）。")
            if pcm:
                message = str(exc) if isinstance(exc, PcmError) else "现场实时语音播放失败，请检查笔记本的默认播放设备。"
            elif isinstance(exc, AudioPlayError):
                message = "现场播放失败，请检查笔记本扬声器和 ffplay。"
            elif isinstance(exc, TtsError):
                message = "现场合成失败，请检查网络和音色，或在 Windows 上选择系统语音。"
            else:
                message = "播报失败，请检查语料、音色及唤醒录音。"
        # Release the speaker before notifying the client that it can send again.
        self.pcm = None
        self.speaker = None
        status(phase, message)

    def _accept(self, request: dict) -> None:
        uid = request.get("utteranceId")
        if not isinstance(uid, str) or not _ID.fullmatch(uid) or uid in self.seen:
            return
        self.seen.add(uid)
        if not self.ready.is_set():
            self.status("error", "画面尚未就绪，请稍后发送。", uid)
        elif self.speaker:
            self.status("error", "上一条指令仍在播报，请稍后发送。", uid)
        elif request.get("type") == "mic-start" and not pcm_supported():
            self.status("error", "实时语音外放需要支持 Windows 音频输出的现场 Agent。", uid)
        else:
            self.pcm = PcmStream(uid) if request.get("type") == "mic-start" else None
            self.speaker = threading.Thread(target=self._run_speech, args=(request, self.pcm), daemon=True)
            self.speaker.start()

    def run(self) -> None:
        self.status("starting", "现场笔记本正在获取 S50 画面。")
        sender = threading.Thread(target=self._send_frames, daemon=True)
        capture = threading.Thread(target=self._capture, daemon=True)
        sender.start()
        capture.start()
        try:
            while not self.stop.is_set():
                try:
                    raw = self.socket.recv(timeout=0.2)
                except TimeoutError:
                    continue
                if self.stop.is_set():
                    break
                if isinstance(raw, bytes):
                    if (pcm := self.pcm) is not None:
                        pcm.feed(raw)
                    del raw, pcm
                    continue
                request = json.loads(raw)
                if not isinstance(request, dict) or request.get("type") == "stop":
                    break
                if request.get("type") in ("speak", "mic-start"):
                    self._accept(request)
                elif request.get("type") in ("mic-stop", "mic-cancel"):
                    if (pcm := self.pcm) and pcm.uid == request.get("utteranceId"):
                        pcm.finish(cancel=request["type"] == "mic-cancel")
                elif request.get("type") == "refresh":
                    self._request_refresh()
                del raw, request
        finally:
            self.stop.set()
            with self.condition:
                self.condition.notify()
            if (pcm := self.pcm) is not None:
                pcm.finish(cancel=True)
            if (speaker := self.speaker) is not None:
                speaker.join(timeout=0.8)
            if self.refresh:
                self.refresh.join(timeout=0.8)
            capture.join(timeout=2)
            sender.join(timeout=0.2)


def _connection_error(exc: Exception) -> str:
    # HTTP responses, socket close reasons and exception text can contain
    # arbitrary remote data. Only log the type and numeric status.
    if isinstance(exc, AgentTLSError):
        return exc.reason
    if isinstance(exc, InvalidStatus):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, ConnectionClosed):
        return f"WebSocket 关闭码 {exc.rcvd.code if exc.rcvd else 1006}"
    if isinstance(exc, TimeoutError):
        return "连接超时"
    return type(exc).__name__


def run_live_session(origin: str, agent_id: str, session: dict, config: Path,
                     stop: threading.Event, log: Callable[[str], None]) -> None:
    """Retry only the opening handshake. Never reconnect an accepted session."""
    try:
        if stop.is_set() or not valid_session(session):
            return
        headers = {
            "x-echo-agent": agent_id, "x-echo-live-id": session["id"], "x-echo-live-token": session["token"],
            "x-echo-live-refresh": "1",
        }
        if pcm_supported():
            headers["x-echo-live-pcm"] = "1"
        deadline = time.monotonic() + _HANDSHAKE_BUDGET
        accepted = False
        for attempt in range(1, _HANDSHAKE_ATTEMPTS + 1):
            remaining = deadline - time.monotonic()
            if stop.is_set() or remaining <= 0:
                return
            stage = "连接实时体验视频通道"
            log(f"正在{stage}（{attempt}/{_HANDSHAKE_ATTEMPTS}）。")
            try:
                with connect(origin + "/ws/live-agent", additional_headers=headers,
                             max_size=4 * 1024 * 1024, open_timeout=min(3.5, remaining), close_timeout=0.5,
                             ping_interval=10, ping_timeout=10) as socket:
                    if stop.is_set():
                        return
                    stage = "等待云端视频通道就绪"
                    hello = json.loads(socket.recv(timeout=max(0, min(2.5, deadline - time.monotonic()))))
                    if stop.is_set():
                        return
                    if not isinstance(hello, dict) or hello.get("type") != "ready":
                        log("实时体验视频通道未返回就绪消息，请确认云端和 Agent 的版本。")
                        return
                    accepted = True
                    log("已连接实时体验视频通道。")
                    stage = "读取现场设备配置"
                    cfg = load_config(config)
                    stage = "运行实时体验视频通道"
                    _Session(socket, cfg, stop, log).run()
                    return
            except Exception as exc:
                if stop.is_set():
                    return
                delay = 0.4 * attempt
                retry = (not accepted and attempt < _HANDSHAKE_ATTEMPTS and time.monotonic() + delay < deadline
                         and isinstance(exc, (OSError, WebSocketException)))
                if isinstance(exc, AgentTLSError) or (isinstance(exc, InvalidStatus) and exc.response.status_code in (401, 403, 404)):
                    retry = False
                log(f"{stage}失败（{_connection_error(exc)}）。" + ("准备重试。" if retry else "请重新开始体验。"))
                if not retry or stop.wait(delay):
                    return
    finally:
        stop.set()
