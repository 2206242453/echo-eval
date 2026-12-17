"""Interactive S50 preview and one-at-a-time, on-site speech playback."""
from __future__ import annotations

import base64
import io
import json
import re
import sys
import tempfile
import threading
import wave
from pathlib import Path
from typing import Callable

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

from echo_eval.config import AppConfig, load_config
from echo_eval.live_capture import LiveCaptureError, stream_frames
from echo_eval.stimulus.audio import AudioPlayError, play_audio_file
from echo_eval.stimulus.tts import DEFAULT_EDGE_VOICE, TtsError, synthesize


_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_VOICE = re.compile(r"zh-CN-[A-Za-z]{1,50}Neural")
_MAX_WAKE_BYTES = 2 * 1024 * 1024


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
            self.frame = frame
            self.condition.notify()

    def _send_frames(self) -> None:
        try:
            while not self.stop.is_set():
                with self.condition:
                    self.condition.wait_for(lambda: self.frame is not None or self.stop.is_set(), timeout=0.2)
                    frame, self.frame = self.frame, None
                if frame is None or self.stop.is_set():
                    continue
                self.socket.send(frame)
                if not self.ready.is_set():
                    self.ready.set()
                    self.status("ready", "已收到 S50 画面，可以发送语音。")
        except (ConnectionClosed, OSError):
            self.stop.set()

    def _capture(self) -> None:
        try:
            stream_frames(self.cfg, self.stop, self._on_frame, lambda msg: self.status("info", msg))
            self.status("error", "S50 画面已中断，请重新连接。")
        except Exception as exc:
            self.log(f"实时画面获取失败（{type(exc).__name__}）。")
            self.status("error", str(exc) if isinstance(exc, LiveCaptureError)
                        else "无法获取 S50 画面，请检查现场 ADB 连接和录屏工具。")
        finally:
            self.stop.set()

    def _run_speech(self, request: dict) -> None:
        uid = request["utteranceId"]
        try:
            _speak(self.cfg, request, self.stop, lambda phase, msg: self.status(phase, msg, uid))
        except Exception as exc:
            self.log(f"实时体验播报失败（{type(exc).__name__}）。")
            if isinstance(exc, AudioPlayError):
                message = "现场播放失败，请检查笔记本扬声器和 ffplay。"
            elif isinstance(exc, TtsError):
                message = "现场合成失败，请检查网络和音色，或在 Windows 上选择系统语音。"
            else:
                message = "播报失败，请检查语料、音色及唤醒录音。"
            self.status("error", message, uid)
        else:
            self.status("done", "指令语音已播放完毕。", uid)

    def _accept(self, request: dict) -> None:
        uid = request.get("utteranceId")
        if not isinstance(uid, str) or not _ID.fullmatch(uid) or uid in self.seen:
            return
        self.seen.add(uid)
        if not self.ready.is_set():
            self.status("error", "画面尚未就绪，请稍后发送。", uid)
        elif self.speaker and self.speaker.is_alive():
            self.status("error", "上一条指令仍在播报，请稍后发送。", uid)
        else:
            self.speaker = threading.Thread(target=self._run_speech, args=(request,), daemon=True)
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
                if self.stop.is_set() or not isinstance(raw, str):
                    break
                request = json.loads(raw)
                if not isinstance(request, dict) or request.get("type") == "stop":
                    break
                if request.get("type") == "speak":
                    self._accept(request)
                del raw, request
        finally:
            self.stop.set()
            with self.condition:
                self.condition.notify()
            if self.speaker:
                self.speaker.join(timeout=0.8)
            capture.join(timeout=2)
            sender.join(timeout=0.2)


def run_live_session(origin: str, agent_id: str, session: dict, config: Path,
                     stop: threading.Event, log: Callable[[str], None]) -> None:
    """Open one media channel, scoped to this session only. Never replay on reconnect."""
    try:
        if stop.is_set() or not valid_session(session):
            return
        headers = {
            "x-echo-agent": agent_id, "x-echo-live-id": session["id"], "x-echo-live-token": session["token"],
        }
        with connect(origin + "/ws/live-agent", additional_headers=headers, proxy=None, compression=None,
                     max_size=4 * 1024 * 1024, open_timeout=5, close_timeout=1,
                     ping_interval=10, ping_timeout=10) as socket:
            hello = json.loads(socket.recv(timeout=5))
            if stop.is_set() or not isinstance(hello, dict) or hello.get("type") != "ready":
                return
            log("已连接实时体验视频通道。")
            _Session(socket, load_config(config), stop, log).run()
    except ConnectionClosed:
        pass
    except Exception as exc:
        log(f"实时体验连接失败（{type(exc).__name__}）。")
    finally:
        stop.set()
