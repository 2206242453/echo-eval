"""Record device screen+audio via scrcpy into a local mp4 (no device pull)."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ScrcpyError(RuntimeError):
    pass


@dataclass
class ScrcpyRecording:
    path: str
    pid: int
    started_at: float
    duration_sec: int
    cmd: list[str]
    stop_early: bool = False


def resolve_scrcpy_bin(scrcpy_path: str = "") -> str:
    if scrcpy_path:
        p = Path(scrcpy_path)
        if p.is_file():
            return str(p.resolve())
        raise ScrcpyError(f"scrcpy_path 不是有效文件: {scrcpy_path}")
    found = shutil.which("scrcpy") or shutil.which("scrcpy.exe")
    if not found:
        raise ScrcpyError(
            "未找到 scrcpy。请安装 Genymobile scrcpy，或在 capture.scrcpy_path 填写绝对路径。"
        )
    return found


def probe_has_audio(video: Path, *, ffmpeg_path: str = "") -> bool:
    """True if mp4 contains an audio stream."""
    ffprobe = _resolve_ffprobe(ffmpeg_path)
    if not ffprobe:
        return False
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=codec_name",
        "-of",
        "csv=p=0",
        str(video),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return bool((proc.stdout or "").strip())


def _resolve_ffprobe(ffmpeg_path: str = "") -> str:
    if ffmpeg_path:
        p = Path(ffmpeg_path)
        if p.is_file():
            cand = p.with_name("ffprobe.exe" if p.suffix.lower() == ".exe" else "ffprobe")
            if cand.is_file():
                return str(cand)
    return shutil.which("ffprobe") or shutil.which("ffprobe.exe") or ""


def build_scrcpy_cmd(
    *,
    scrcpy_bin: str,
    serial: str,
    out_mp4: Path,
    duration_sec: int,
    audio_codec: str = "aac",
    audio_encoder: str = "OMX.google.aac.encoder",
    max_size: int = 1280,
    video_bit_rate: str = "8M",
    extra_args: list[str] | None = None,
    require_audio: bool = True,
) -> list[str]:
    out_mp4 = Path(out_mp4)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    if out_mp4.exists():
        out_mp4.unlink()
    cmd = [
        scrcpy_bin,
        "--serial",
        serial,
        "--no-window",
        "--no-playback",
        f"--time-limit={max(1, int(duration_sec))}",
        f"--record={out_mp4}",
        f"--max-size={int(max_size)}",
        f"--video-bit-rate={video_bit_rate}",
    ]
    codec = (audio_codec or "").strip()
    if codec:
        cmd.append(f"--audio-codec={codec}")
    enc = (audio_encoder or "").strip()
    if enc:
        cmd.append(f"--audio-encoder={enc}")
    # Target devices are Android 12: do not pass --audio-source=playback
    # (playback capture needs Android 13+). Leave scrcpy default (output).
    if require_audio:
        cmd.append("--require-audio")
    if extra_args:
        cmd.extend(str(a) for a in extra_args if str(a).strip())
    return cmd


def start_scrcpy_record(
    out_mp4: Path,
    *,
    serial: str,
    duration_sec: int,
    scrcpy_path: str = "",
    adb_path: str = "",
    audio_codec: str = "aac",
    audio_encoder: str = "OMX.google.aac.encoder",
    max_size: int = 1280,
    video_bit_rate: str = "8M",
    extra_args: list[str] | None = None,
    require_audio: bool = True,
    stop_early: bool = False,
) -> tuple[subprocess.Popen[str], ScrcpyRecording]:
    """
    Start scrcpy recording to a local file.

    Uses env ADB when adb_path is set (scrcpy 5.x has no --adbd).
    Huawei Android 12 needs AAC (default opus often fails).
    """
    bin_path = resolve_scrcpy_bin(scrcpy_path)
    cmd = build_scrcpy_cmd(
        scrcpy_bin=bin_path,
        serial=serial,
        out_mp4=out_mp4,
        duration_sec=duration_sec,
        audio_codec=audio_codec,
        audio_encoder=audio_encoder,
        max_size=max_size,
        video_bit_rate=video_bit_rate,
        extra_args=extra_args,
        require_audio=require_audio,
    )
    env = os.environ.copy()
    if adb_path:
        env["ADB"] = str(Path(adb_path))
    startupinfo = None
    creationflags = 0
    if stop_early and os.name == "nt":
        # CREATE_NEW_PROCESS_GROUP makes the Agent worker ignore Ctrl+C.
        # Even a child with a new console inherits that flag at process creation.
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        if not kernel.SetConsoleCtrlHandler(None, False):
            error = ctypes.WinError(ctypes.get_last_error())
            print(f"[echo-eval][warn] 无法恢复录屏停止信号：{error}", flush=True)

        # Give this recorder its own hidden console, even when the web worker
        # has no console. A Ctrl+C sent there cannot interrupt the runner.
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        creationflags = subprocess.CREATE_NEW_CONSOLE
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            startupinfo=startupinfo,
            creationflags=creationflags,
        )
    except OSError as e:
        raise ScrcpyError(f"无法启动 scrcpy: {e}") from e
    meta = ScrcpyRecording(
        path=str(Path(out_mp4).resolve()),
        pid=int(proc.pid or 0),
        started_at=time.time(),
        duration_sec=int(duration_sec),
        cmd=cmd,
        stop_early=stop_early,
    )
    print(f"[echo-eval] scrcpy 启动 pid={meta.pid} serial={serial} adb={env.get('ADB') or 'scrcpy 默认'} "
          f"video_bit_rate={video_bit_rate}", flush=True)
    return proc, meta


def wait_scrcpy_started(
    proc: subprocess.Popen[str], meta: ScrcpyRecording, *, timeout_sec: float = 8.0
) -> None:
    """Wait for a recording header, written after enabled streams are initialized."""
    output = Path(meta.path)
    deadline = time.monotonic() + timeout_sec
    while True:
        if proc.poll() is not None:
            try:
                stdout, stderr = proc.communicate(timeout=1)
                detail = "\n".join(part.strip() for part in (stdout, stderr) if part).strip()[-1200:]
            except subprocess.TimeoutExpired:
                detail = "读取 scrcpy 日志超时"
            raise ScrcpyError(f"scrcpy 在录屏就绪前退出 (exit={proc.returncode}): {detail}")
        try:
            if output.stat().st_size > 0:
                return
        except FileNotFoundError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ScrcpyError("等待 scrcpy 初始化录屏超时")
        time.sleep(min(0.1, remaining))


def signal_windows_capture(pid: int) -> None:
    import ctypes

    console = ctypes.WinDLL("kernel32", use_last_error=True)
    console.FreeConsole()
    if not console.AttachConsole(pid):
        raise ctypes.WinError(ctypes.get_last_error())
    if not console.SetConsoleCtrlHandler(None, True):
        raise ctypes.WinError(ctypes.get_last_error())
    if not console.GenerateConsoleCtrlEvent(0, 0):
        raise ctypes.WinError(ctypes.get_last_error())


def _interrupt_scrcpy(proc: subprocess.Popen[str]) -> None:
    if os.name != "nt":
        proc.send_signal(signal.SIGINT)
        return
    # A separate helper leaves the worker's console alone when scrcpy finalizes its MP4.
    if getattr(sys, "frozen", False):
        args = [sys.executable, "--internal-scrcpy-stop", str(proc.pid)]
    else:
        code = "import sys; from echo_eval.capture.scrcpy_record import signal_windows_capture; signal_windows_capture(int(sys.argv[1]))"
        args = [sys.executable, "-X", "utf8", "-c", code, str(proc.pid)]
    result = subprocess.run(
        args,
        creationflags=subprocess.CREATE_NO_WINDOW,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise ScrcpyError(detail[-1] if detail else f"停止信号发送失败 (exit={result.returncode})")


def wait_scrcpy_record(
    proc: subprocess.Popen[str],
    meta: ScrcpyRecording,
    *,
    timeout_sec: float | None = None,
    ffmpeg_path: str = "",
) -> dict[str, Any]:
    """Finalize a case recording or wait for a fixed-length capture."""
    stop_requested = False
    stop_warning = ""
    ended_early = meta.stop_early and proc.poll() is not None
    if ended_early:
        stop_warning = f"scrcpy 在请求停录前已退出 (exit={proc.returncode})，录屏可能不完整"
        print(f"[echo-eval][warn] {stop_warning}", flush=True)
    elif meta.stop_early:
        try:
            _interrupt_scrcpy(proc)
            stop_requested = True
        except (OSError, ScrcpyError, subprocess.TimeoutExpired) as exc:
            stop_warning = f"scrcpy 主动停止失败，正在等待录屏进程退出：{exc}"
            print(f"[echo-eval][warn] {stop_warning}", flush=True)
    limit = timeout_sec if timeout_sec is not None else float(meta.duration_sec) + 60.0
    try:
        stdout, stderr = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired as e:
        proc.kill()
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        if stop_requested:
            stop_warning = f"已请求停录，等待 {limit:g} 秒后录屏进程仍未完成退出"
        reason = f"（{stop_warning}）" if stop_warning else ""
        raise ScrcpyError(f"scrcpy 录制超时{reason}") from e

    out = Path(meta.path)
    ok = out.is_file() and out.stat().st_size > 0
    detail = {
        "ok": ok,
        "returncode": proc.returncode,
        "path": str(out),
        "stdout": (stdout or "")[-2000:],
        "stderr": (stderr or "")[-4000:],
        "cmd": meta.cmd,
        "stop_requested": stop_requested,
        "ended_early": ended_early,
        "stop_warning": stop_warning,
    }
    if not ok:
        err = (stderr or stdout or "").strip() or f"exit={proc.returncode}"
        raise ScrcpyError(f"scrcpy 未生成有效录屏: {err}")
    has_a = probe_has_audio(out, ffmpeg_path=ffmpeg_path)
    ffprobe_bin = _resolve_ffprobe(ffmpeg_path)
    detail["ffprobe"] = ffprobe_bin or "(not found)"
    # Non-zero exit can still leave a usable file (e.g. Ctrl+C finalize); only
    # fail hard when require-audio made it abort with empty/corrupt output.
    if proc.returncode not in (0, None) and not has_a:
        # Video-only after audio failure — still usable for GUI, but caller may care.
        detail["audio"] = False
        detail["warn"] = f"scrcpy exit={proc.returncode} and no audio track"
        if not ffprobe_bin:
            detail["warn"] += "（且未找到 ffprobe，可能误判；请配置 capture.ffmpeg_path）"
    else:
        detail["audio"] = has_a
        if not has_a and not ffprobe_bin:
            detail["warn"] = "ffprobe 未找到，无法确认音轨；请配置 capture.ffmpeg_path 或 PATH"
    return detail


def stop_scrcpy_record(proc: subprocess.Popen[str] | None) -> None:
    if proc is None:
        return
    try:
        was_running = proc.poll() is None
        if was_running:
            proc.terminate()
        try:
            stdout, stderr = proc.communicate(timeout=15 if was_running else 1)
        except subprocess.TimeoutExpired:
            if not was_running:
                return
            proc.kill()
            stdout, stderr = proc.communicate(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        return
    details = "\n".join(part.strip() for part in (stdout, stderr) if part)[-1600:]
    if details:
        print(f"[echo-eval][warn] scrcpy 中断 pid={proc.pid} exit={proc.returncode}\n{details}", flush=True)
