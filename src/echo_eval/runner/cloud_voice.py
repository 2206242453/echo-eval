"""Run the existing voice capture and score engines on the assigned Windows desktop."""
import argparse
import sys
from pathlib import Path

from echo_eval.config import REPO_ROOT, load_config
from echo_eval.judge.dialogue_quality import default_config
from echo_eval.judge.model_config import find_model_config_path
from echo_eval.runner.dialogue_voice import TURN_WAIT_SECONDS, run
from echo_eval.runner.pc2_local import voice_serial_lock


def enable_recorder_interrupt():
    # Agent creates this worker with CREATE_NEW_PROCESS_GROUP. Windows makes
    # Ctrl+C ignore inheritable, even for scrcpy's separate hidden console.
    if sys.platform != "win32":
        return
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if not kernel.SetConsoleCtrlHandler(None, False):
        error = ctypes.WinError(ctypes.get_last_error())
        print(f"[echo-eval][warn] 无法恢复录屏停止信号：{error}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", dest="excel", type=Path, required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case-id")
    # Tasks queued before the wake switch used voice with an ADB fallback.
    parser.add_argument("--wake-mode", choices=("adb", "voice", "auto"), default="auto")
    args = parser.parse_args()
    cfg = load_config(args.config)
    args.serial, args.adb = cfg.adb.resolved_serial, cfg.adb.adb_path
    args.case_video = cfg.capture.dialogue_case_video
    args.auto_disable_mic_effects = cfg.capture.dialogue_auto_disable_mic_effects
    print(f"主对话唤醒模式：{args.wake_mode}", flush=True)
    if args.case_video:
        enable_recorder_interrupt()
    args.reply_quiet_seconds = cfg.capture.dialogue_reply_quiet_sec
    print(f"主对话：用例录屏={args.case_video}，追问静候={args.reply_quiet_seconds} 秒", flush=True)
    args.audio_dir = args.excel.parent / "audio"
    args.wake = Path(getattr(sys, "_MEIPASS", REPO_ROOT)) / "assets/wake.wav"
    args.wake_timeout, args.observe = 10, 35
    args.playback_timeout, args.ready_timeout = 180, 210
    args.recover_ready_timeout = True
    # Single-turn jobs also need the device clock and the drained-track check.
    # The assistant can keep its audio player started after the last frame.
    args.turn_wait_seconds = TURN_WAIT_SECONDS
    args.wait_for_quality = True
    args.quality_model_config = find_model_config_path() or default_config()
    with voice_serial_lock(args.serial):
        return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
