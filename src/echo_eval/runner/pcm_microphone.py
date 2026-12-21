"""Write the PC2 default input to WAV and meter the same 100 ms PCM buffers."""
from __future__ import annotations

import ctypes as ct
import math
import threading
import time
import wave
from collections import deque
from pathlib import Path


ACTIVITY_HIGH_PASS_HZ = 80.0


class ReplyLevels:
    """Meter high-passed PCM for activity only. Each recording owns its filter state."""
    def __init__(self):
        self.blocks = []
        self.lock = threading.Lock()
        self.error = None
        self._rate = None
        self._s1 = self._s2 = 0.0

    def activity_rms(self, samples, rate):
        # Second-order Butterworth high-pass, transposed direct form II.
        # Keep the delay elements across buffers to avoid a transient every 100 ms.
        if rate != self._rate:
            omega = math.tau * ACTIVITY_HIGH_PASS_HZ / rate
            cosine = math.cos(omega)
            alpha = math.sin(omega) / math.sqrt(2)
            self._b0 = (1 + cosine) / (2 * (1 + alpha))
            self._a1 = -2 * cosine / (1 + alpha)
            self._a2 = (1 - alpha) / (1 + alpha)
            self._s1 = self._s2 = 0.0
            self._rate = rate

        b0, a1, a2 = self._b0, self._a1, self._a2
        s1, s2 = self._s1, self._s2
        energy = 0.0
        for sample in samples:
            scaled = b0 * sample
            y = scaled + s1
            s1 = s2 - 2 * scaled - a1 * y
            s2 = scaled - a2 * y
            energy += y * y
        self._s1, self._s2 = s1, s2
        return math.sqrt(energy / len(samples))

    def add(self, data, rate):
        samples = memoryview(data).cast("h")
        if not samples:
            return
        rms = self.activity_rms(samples, rate)
        with self.lock:
            self.blocks.append((len(samples) / rate, rms, time.monotonic()))

    def mark(self):
        with self.lock:
            return len(self.blocks)

    def status(self, start):
        with self.lock:
            blocks = self.blocks[start:]
        if self.error:
            raise RuntimeError("麦克风录音中断：" + self.error)
        if not blocks or time.monotonic() - blocks[-1][2] > 1:
            return False, 0.0
        heard = sum(duration for duration, rms, _ in blocks if rms >= 100) >= 0.5
        quiet = 0.0
        for duration, rms, _ in reversed(blocks):
            if rms >= 60:
                break
            quiet += duration
        return heard, quiet


class WaveHeader(ct.Structure):
    _fields_ = [("data", ct.c_void_p), ("length", ct.c_uint32), ("recorded", ct.c_uint32),
                ("user", ct.c_size_t), ("flags", ct.c_uint32), ("loops", ct.c_uint32),
                ("next", ct.c_void_p), ("reserved", ct.c_size_t)]


class WaveFormat(ct.Structure):
    _pack_ = 1
    _fields_ = [("tag", ct.c_uint16), ("channels", ct.c_uint16), ("rate", ct.c_uint32),
                ("bytes_per_second", ct.c_uint32), ("alignment", ct.c_uint16),
                ("bits", ct.c_uint16), ("extra", ct.c_uint16)]


class PcmMicrophone:
    def __init__(self, path: Path):
        self.path = path
        self.levels = ReplyLevels()
        self.api = ct.WinDLL("winmm")
        self.handle = ct.c_void_p()
        self.buffers = []
        self.pending = deque()
        self.stopping = threading.Event()
        self.thread = None
        self.wav = None

    def call(self, name, *args):
        code = getattr(self.api, name)(self.handle, *args)
        if code:
            raise OSError(f"{name} 失败，WinMM 错误码 {code}")

    def __enter__(self):
        for rate in (16000, 48000, 44100):
            fmt = WaveFormat(1, 1, rate, rate * 2, 2, 16, 0)
            code = self.api.waveInOpen(ct.byref(self.handle), ct.c_uint32(0xffffffff),
                                       ct.byref(fmt), ct.c_size_t(0), ct.c_size_t(0), 0)
            if not code:
                self.rate = rate
                break
        else:
            raise OSError(f"无法打开默认录音输入，WinMM 错误码 {code}")
        try:
            self.wav = wave.open(str(self.path), "wb")
            self.wav.setparams((1, 2, self.rate, 0, "NONE", "not compressed"))
            for _ in range(12):
                data = ct.create_string_buffer(self.rate // 10 * 2)
                hdr = WaveHeader(data=ct.addressof(data), length=ct.sizeof(data))
                self.call("waveInPrepareHeader", ct.byref(hdr), ct.sizeof(hdr))
                self.buffers.append((hdr, data))
                self.call("waveInAddBuffer", ct.byref(hdr), ct.sizeof(hdr))
                self.pending.append(hdr)
            before_start = time.monotonic_ns() // 1_000_000
            self.call("waveInStart")
            self.start_bounds_ms = (before_start, time.monotonic_ns() // 1_000_000)
            self.thread = threading.Thread(target=self.read, daemon=True)
            self.thread.start()
        except BaseException:
            self.close()
            raise
        return self

    def consume(self, hdr):
        if hdr.recorded:
            b = ct.string_at(hdr.data, hdr.recorded)
            # The WAV is the original capture used for MOS and acoustic timing.
            self.wav.writeframesraw(b)
            self.levels.add(b, self.rate)

    def read(self):
        try:
            while not self.stopping.is_set():
                hdr = self.pending[0]
                if not hdr.flags & 1:  # WHDR_DONE
                    self.stopping.wait(0.01)
                    continue
                self.pending.popleft()
                self.consume(hdr)
                hdr.recorded = 0
                self.call("waveInAddBuffer", ct.byref(hdr), ct.sizeof(hdr))
                self.pending.append(hdr)
        except Exception as exc:
            self.levels.error = str(exc)

    def close(self):
        self.stopping.set()
        if self.thread and self.thread.ident is not None:
            self.thread.join()
        try:
            self.call("waveInReset")
            for hdr in self.pending:
                if hdr.flags & 1:
                    self.consume(hdr)
        finally:
            try:
                for hdr, _ in self.buffers:
                    self.call("waveInUnprepareHeader", ct.byref(hdr), ct.sizeof(hdr))
            finally:
                try:
                    self.call("waveInClose")
                finally:
                    if self.wav:
                        self.wav.close()

    def __exit__(self, *args):
        self.close()
        if not args[0] and (self.levels.error or not self.levels.mark()):
            raise RuntimeError(self.levels.error or "麦克风录音为空")
