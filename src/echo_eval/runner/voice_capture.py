"""Windows acoustic capture and the S50 timing-event stream."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes
import json
import re
import subprocess
import threading
import time
import uuid
import wave
from pathlib import Path

from echo_eval.device.secperf import SECPERF_LOGCAT_TAG
from echo_eval.device.secperf_sdk import TEXT_TIMING_LOGCAT_TAG
from echo_eval.runner.pcm_microphone import PcmMicrophone
from echo_eval.runner.voice_clock import observe_clock

TAG = re.compile(r"\bAISF_VOICE_(?:TIMING|TIMEING)\s*:\s*(\{.*)")
MARKER = re.compile(r"\bEchoEvalVoice\s*:\s*(\w+)\s*$")


def timing_event(line):
    match = TAG.search(line)
    if match:
        try:
            event, _ = json.JSONDecoder().raw_decode(match[1])
            if isinstance(event, dict) and isinstance(event.get("event"), str):
                observe_clock(event)
                return event
        except ValueError:
            pass
    return None


def assistant_players(dump, pid):
    """S50 AudioService current players and recent transitions, keyed by player ID."""
    if not re.search(r"(?m)^\s*players:\s*$", dump):
        return None
    owned = set()
    states, current, starts = {}, {}, {}
    for line in dump.splitlines():
        item = re.search(r"\bpiid:(\d+)\b", line)
        if not item:
            continue
        player = int(item[1])
        if (re.search(r"\b(?:u|uid)/pid:\d+/" + str(pid) + r"\b", line)
                and "usage=USAGE_ASSISTANT " in line and "content=CONTENT_TYPE_SPEECH " in line):
            owned.add(player)
        state = re.search(r"\bstate:(started|paused|stopped|idle|released)\b", line)
        if "AudioPlaybackConfiguration piid:" in line and state:
            current[player] = state[1]
        elif state:
            states[player] = state[1]
            if state[1] == "started":
                starts[player] = line.strip()
        elif "releasing player piid:" in line:
            states[player] = "released"
    return {p: (current.get(p, states.get(p, "unknown")), starts.get(p)) for p in owned}


def wake_identity(event):
    if event.get("request_id"):
        return ("request", event["request_id"])
    if event.get("run") and event.get("generation") is not None:
        return ("generation", event["run"], event["generation"])
    return None


class TimingStream:
    tags = ("AISF_VOICE_TIMING:V", "AISF_VOICE_TIMEING:V", "LogService:V", "EchoEvalVoice:I", "*:S")
    parse_event = staticmethod(timing_event)
    include_secperf = False

    def __init__(self, adb, directory):
        self.adb = adb
        self.raw = directory / "s50-timing.log"
        self.err = directory / "logcat-error.txt"
        self.items = []
        self.file_keys = set()
        self.marks = {}
        self.condition = threading.Condition()
        self.process = None
        self.ended = False
        self.reader_error = ""

    def __enter__(self):
        with self.err.open("wb") as errors:
            self.process = subprocess.Popen([self.adb.adb_bin, "-s", self.adb.serial, "logcat",
                "-v", "threadtime", "-T", "1", *self.tags], stdout=subprocess.PIPE, stderr=errors)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        return self

    def _read(self):
        seen = set()
        try:
            with self.raw.open("w", encoding="utf-8") as log:
                for data in self.process.stdout:
                    line = data.decode("utf-8", errors="replace").rstrip()
                    marker = MARKER.search(line)
                    event = self.parse_event(line)
                    if not marker and not event:
                        if self.include_secperf and (SECPERF_LOGCAT_TAG.search(line) or TEXT_TIMING_LOGCAT_TAG.search(line)):
                            log.write(line + "\n")
                            log.flush()
                        continue
                    log.write(line + "\n")
                    log.flush()
                    with self.condition:
                        if marker:
                            self.marks.setdefault(marker[1],len(self.items))
                        if event:
                            wire = {k:v for k,v in event.items() if k != "clock_offset_ms"}
                            key = json.dumps(wire, sort_keys=True, ensure_ascii=False)
                            if key not in seen and (event.get("run"), event.get("record_seq")) not in self.file_keys:
                                seen.add(key)
                                self.items.append(event)
                        self.condition.notify_all()
        except Exception as exc:
            self.reader_error = str(exc)
        finally:
            with self.condition:
                self.ended = True
                self.condition.notify_all()

    def check_live(self):
        if self.ended or self.process.poll() is not None:
            raise RuntimeError("S50 日志采集中断：" + (self.reader_error or self.err.read_text(encoding="utf8", errors="replace")))

    def mark(self):
        token = uuid.uuid4().hex
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.check_live()
            # A new logcat -T 1 reader can attach just after the original marker.
            # Retransmit the same token until this reader acknowledges it.
            self.adb.shell("log -p i -t EchoEvalVoice " + token, timeout=max(.1,deadline-time.monotonic()))
            with self.condition:
                self.condition.wait_for(lambda: token in self.marks or self.ended,
                                        timeout=max(0,min(1.2,deadline-time.monotonic())))
                self.check_live()
                if token in self.marks:
                    return self.marks[token]
        raise RuntimeError("未收到本轮 logcat 起点标记，请检查 S50 日志通道")

    def wait_wake(self, start, timeout, seen=()):
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                self.check_live()
                for item in self.items[start:]:
                    if item["event"] == "WAKE_ACCEPTED" and wake_identity(item) not in seen:
                        return item
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.condition.wait(remaining)

    def __exit__(self, *args):
        self.process.terminate()
        try:
            self.process.wait(3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join()
        self.process.stdout.close()


class SecPerfTimingStream(TimingStream):
    tags = ("SecPerf:V", "AISF_TEXT_TIMING:V", *TimingStream.tags)
    include_secperf = True


@contextmanager
def WindowsMicrophone(path):
    with ExitStack() as stack:
        try:
            mic = stack.enter_context(PcmMicrophone(path))
        except (OSError, RuntimeError) as exc:
            print(f"实时录音输入不可用，切换为 MCI 录音并用播放器判断结束：{exc}", flush=True)
            mic = stack.enter_context(_MciMicrophone(path))
        yield mic


class _MciMicrophone:
    levels = None

    """Record the default Windows input. MCI event times are diagnostic only."""
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.alias = "voice" + uuid.uuid4().hex
        self.winmm = ctypes.WinDLL("winmm")
        self.winmm.mciSendStringW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]

    def command(self, cmd):
        code = self.winmm.mciSendStringW(cmd, None, 0, None)
        if code:
            message = ctypes.create_unicode_buffer(256)
            self.winmm.mciGetErrorStringW(code, message, len(message))
            raise RuntimeError(f"麦克风 {cmd.split()[0]} 失败 ({code}) {message.value}")

    def __enter__(self):
        self.command("open new type waveaudio alias " + self.alias)
        try:
            try:
                self.command("set " + self.alias + " channels 1 samplespersec 16000 bitspersample 16 alignment 2 bytespersec 32000")
            except RuntimeError:
                # Some MCI drivers only expose their default capture format.
                pass
            self.command("record " + self.alias)
        except BaseException:
            self.command("close " + self.alias)
            raise
        return self

    def __exit__(self, *args):
        try:
            self.command("stop " + self.alias)
            self.command(f'save {self.alias} "{self.path}"')
            with wave.open(str(self.path), "rb") as wav:
                if not wav.getnframes():
                    raise RuntimeError("麦克风录音为空")
        finally:
            self.command("close " + self.alias)
