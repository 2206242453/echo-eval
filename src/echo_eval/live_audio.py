"""Play browser PCM on the Windows Agent, in memory, as packets arrive."""
from __future__ import annotations

import ctypes as ct
import sys
import threading
import time
from collections import deque
from typing import Callable


_PACKET_BYTES = 640  # 20 ms at 16 kHz, mono, signed 16-bit little-endian.
_MAX_PACKETS = 12
_DRIVER_PACKETS = 4
_START_BUFFER_SECONDS = 0.030
_IDLE_SECONDS = 8.0
_DRIVER_TIMEOUT = 2.0
_WHDR_DONE = 1


class PcmError(Exception):
    """An error safe to show to the user."""


class _WaveFormat(ct.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ct.c_uint16), ("nChannels", ct.c_uint16),
        ("nSamplesPerSec", ct.c_uint32), ("nAvgBytesPerSec", ct.c_uint32),
        ("nBlockAlign", ct.c_uint16), ("wBitsPerSample", ct.c_uint16), ("cbSize", ct.c_uint16),
    ]


class _WaveHeader(ct.Structure):
    _fields_ = [
        ("lpData", ct.c_void_p), ("dwBufferLength", ct.c_uint32),
        ("dwBytesRecorded", ct.c_uint32), ("dwUser", ct.c_size_t),
        ("dwFlags", ct.c_uint32), ("dwLoops", ct.c_uint32),
        ("lpNext", ct.c_void_p), ("reserved", ct.c_size_t),
    ]


def _winmm():
    if sys.platform != "win32":
        raise OSError("Windows audio output unavailable")
    api = ct.WinDLL("winmm.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    api.waveOutOpen.argtypes = [
        ct.POINTER(ct.c_void_p), ct.c_uint, ct.POINTER(_WaveFormat), ct.c_size_t, ct.c_size_t, ct.c_uint,
    ]
    for method in (api.waveOutPrepareHeader, api.waveOutWrite, api.waveOutUnprepareHeader):
        method.argtypes = [ct.c_void_p, ct.POINTER(_WaveHeader), ct.c_uint]
    api.waveOutReset.argtypes = api.waveOutClose.argtypes = [ct.c_void_p]
    return api


def pcm_supported() -> bool:
    # Capability discovery must not claim the speaker before the user requests it.
    try:
        _winmm()
        return True
    except (AttributeError, OSError):
        return False


def _check(code: int) -> None:
    if code:
        raise PcmError(f"现场音频输出失败（WinMM {code}），请检查笔记本的默认播放设备。")


class _WaveOut:
    """Only the playback worker calls WinMM and owns its buffers."""

    def __init__(self):
        self.api = _winmm()
        self.handle = ct.c_void_p()
        self.pending = deque()
        fmt = _WaveFormat(1, 1, 16000, 32000, 2, 16, 0)
        _check(self.api.waveOutOpen(ct.byref(self.handle), 0xFFFFFFFF, ct.byref(fmt), 0, 0, 0))

    def write(self, packet: bytes) -> None:
        data = ct.create_string_buffer(packet, len(packet))
        header = _WaveHeader(ct.addressof(data), len(packet))
        _check(self.api.waveOutPrepareHeader(self.handle, ct.byref(header), ct.sizeof(header)))
        # waveOutWrite is asynchronous. Both allocations must remain alive
        # until the driver has returned the header and we have unprepared it.
        self.pending.append((header, data, time.monotonic()))
        _check(self.api.waveOutWrite(self.handle, ct.byref(header), ct.sizeof(header)))

    def queued(self) -> int:
        while self.pending:
            header, _, submitted = self.pending[0]
            if not header.dwFlags & _WHDR_DONE:
                if time.monotonic() - submitted > _DRIVER_TIMEOUT:
                    raise PcmError("现场音频输出超时，请检查笔记本的默认播放设备。")
                break
            _check(self.api.waveOutUnprepareHeader(self.handle, ct.byref(header), ct.sizeof(header)))
            self.pending.popleft()
        return len(self.pending)

    def close(self) -> None:
        # Normal completion has already drained the device. On cancellation
        # or failure return all buffers immediately without playing their tail.
        failure = 0
        if self.pending:
            failure = self.api.waveOutReset(self.handle)
            for header, _, _ in self.pending:
                code = self.api.waveOutUnprepareHeader(self.handle, ct.byref(header), ct.sizeof(header))
                failure = failure or code
        code = self.api.waveOutClose(self.handle)
        self.pending.clear()
        _check(failure or code)


class PcmStream:
    """One utterance. The WebSocket reader never waits for audio playback."""

    def __init__(self, uid: str):
        self.uid = uid
        self._condition = threading.Condition()
        self._packets: deque[bytes] = deque()
        self._ended = False
        self._short_packet = False
        self._cancelled = False
        self._error = ""

    def feed(self, packet: bytes) -> None:
        with self._condition:
            if self._ended or self._error:
                return
            if self._short_packet or not 0 < len(packet) <= _PACKET_BYTES or len(packet) % 2:
                self._error = "实时语音数据格式异常，请重新开始讲话。"
            elif len(self._packets) >= _MAX_PACKETS:
                # Skipping part of a voice command can change its intent.
                self._error = "实时语音积压过多，已停止外放，请检查网络后重试。"
            else:
                self._short_packet = len(packet) < _PACKET_BYTES
                self._packets.append(packet)
            self._condition.notify()

    def finish(self, *, cancel: bool = False) -> None:
        with self._condition:
            self._ended = True
            if cancel:
                self._cancelled = True
                self._packets.clear()
            self._condition.notify()

    def play(self, stop: threading.Event, status: Callable[[str, str], None]) -> str:
        output = _WaveOut()
        try:
            if not stop.is_set() and not self._cancelled:
                status("mic-ready", "现场笔记本已就绪，可以讲话。")
            last_packet = time.monotonic()
            started = False
            start_by = None
            while not stop.is_set():
                queued = output.queued()
                with self._condition:
                    if self._cancelled:
                        break
                    if self._error:
                        raise PcmError(self._error)
                    if self._ended and not self._packets and not queued:
                        return "实时语音已播放完毕。"
                    if not self._packets or queued >= _DRIVER_PACKETS:
                        if time.monotonic() - last_packet > _IDLE_SECONDS:
                            raise PcmError("长时间未收到实时语音，请检查连接后重新开始讲话。")
                        self._condition.wait(0.005 if queued else 0.05)
                        continue
                    # One extra packet absorbs network jitter. Never wait for
                    # the whole utterance or delay the tail of a short one.
                    if not started and not self._ended and len(self._packets) == 1:
                        if start_by is None:
                            start_by = time.monotonic() + _START_BUFFER_SECONDS
                        remaining = start_by - time.monotonic()
                        if remaining > 0:
                            self._condition.wait(remaining)
                            continue
                    packet = self._packets.popleft()
                if stop.is_set() or self._cancelled:
                    break
                output.write(packet)
                last_packet = time.monotonic()
                if not started:
                    started = True
                    status("playing", "现场笔记本正在外放实时语音。")
            return "已取消实时语音。"
        finally:
            with self._condition:
                self._ended = True
                self._packets.clear()
            output.close()
