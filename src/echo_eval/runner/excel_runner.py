"""Phase 4: Excel/CSV → TTS → record → (async) judge → report."""
from __future__ import annotations

import json
import math
import shutil
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, Literal

from echo_eval.capture.frames import extract_frames
from echo_eval.capture.host_mic import (
    HostMicError,
    finish_host_mic_record,
    host_mic_meta,
    start_host_mic_record,
)
from echo_eval.capture.offline_asr_frames import extract_asr_frames_from_video
from echo_eval.capture.post_speech import poll_post_speech, post_speech_meta
from echo_eval.capture.scrcpy_record import (
    ScrcpyError,
    probe_has_audio,
    start_scrcpy_record,
    stop_scrcpy_record,
    wait_scrcpy_record,
    wait_scrcpy_started,
)
from echo_eval.capture.video_audio import VideoAudioError, extract_wav_segment
from echo_eval.cases.excel_cases import EvalCase, load_cases
from echo_eval.config import (
    AppConfig,
    LatencyConfig,
    load_config,
    load_object_packages,
    load_packages_map,
)
from echo_eval.device.adb import AdbClient, AdbError, AdbTimeoutError
from echo_eval.device.app_cleanup import CaseAppCleanup
from echo_eval.device.launch_ads import LAUNCH_AD_WINDOW_SEC, launch_app_name, skip_launch_ad
from echo_eval.device.media_session import MEDIA_SESSION_TIMEOUT_SEC, is_video_step, read_video_session
from echo_eval.device.playback_speed import (
    MANGO_PACKAGE,
    is_playback_speed_step,
    read_mango_playback,
)
from echo_eval.device.secperf import SECPERF_LOGCAT_TAG, has_device_control_latency
from echo_eval.device.secperf_sdk import TEXT_TIMING_LOGCAT_TAG
from echo_eval.device.system_controls import read_system_snapshot, set_media_volume, set_system_volume
from echo_eval.judge.asr import judge_asr_utterance
from echo_eval.judge.frame_selection import FrameFilterOptions
from echo_eval.judge.mos import judge_mos_utterance
from echo_eval.judge.service import JudgeError, collect_images, judge_images
from echo_eval.judge.wake_check import WAKE_CHECK_TIMEOUT_LIMIT_SEC, evaluate_wake_images, evaluate_wake_images_mock
from echo_eval.precondition import (
    PreconditionSkip,
    build_coverage_report,
    prepare_case_precondition,
    print_coverage_report,
)
from echo_eval.precondition.cache import PreconditionCache
from echo_eval.precondition.deterministic import match_system_setting
from echo_eval.runner.secperf_evidence import collect_case_timing
from echo_eval.runner.utterance_logs import write_utterance_logs
from echo_eval.runner.voice_capture import TAG as VOICE_LOGCAT_TAG, SecPerfTimingStream
from echo_eval.runner.progress import (
    finish_batch,
    init_progress,
    set_batch_phase,
    update_case,
    wait_if_paused,
)
from echo_eval.stimulus.audio import play_audio_file
from echo_eval.stimulus.cloud_tts import CloudTtsLibrary, task_tts_library
from echo_eval.stimulus.tts import TtsResult, synthesize_with_library, wav_duration_sec
from echo_eval.stimulus.wake_audio import WakeRecordingUnavailable, select_wake_audio
from echo_eval.time_display import beijing_iso

JudgeBackend = Literal["auto", "vl", "mock"]
_WAKE_DIRECT_WAIT_SEC = 2.0
_FINAL_VOICE_MIN_WAIT_SEC = 8.0
_VOICE_RECORDING_GUARD_SEC = 60
_SCRCPY_FINALIZE_TIMEOUT_SEC = 15


class WakeFailed(RuntimeError):
    """Wake word not confirmed after retries; skip remaining utterances."""


@dataclass
class _WakeAudioCache:
    fallback: TtsResult | None = None


@dataclass
class RunResult:
    case_id: str
    name: str
    passed: bool | None
    run_dir: str
    error: str = ""
    evaluation_path: str = ""
    path_labels: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    report_path: str = ""


@dataclass
class BatchSummary:
    excel: str
    results: list[RunResult] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    summary_path: str = ""

    @property
    def passed_count(self) -> int:
        return sum(1 for r in self.results if r.passed is True)

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.results if r.passed is False)

    @property
    def error_count(self) -> int:
        return sum(1 for r in self.results if r.passed is None or bool(r.error))


@dataclass
class _DeviceCapture:
    """Device-side outcome ready for background frame extract + judge."""

    case: EvalCase
    case_index: int
    case_total: int
    run_dir: Path
    local_video: Path
    timeline: dict[str, Any]
    tts_meta: list[dict[str, Any]]
    home_after_pull: dict[str, Any]
    extract_frames_flag: bool
    latency_summary: dict[str, Any] = field(default_factory=dict)
    precondition_info: dict[str, Any] = field(default_factory=dict)


def _safe_name(s: str) -> str:
    out = []
    for ch in s:
        if ch.isalnum() or ch in ("-", "_", "."):
            out.append(ch)
        else:
            out.append("_")
    return "".join(out)[:80] or "case"


def _run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def _new_capture_dir(root: Path, case_id: str) -> Path:
    attempt_time = _run_id()
    case_suffix = f"_{_safe_name(case_id)}"
    directory = root / f"{attempt_time}{case_suffix}"
    try:
        directory.mkdir(parents=True)
    except FileExistsError:
        # A same-second retry must start with an empty capture directory.
        return Path(mkdtemp(prefix=f"{attempt_time}_", suffix=case_suffix, dir=root))
    return directory


def _device_posix(path: str) -> str:
    if not path.startswith("/"):
        path = "/" + path
    if not path.startswith("//"):
        path = "/" + path
    return path


def _mos_use_video_deferred(cfg: AppConfig) -> bool:
    """Whether MOS wav will be cut from capture.mp4 after recording (not host mic)."""
    if not cfg.mos.enabled:
        return False
    src = str(cfg.mos.source or "auto").strip().lower()
    if src == "video":
        return True
    if src == "host_mic":
        return False
    # auto
    return bool(cfg.capture.use_scrcpy)


def _case_asr_images_enabled(cfg: AppConfig, *, text_mode: bool, recording_enabled: bool) -> bool:
    mode = str(cfg.asr.capture_mode or "offline").strip().lower()
    return cfg.asr.enabled and not text_mode and (recording_enabled or mode in ("live", "hybrid"))


def math_ceil(x: float) -> int:
    import math

    return int(math.ceil(x))


def _write_report(path: Path, case: EvalCase, payload: dict[str, Any]) -> None:
    lines = [
        f"# 用例报告：{case.case_id} — {case.name}",
        "",
        f"- passed (GUI成功率): `{payload.get('passed')}`",
        f"- backend: `{payload.get('judge_backend')}`",
        f"- 指令输入：{'ADB 文字接口' if payload.get('input_mode') == 'text' else '语音外放'}",
        f"- run_dir: `{payload.get('run_dir')}`",
        "",
        "## 测试步骤",
        "",
    ]
    for i, step in enumerate(case.steps, 1):
        lines.append(f"{i}. {step.text}（wait={step.wait_sec}s）")
    lines.extend(["", "## 预期结果", "", case.expected or "(空)", "", "## GUI 评判摘要", ""])
    parsed = (payload.get("evaluation") or {}).get("result_parsed")
    if isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                continue
            label = item.get("final_result") or item.get("expectation") or "?"
            lines.append(
                f"- **{label}**: {item.get('result')} — "
                f"{item.get('reason') or item.get('think') or ''}"
            )
    else:
        lines.append("(无解析结果)")

    asr = payload.get("asr") or {}
    if asr:
        lines.extend(
            [
                "",
                "## ASR 准确率（与 GUI 成功率互不影响）",
                "",
                f"- utterances: `{asr.get('total')}`",
                f"- passed: `{asr.get('passed')}`",
                f"- failed: `{asr.get('failed')}`",
                f"- accuracy: `{asr.get('accuracy')}`",
                "",
            ]
        )
        for row in asr.get("utterances") or []:
            if not isinstance(row, dict):
                continue
            ok = row.get("passed")
            mark = "PASS" if ok is True else ("FAIL" if ok is False else "—")
            lines.append(
                f"- [{mark}] step{row.get('index')}: spoken=`{row.get('spoken_text')}` "
                f"recognized=`{row.get('recognized_text')}` — {row.get('reason') or ''}"
            )

    lat = payload.get("latency") or {}
    if lat:
        endpoint = "目标动作接口返回" if lat.get("end_event") == "action_end" else "目标动作开始"
        latency_heading = {
            "text_broadcast_start": f"## 文字指令时延（调用接口前读取 S50 时间 → {endpoint}）",
            "text_broadcast_return": f"## 文字指令时延（接口返回后读取 S50 时间 → {endpoint}）",
            "sdk_input_start": f"## 端侧操控时延（SDK 收到指令 → {endpoint}）",
            "text_intent_start": f"## 端侧操控时延（开始意图处理 → {endpoint}）",
        }.get(lat.get("start_event"), f"## 端到端时延（播放结束后读取 S50 时间 → {endpoint}）")
        lines.extend(
            [
                "",
                latency_heading,
                "",
                f"- mode: `{lat.get('mode') or 'secperf'}`",
                f"- utterances: `{lat.get('total')}`",
                f"- measured: `{lat.get('measured')}`",
                f"- no_action: `{lat.get('no_action')}`",
                f"- mean_sec: `{lat.get('mean_sec')}`",
                "",
            ]
        )
        for row in lat.get("utterances") or []:
            if not isinstance(row, dict):
                continue
            end_event = row.get("end_event") or lat.get("end_event")
            end_at = row.get("action_ended_at" if end_event == "action_end" else "action_started_at")
            lines.append(
                f"- step{row.get('index')}: status=`{row.get('status')}` "
                f"latency_sec=`{row.get('latency_sec')}` "
                f"start=`{row.get('start_at') or '—'}` end=`{end_at or '—'}` "
                f"path=`{row.get('actual_path') or '—'}` action=`{row.get('action') or '—'}`"
            )
            if lat.get("schema_version") == 2:
                from_intent = lat.get("start_event") == "text_intent_start"
                start_label = "开始意图处理" if from_intent else "SDK 收到指令"
                device_start = row.get("intent_started_at" if from_intent else "device_received_at")
                if lat.get("device_control_start_event") == "asr_final":
                    start_label = "ASR 终稿"
                    device_start = row.get("device_control_started_at")
                lines.append(
                    f"  - 端侧操控时延 `{row.get('device_control_ms')}` ms，"
                    f"{start_label} `{device_start or '—'}`，"
                    f"状态 `{row.get('device_control_status')}`"
                )
            cloud = row.get("cloud")
            if isinstance(cloud, dict):
                if lat.get("enabled") and row.get("actual_path") == "slow" and cloud.get("wss_output_status"):
                    wss_ms = cloud.get("wss_first_output_ms")
                    wss_detail = f"—，状态 {cloud['wss_output_status']}"
                    if cloud["wss_output_status"] == "measured" and wss_ms is not None:
                        wss_detail = (f"{wss_ms} ms" if has_device_control_latency(row)
                                      else "—，缺少有效端侧操控时延，未计入统计")
                        if cloud.get("wss_match") == "time_window":
                            wss_detail += "（按时间窗口配对）"
                    lines.append(f"  - WSS 写出 → 首条业务输出 {wss_detail}")
                if lat.get("enabled") and (sdk_ms := cloud.get("sdk_first_response_ms")) is not None:
                    lines.append(f"  - SDK 写出 → 首响 {sdk_ms} ms")
                lines.append(
                    f"  - cloud: session=`{cloud.get('client_session_id') or cloud.get('session_status')}` "
                    f"screenshot=`{cloud.get('screenshot_status')}` "
                    f"request=`{cloud.get('request_status')}` reply=`{cloud.get('reply_status')}` "
                    f"execution=`{cloud.get('execution_status')}`"
                    + (f" reason=`{cloud['screenshot_reason']}`" if cloud.get("screenshot_reason") else "")
                )

    mos = payload.get("mos") or {}
    if mos:
        lines.extend(
            [
                "",
                "## TTS MOS（主机麦录设备外放；无回复记 N/A）",
                "",
                f"- utterances: `{mos.get('total')}`",
                f"- scored: `{mos.get('scored')}`",
                f"- na: `{mos.get('na')}`",
                f"- mean_mos: `{mos.get('mean_mos')}`",
                "",
            ]
        )
        for row in mos.get("utterances") or []:
            if not isinstance(row, dict):
                continue
            lines.append(
                f"- step{row.get('index')}: status=`{row.get('status')}` "
                f"mos=`{row.get('mos')}` — {row.get('reason') or ''}"
            )

    if payload.get("error"):
        lines.extend(["", "## 错误", "", str(payload["error"])])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _return_to_system_home(
    cfg: AppConfig,
    *,
    adb: AdbClient | None = None,
    case_id: str = "",
    phase: str = "home",
    wait: bool = True,
) -> dict[str, Any]:
    """Press Home once. Failures only warn. Returns a small status dict for logs."""
    info: dict[str, Any] = {
        "enabled": bool(cfg.run.return_home_after_case),
        "phase": phase,
        "case_id": case_id,
        "ok": False,
        "error": "",
        "wait_sec": 0.0,
    }
    if not cfg.run.return_home_after_case:
        print(
            f"[echo-eval] return home skipped (disabled) case={case_id or '-'} phase={phase}",
            flush=True,
        )
        return info
    wait_sec = max(0.0, float(cfg.run.return_home_wait_sec)) if wait else 0.0
    info["wait_sec"] = wait_sec
    serial = cfg.adb.resolved_serial
    try:
        client = adb or AdbClient(serial=serial, adb_path=cfg.adb.adb_path)
        print(
            f"[echo-eval] return home… case={case_id or '-'} phase={phase} "
            f"serial={serial} adb={client.adb_bin}",
            flush=True,
        )
        client.press_home()
        info["ok"] = True
        print(
            f"[echo-eval] return home OK case={case_id or '-'} phase={phase}; "
            f"wait {wait_sec:g}s",
            flush=True,
        )
    except Exception as e:
        info["error"] = str(e)
        print(
            f"[echo-eval][warn] return home failed case={case_id or '-'} "
            f"phase={phase}: {e}",
            flush=True,
        )
    if wait_sec > 0:
        time.sleep(wait_sec)
    return info


def _reset_case_volume(adb: AdbClient, case_id: str) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for stream, set_volume in (("system_volume", set_system_volume), ("media_volume", set_media_volume)):
        try:
            command = set_volume(adb, 0)
        except (AdbError, OSError) as exc:
            results[stream] = {"ok": False, "error": str(exc)}
            print(f"[echo-eval][warn] 音量归零失败 case={case_id} stream={stream}: {exc}", flush=True)
        else:
            results[stream] = {"ok": True, "index": 0, "command": command}
            print(f"[echo-eval] 音量已归零 case={case_id} stream={stream}", flush=True)
    return results


def _prog_device(
    case: EvalCase,
    *,
    index: int,
    total: int,
    device_status: str,
    device_label: str,
    status: str | None = None,
    run_dir: Path | None = None,
) -> None:
    update_case(
        index=index,
        case_id=case.case_id,
        name=case.name,
        status=status or ("running" if device_status == "running" else None),
        device_status=device_status,
        device_label=device_label,
        run_dir=str(run_dir) if run_dir else None,
        phase="device",
        phase_label=f"设备:{device_label}",
        touch_device_current=True,
    )


def _prog_judge(
    case: EvalCase,
    *,
    index: int,
    judge_status: str,
    judge_label: str,
    status: str | None = None,
    run_dir: str | Path | None = None,
    error: str | None = None,
) -> None:
    update_case(
        index=index,
        case_id=case.case_id,
        name=case.name,
        status=status,
        judge_status=judge_status,
        judge_label=judge_label,
        run_dir=str(run_dir) if run_dir else None,
        error=error,
        phase="judge",
        phase_label=f"评判:{judge_label}",
        touch_judge_current=True,
    )


def _read_case_device_time(adb: AdbClient, case_id: str, phase: str, *, retry_timeout: bool = False) -> datetime:
    try:
        try:
            return adb.device_system_time()
        except AdbTimeoutError as exc:
            if not retry_timeout:
                raise
            print(f"[echo-eval][warn] case={case_id} {phase}读取 S50 系统时间超时，重试一次：{exc}", flush=True)
            return adb.device_system_time()
    except AdbError as exc:
        if isinstance(exc, AdbTimeoutError):
            try:
                state = adb.device_state()
            except AdbTimeoutError:
                status = "adb devices 同样超时"
            except AdbError as probe_error:
                status = f"adb devices 查询失败：{probe_error}"
            else:
                status = f"adb devices 中的目标设备状态={state.state if state else 'missing'}"
            print(f"[echo-eval][warn] case={case_id} {phase}：{status}", flush=True)
        raise AdbError(f"读取 S50 系统时间失败（{phase}）：{exc}") from exc


def _prepare_wake_attempts(
    cfg: AppConfig, steps_dir: Path, cache: _WakeAudioCache | None, *, attempts: int = 2,
    cloud_tts: CloudTtsLibrary | None = None,
) -> list[dict[str, Any]]:
    recordings = []
    for attempt in range(1, attempts + 1):
        try:
            recording = select_wake_audio(steps_dir / f"wake_{attempt}.wav")
        except WakeRecordingUnavailable:
            break
        recordings.append({
            "wav": recording["path"], "duration_sec": recording["duration_sec"], "backend": "recording",
            "source": "recording", "recording_name": recording["name"], "recording_id": recording["id"],
        })
    if len(recordings) == attempts:
        return recordings
    if recordings:
        # A recording selected for the first attempt remains available in this case.
        return recordings * attempts

    wake_wav = steps_dir / "wake.wav"
    fallback = cache.fallback if cache is not None else None
    if fallback is not None:
        try:
            shutil.copyfile(fallback.path, wake_wav)
        except FileNotFoundError:
            fallback = None
    if fallback is None:
        if cloud_tts is not None:
            cloud_tts.prepare(
                "_wake_", [(0, cfg.run.wake_text)], backend=cfg.tts.backend, voice=cfg.tts.voice,
                retry_after_failure=False,
            )
        fallback = synthesize_with_library(
            str(cfg.run.wake_text), wake_wav,
            backend=cfg.tts.backend, voice=cfg.tts.voice, rate=cfg.tts.rate,
            case_id="_wake_", step_index=0, ffmpeg_path=cfg.capture.ffmpeg_path,
            fallback_sapi=cfg.tts.fallback_sapi, prefer_library=cfg.tts.prefer_library,
            library_dir=str(cfg.tts.library_dir or ""),
        )
        wake_wav = Path(fallback.path)
        if cache is not None:
            cache.fallback = fallback
    return [{
        "wav": str(wake_wav), "duration_sec": fallback.duration_sec or wav_duration_sec(wake_wav),
        "backend": fallback.backend, "source": "tts", "voice": fallback.voice,
    }] * attempts


def capture_one_case(
    case: EvalCase,
    cfg: AppConfig,
    *,
    case_index: int = 1,
    case_total: int = 1,
    extract_frames_flag: bool = True,
    precondition_cache: PreconditionCache | None = None,
    judge_backend: JudgeBackend = "auto",
    app_cleanup: CaseAppCleanup | None = None,
    wake_audio_cache: _WakeAudioCache | None = None,
) -> _DeviceCapture:
    """Capture the device evidence and clean up apps before starting the next case."""
    adb = AdbClient(serial=cfg.adb.resolved_serial, adb_path=cfg.adb.adb_path)
    cleanup = app_cleanup if app_cleanup is not None else CaseAppCleanup()
    try:
        return _capture_one_case(
            case, cfg, adb=adb, app_cleanup=cleanup, case_index=case_index, case_total=case_total,
            extract_frames_flag=extract_frames_flag, precondition_cache=precondition_cache, judge_backend=judge_backend,
            wake_audio_cache=wake_audio_cache,
        )
    except BaseException:
        cleanup.stop(adb, case_id=case.case_id)
        if cfg.run.mute_after_case:
            _reset_case_volume(adb, case.case_id)
        raise


def _capture_one_case(
    case: EvalCase,
    cfg: AppConfig,
    *,
    adb: AdbClient,
    app_cleanup: CaseAppCleanup,
    case_index: int,
    case_total: int,
    extract_frames_flag: bool,
    precondition_cache: PreconditionCache | None,
    judge_backend: JudgeBackend,
    wake_audio_cache: _WakeAudioCache | None,
) -> _DeviceCapture:
    device_started_at = beijing_iso()
    _prog_device(
        case,
        index=case_index,
        total=case_total,
        device_status="running",
        device_label=f"准备中（{case_index}/{case_total}）",
        status="running",
    )
    serial = cfg.adb.resolved_serial
    state = adb.device_state()
    if not state or not state.ok:
        adb.connect(timeout_sec=cfg.adb.connect_timeout_sec)
    # Retry only packages left over from a failed or interrupted cleanup.
    app_cleanup.stop(adb, case_id=case.case_id)
    recording_enabled = cfg.run.recording_enabled
    use_scrcpy = recording_enabled and bool(cfg.capture.use_scrcpy)
    if recording_enabled and not use_scrcpy and not adb.has_screenrecord():
        raise AdbError("设备无 screenrecord（可改 capture.backend: scrcpy）")

    run_dir = _new_capture_dir(cfg.capture.local_root(), case.case_id)
    steps_dir = run_dir / "steps"
    steps_dir.mkdir(parents=True, exist_ok=True)
    text_mode = cfg.run.use_text_interface
    input_mode = "text" if text_mode else "voice"
    asr_enabled = _case_asr_images_enabled(cfg, text_mode=text_mode, recording_enabled=recording_enabled)
    asr_mode = str(cfg.asr.capture_mode or "offline").strip().lower()
    mos_from_video = _mos_use_video_deferred(cfg)
    capture_mos = cfg.mos.enabled and (recording_enabled or not mos_from_video)
    capture_stills = not recording_enabled and extract_frames_flag
    wake_enabled = cfg.run.wake_enabled and not text_mode
    wake_check_enabled = cfg.run.wake_check_enabled is not False
    cloud_tts = task_tts_library(cfg.tts.library_dir) if not text_mode and cfg.tts.prefer_library and case.steps else None
    if cloud_tts is not None:
        _prog_device(
            case, index=case_index, total=case_total, device_status="running",
            device_label=f"同步本用例预合成语音（{case_index}/{case_total}）", status="running",
        )
        cloud_tts.prepare(
            case.case_id, ((i, step.text) for i, step in enumerate(case.steps, 1)),
            backend=cfg.tts.backend, voice=cfg.tts.voice,
        )
    wake_recordings = _prepare_wake_attempts(
        cfg, steps_dir, wake_audio_cache, attempts=2 if wake_check_enabled else 1, cloud_tts=cloud_tts,
    ) if wake_enabled else []

    case_payload = {
        "case_id": case.case_id,
        "name": case.name,
        "description": case.description,
        "case_type": case.case_type,
        "object": case.object_name,
        "input_mode": input_mode,
        "scene": case.scene,
        "priority": case.priority,
        "path_labels": case.path_labels,
        "precondition_steps": list(case.precondition_steps),
        "round_count": int(getattr(case, "round_count", 1) or 1),
        "rounds": [
            {
                "round_index": r.round_index,
                "source_row": r.source_row,
                "category": r.category,
                "utterances": list(r.utterances),
                "expected": r.expected,
            }
            for r in (getattr(case, "rounds", None) or [])
        ],
        "steps": [
            {
                "text": s.text,
                "wait_sec": s.wait_sec,
                "round_index": int(getattr(s, "round_index", 1) or 1),
                "source_row": s.source_row,
            }
            for s in case.steps
        ],
        "expected": case.expected,
        "exceptions": case.exceptions(),
    }
    (run_dir / "case.json").write_text(
        json.dumps(case_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    _prog_device(
        case,
        index=case_index,
        total=case_total,
        device_status="running",
        device_label=f"预置条件（{case_index}/{case_total}）",
        status="running",
        run_dir=run_dir,
    )
    pre_info = prepare_case_precondition(
        case,
        cfg,
        adb=adb,
        cache=precondition_cache,
        app_cleanup=app_cleanup,
    )
    precondition_path = run_dir / "precondition.json"
    precondition_path.write_text(
        json.dumps(pre_info, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    scrcpy_args = list(cfg.capture.scrcpy_extra_args or [])
    recording_volume_settings = []
    if use_scrcpy and "--no-audio" not in scrcpy_args:
        for step in pre_info.get("steps", []):
            if step["source"] in ("deterministic:volume", "deterministic:mute"):
                setting = match_system_setting(step["text"])
                if setting is not None:
                    recording_volume_settings.append((step["text"], setting))

    _prog_device(
        case,
        index=case_index,
        total=case_total,
        device_status="running",
        device_label=f"{'准备文字指令' if text_mode else '合成语音'}（{case_index}/{case_total}）",
        status="running",
    )
    stimulus_steps: list[dict[str, Any]] = []
    total_execution = 0.0
    packages_path = cfg.precondition.resolved_packages_path()
    launch_packages = {**load_object_packages(packages_path), **load_packages_map(packages_path)}
    mango_package = launch_packages.get("芒果TV") or MANGO_PACKAGE

    def playback_app(current_app: str, launch_name: str) -> str:
        # "打开全屏" and "打开弹幕" are controls inside the current app.
        if "".join(launch_name.split()).casefold() == "芒果tv":
            return "芒果TV"
        return launch_name if launch_packages.get(launch_name) else current_app

    player_app = case.object_name
    for precondition in case.precondition_steps:
        player_app = playback_app(player_app, launch_app_name(precondition))
    playback_steps: set[int] = set()
    video_packages: dict[int, str] = {}
    round_expectations = {round_.round_index: round_.expected.strip() for round_ in case.rounds}
    case_expectations = case.exceptions()
    for i, step in enumerate(case.steps, 1):
        audio_meta = {}
        duration = 0.0
        if not text_mode:
            tts = synthesize_with_library(
                step.text,
                steps_dir / f"step_{i:02d}.wav",
                backend=cfg.tts.backend,
                voice=cfg.tts.voice,
                rate=cfg.tts.rate,
                case_id=case.case_id,
                step_index=i,
                ffmpeg_path=cfg.capture.ffmpeg_path,
                fallback_sapi=bool(cfg.tts.fallback_sapi),
                prefer_library=bool(cfg.tts.prefer_library),
                library_dir=str(cfg.tts.library_dir or ""),
            )
            duration = tts.duration_sec or wav_duration_sec(Path(tts.path))
            audio_meta = {"wav": tts.path, "backend": tts.backend, "duration_sec": duration}
        wait_sec = float(step.wait_sec)
        if cfg.latency.enabled:
            # Leave a full observation window before dispatching the next command.
            wait_sec = max(wait_sec, float(cfg.latency.window_sec))
        if not text_mode and i == len(case.steps):
            wait_sec = max(wait_sec, _FINAL_VOICE_MIN_WAIT_SEC)
        post = wait_sec
        if asr_enabled:
            post = max(post, float(cfg.asr.window_sec))
        if capture_mos:
            post = max(post, float(cfg.mos.window_sec))
        launch_name = launch_app_name(step.text)
        player_app = playback_app(player_app, launch_name)
        expected = round_expectations.get(
            step.round_index,
            case_expectations[i - 1] if len(case_expectations) == len(case.steps) else "",
        )
        # System-control cases may open Mango TV in a previous utterance.
        if is_playback_speed_step(step.text, expected) and (
            "".join(player_app.split()).casefold() in {"", "系统操控", "系统操作", "芒果tv"}
            or launch_packages.get(player_app) == mango_package
        ):
            playback_steps.add(i)
        elif not (launch_name and launch_name == player_app) and is_video_step(
            step.text, expected or (case.expected if i == len(case.steps) else ""), player_app
        ):
            video_packages[i] = launch_packages.get(player_app) or pre_info.get("opened_package") or ""
        app_package = launch_packages.get(launch_name, "")
        launch_package = app_package if cfg.run.skip_launch_ads else ""
        if launch_package:
            next_step = case.steps[i] if i < len(case.steps) else None
            if next_step is not None and "跳过" in next_step.text:
                launch_package = ""  # Leave the control available for the next test utterance.
            else:
                post = max(post, LAUNCH_AD_WINDOW_SEC)
        total_execution += duration + post
        stimulus_steps.append(
            {
                "index": i,
                "text": step.text,
                "round_index": step.round_index,
                "source_row": step.source_row,
                "expected": expected,
                "launch_package": launch_package,
                "app_package": app_package,
                "observe_app_launch": bool(launch_name and launch_name == case.object_name and not app_package),
                "wait_sec": wait_sec,
                **audio_meta,
            }
        )

    head = float(cfg.run.head_delay_sec) if recording_enabled else 0.0
    tail = float(cfg.run.tail_sec) if recording_enabled else 0.0
    wake_wait = max(0.0, float(cfg.run.wake_wait_sec)) if wake_check_enabled else _WAKE_DIRECT_WAIT_SEC
    wake_dur_est = sum(recording["duration_sec"] + max(2.0, wake_wait) for recording in wake_recordings)
    # Allow time for ADB state reads, volume setup and text broadcasts.
    buffer_sec = 2.0 + (4.0 if text_mode else 2.0) * len(stimulus_steps)
    buffer_sec += 2.0 * len(recording_volume_settings)
    # Unmapped apps also need a foreground-package lookup for each sample.
    media_reads = len(playback_steps) + sum(1 if pkg else 2 for pkg in video_packages.values())
    buffer_sec += 2 * MEDIA_SESSION_TIMEOUT_SEC * media_reads
    duration_sec = max(
        5,
        int(math_ceil(head + wake_dur_est + total_execution + tail + buffer_sec)),
    )
    # Keep the watchdog separate from normal stop timing. Wake evaluation runs
    # inside the recording and can take a full model timeout on each attempt.
    recording_limit_sec = duration_sec
    if recording_enabled and not text_mode:
        recording_limit_sec += _VOICE_RECORDING_GUARD_SEC
        if use_scrcpy and wake_check_enabled:
            recording_limit_sec += len(wake_recordings) * WAKE_CHECK_TIMEOUT_LIMIT_SEC
        if not use_scrcpy:
            # Do not push a short recording over Android 12's screenrecord limit.
            recording_limit_sec = max(duration_sec, min(180, recording_limit_sec))

    remote_dir = cfg.capture.remote_dir.rstrip("/")
    remote_file = f"{remote_dir}/{cfg.capture.remote_filename.lstrip('/')}"
    remote_on_device = remote_file if remote_file.startswith("/") else f"/{remote_file}"
    recorder_pid_file = f"{remote_on_device}.{uuid.uuid4().hex}.pid" if recording_enabled and not use_scrcpy else ""
    local_video = run_dir / "capture.mp4"

    if recording_enabled and not use_scrcpy:
        adb.ensure_remote_dir(remote_dir)
        adb.rm_remote(remote_on_device)

    timeline: dict[str, Any] = {
        "device_started_at": device_started_at,
        "clock_source": "s50_adb",
        "input_mode": input_mode,
        "head_delay_sec": head,
        "tail_sec": tail,
        "planned_duration_sec": duration_sec if recording_enabled else None,
        "recording_limit_sec": recording_limit_sec if recording_enabled else None,
        "recording_enabled": recording_enabled,
        "capture_backend": ("scrcpy" if use_scrcpy else "screenrecord") if recording_enabled else "screencap",
        "capture_audio": False,
        "mos_source_plan": "video" if mos_from_video else "host_mic",
        "wake": None,
        "steps": [],
    }

    capture_label = "录屏" if recording_enabled else "截图" if capture_stills else "无画面采集"
    recording_label = f"{capture_label}+{'文字指令' if text_mode else '播报'}"
    _prog_device(
        case,
        index=case_index,
        total=case_total,
        device_status="running",
        device_label=f"{recording_label}{'（scrcpy）' if use_scrcpy else ''}（{case_index}/{case_total}）",
        status="running",
    )
    scrcpy_proc = None
    scrcpy_meta = None
    final_play_end: float | None = None
    final_play_end_host = ""
    proc = None
    timing_stream = None
    secperf_logcat, voice_logcat, timing_error = "", "", ""

    def finish_timing_stream() -> None:
        nonlocal timing_stream, secperf_logcat, voice_logcat, timing_error
        if timing_stream is None:
            return
        stream, timing_stream = timing_stream, None
        try:
            try:
                stream.check_live()
            finally:
                stream.__exit__()
        except (OSError, RuntimeError) as exc:
            timing_error = str(exc)
        try:
            secperf_lines, voice_lines = [], []
            for line in stream.raw.read_text(encoding="utf-8").splitlines():
                if VOICE_LOGCAT_TAG.search(line):
                    voice_lines.append(line)
                elif SECPERF_LOGCAT_TAG.search(line) or TEXT_TIMING_LOGCAT_TAG.search(line):
                    secperf_lines.append(line)
            secperf_logcat = "\n".join(secperf_lines)
            voice_logcat = "\n".join(voice_lines)
        except OSError as exc:
            timing_error = timing_error or str(exc)

    def save_secperf() -> dict[str, Any]:
        finish_timing_stream()
        speech_log, speech_error = "", ""
        if not text_mode and timeline["steps"]:
            speech_log = voice_logcat
            if not speech_log or timing_error:
                try:
                    retained = adb.read_voice_timing_log()
                    speech_log = "\n".join(dict.fromkeys((*speech_log.splitlines(), *retained.splitlines())))
                except (AdbError, OSError) as exc:
                    speech_error = f"logcat AISF_VOICE_TIMING：{exc}"
        summary, raw, errors = collect_case_timing(
            adb, timeline["steps"], speech_log, text_mode=text_mode, enabled=cfg.latency.enabled,
            window_sec=cfg.latency.window_sec, voice_error=speech_error,
            streamed_logcat=secperf_logcat, stream_error=timing_error,
        )
        if timeline["steps"]:
            print(f"[echo-eval] case={case.case_id} 秒控时延日志 source={summary['log_source'] or 'unavailable'}", flush=True)
        for error in errors:
            print(f"[echo-eval][warn] 秒控时延日志 case={case.case_id}: {error}", flush=True)
        (run_dir / "latency_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        try:
            write_utterance_logs(
                run_dir, timeline["steps"], summary, raw, speech_log, text_mode=text_mode,
                window_sec=cfg.latency.window_sec, read_errors=errors,
            )
        except OSError as exc:
            print(f"[echo-eval][warn] 逐句设备日志 case={case.case_id}: {exc}", flush=True)
        return summary

    def sample_device_time(phase: str) -> tuple[str, float]:
        nonlocal last_device_time
        observed = _read_case_device_time(adb, case.case_id, phase)
        if observed < last_device_time:
            raise AdbError(f"设备系统时间回拨（{phase}），无法对齐指令打点")
        last_device_time = observed
        return beijing_iso(observed), round((observed - recording_reference).total_seconds(), 3)

    def save_case_frame(index: int) -> str | None:
        frame = run_dir / "frames" / f"frame_{index:06d}.png"
        try:
            adb.screencap_png(frame, timeout=8)
        except (AdbError, OSError) as exc:
            frame.unlink(missing_ok=True)
            print(f"[echo-eval][warn] case={case.case_id} 截图 {frame.name} 失败：{exc}", flush=True)
            return None
        return frame.name

    try:
        try:
            timing_stream = SecPerfTimingStream(adb, run_dir).__enter__()
            timing_stream.mark()
        except (OSError, RuntimeError) as exc:
            timing_error = str(exc)
        for attempt in range(2 if use_scrcpy else 1):
            phase = "录屏启动前" if recording_enabled else "用例开始前"
            recording_reference = _read_case_device_time(adb, case.case_id, phase, retry_timeout=True)
            recording_timer = time.monotonic()
            if use_scrcpy:
                scrcpy_proc, scrcpy_meta = start_scrcpy_record(
                    local_video,
                    serial=serial,
                    duration_sec=recording_limit_sec,
                    scrcpy_path=cfg.capture.scrcpy_path,
                    adb_path=adb.adb_bin,
                    audio_codec=cfg.capture.scrcpy_audio_codec,
                    audio_encoder=cfg.capture.scrcpy_audio_encoder,
                    max_size=int(cfg.capture.scrcpy_max_size),
                    video_bit_rate=str(cfg.capture.scrcpy_video_bit_rate),
                    extra_args=scrcpy_args,
                    require_audio=bool(cfg.capture.scrcpy_require_audio),
                    stop_early=True,
                )
            elif recording_enabled:
                proc = adb.screenrecord_start(remote_on_device, recording_limit_sec, pid_file=recorder_pid_file)
            if head > 0:
                time.sleep(head)

            # A startup retry is safe here because the case hasn't sent any utterance.
            if scrcpy_proc is not None and scrcpy_meta is not None:
                try:
                    wait_scrcpy_started(scrcpy_proc, scrcpy_meta)
                    print(f"[echo-eval] case={case.case_id} scrcpy 录屏已就绪", flush=True)
                except ScrcpyError as exc:
                    if attempt > 0:
                        raise
                    stop_scrcpy_record(scrcpy_proc)
                    scrcpy_proc = None
                    print(f"[echo-eval][warn] scrcpy 启动失败，重试一次 case={case.case_id}：{exc}", flush=True)
                    time.sleep(0.3)
                    continue
            break

        last_device_time = recording_reference
        if recording_enabled:
            timeline["record_started_at"] = beijing_iso(recording_reference)
        if recording_volume_settings:
            # scrcpy's output capture can move the media stream to an output
            # with its own volume index. Set the same baseline on that output.
            recording_volume_steps = []
            pre_info["recording_volume_steps"] = recording_volume_steps
            try:
                for text, setting in recording_volume_settings:
                    try:
                        commands = setting.apply(adb)
                    except AdbError as exc:
                        recording_volume_steps.append({"text": text, "ok": False, "error": str(exc)})
                        raise AdbError(f"录屏启动后重设「{text}」失败: {exc}") from exc
                    recording_volume_steps.append({"text": text, "ok": True, "commands": commands})
            finally:
                precondition_path.write_text(
                    json.dumps(pre_info, ensure_ascii=False, indent=2), encoding="utf-8"
                )
        wake_ready_at = None
        if wake_enabled:
            wake_dir = run_dir / "wake_check"
            if wake_check_enabled:
                wake_dir.mkdir(parents=True, exist_ok=True)
            # At most 2 attempts: initial + one retry on model-declared failure.
            max_wake_attempts = len(wake_recordings)
            wake_ok = False
            use_mock_wake_check = judge_backend == "mock" and cfg.run.wake_check_enabled is None
            for attempt, recording in enumerate(wake_recordings, 1):
                _prog_device(
                    case,
                    index=case_index,
                    total=case_total,
                    device_status="running",
                    device_label=(
                        f"唤醒播报「{cfg.run.wake_text}」"
                        f"（{attempt}/{max_wake_attempts}）（{case_index}/{case_total}）"
                    ),
                    status="running",
                )
                before = wake_dir / f"attempt{attempt}_before.png"
                if wake_check_enabled:
                    try:
                        adb.screencap_png(before)
                    except AdbError as e:
                        print(f"[echo-eval][warn] wake before screencap: {e}", flush=True)
                wake_play_started, wake_offset = sample_device_time(f"第 {attempt} 次唤醒播放前")
                play_audio_file(recording["wav"], ffmpeg_path=cfg.capture.ffmpeg_path)
                if not wake_check_enabled:
                    wake_ready_at = time.monotonic() + _WAKE_DIRECT_WAIT_SEC
                wake_play_ended, wake_end_offset = sample_device_time(f"第 {attempt} 次唤醒播放后")
                # Overwrite the wake timeline on a subsequent attempt.
                wake_record = {
                    **recording,
                    "text": str(cfg.run.wake_text),
                    "wait_sec": wake_wait,
                    "play_started_at": wake_play_started,
                    "play_ended_at": wake_play_ended,
                    "play_offset_sec": wake_offset,
                    "play_end_offset_sec": wake_end_offset,
                    "attempt": attempt,
                    "max_attempts": max_wake_attempts,
                }
                timeline["wake"] = wake_record
                if not wake_check_enabled:
                    wake_record.update(judged=False, status="unchecked", ok=None)
                    print("[echo-eval] 已关闭模型确认唤醒，唤醒词播完两秒后继续。", flush=True)
                    break
                observe = max(1.5, min(wake_wait, 4.0)) if wake_wait > 0 else 2.0
                after_paths: list[str] = []
                # 2 frames in observe window
                for fi in range(2):
                    if fi == 0:
                        time.sleep(observe * 0.45)
                    else:
                        time.sleep(max(0.3, observe * 0.45))
                    ap = wake_dir / f"attempt{attempt}_after_{fi}.png"
                    try:
                        adb.screencap_png(ap)
                        after_paths.append(str(ap))
                    except AdbError as e:
                        print(f"[echo-eval][warn] wake after screencap: {e}", flush=True)
                remain = max(0.0, wake_wait - observe)
                if remain > 0:
                    time.sleep(remain)
                if use_mock_wake_check:
                    verdict = evaluate_wake_images_mock(
                        before, after_paths, wake_text=str(cfg.run.wake_text)
                    )
                else:
                    verdict = evaluate_wake_images(
                        before, after_paths, wake_text=str(cfg.run.wake_text)
                    )
                wake_record.update({
                    "judged": True,
                    "status": verdict.get("status") or ("ok" if verdict.get("ok") else "failed"),
                    "ok": bool(verdict.get("ok")),
                    "reason": verdict.get("reason") or "",
                    "ui_changed": verdict.get("ui_changed"),
                    "has_bubble": verdict.get("has_bubble"),
                    "before": str(before),
                    "after": after_paths,
                    "note": "唤醒判定；失败可再试 1 次；最终失败跳过本条语料",
                })
                print(
                    f"[echo-eval] wake attempt={attempt}/{max_wake_attempts} "
                    f"ok={verdict.get('ok')} reason={verdict.get('reason') or ''}",
                    flush=True,
                )
                if verdict.get("ok"):
                    wake_ok = True
                    break
                if attempt >= max_wake_attempts:
                    break
                print(
                    f"[echo-eval] wake failed, retry once case={case.case_id}",
                    flush=True,
                )
            if wake_check_enabled and not wake_ok:
                raise WakeFailed(
                    str((timeline.get("wake") or {}).get("reason") or "唤醒失败")
                )

        last_frame = None
        for step_i, item in enumerate(stimulus_steps, 1):
            _prog_device(
                case,
                index=case_index,
                total=case_total,
                device_status="running",
                device_label=f"{'下发' if text_mode else '播放'}第 {step_i}/{len(stimulus_steps)} 句（{case_index}/{case_total}）",
                status="running",
            )
            before_controls = read_system_snapshot(adb)
            if step_i in playback_steps:
                before_controls["mango_playback"] = read_mango_playback(adb, mango_package)
            elif step_i in video_packages:
                before_controls["media_session"] = read_video_session(adb, video_packages[step_i])
            if item["observe_app_launch"]:
                app_cleanup.begin_foreground_check(adb)
            app_cleanup.remember(item["app_package"])
            if step_i == 1 and wake_ready_at is not None:
                remaining = wake_ready_at - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
            if step_i == 1 and capture_stills:
                last_frame = save_case_frame(0)
            action = "文字广播" if text_mode else "语音播放"
            started_at, start_offset = sample_device_time(f"第 {step_i} 条语料{action}前")
            step_record = dict(item)
            if text_mode:
                step_record.update(broadcast_started_at=started_at, broadcast_start_offset_sec=start_offset)
            else:
                step_record.update(play_started_at=started_at, play_offset_sec=start_offset)
            timeline["steps"].append(step_record)
            if text_mode:
                adb.send_sec_control_text(item["text"])
            else:
                play_audio_file(item["wav"], ffmpeg_path=cfg.capture.ffmpeg_path)
                if step_i == len(stimulus_steps):
                    final_play_end = time.monotonic()
                    final_play_end_host = beijing_iso(timespec="milliseconds")
            # A delayed retry here would no longer represent the dispatch or playback end.
            ended_at, end_offset = sample_device_time(f"第 {step_i} 条语料{action}后")
            if text_mode:
                step_record.update(broadcast_returned_at=ended_at, broadcast_return_offset_sec=end_offset)
            else:
                step_record.update(play_ended_at=ended_at, play_end_offset_sec=end_offset)
                if final_play_end is not None:
                    recording_window = f" 额外尾录={tail:g}s 录屏上限={recording_limit_sec}s" if recording_enabled else ""
                    print(
                        f"[echo-eval] case={case.case_id} 末句播放结束 host={final_play_end_host} "
                        f"s50={ended_at} 最少观察={_FINAL_VOICE_MIN_WAIT_SEC:g}s{recording_window}",
                        flush=True,
                    )

            mos_info: dict[str, Any] = {"enabled": bool(cfg.mos.enabled)}
            mic_proc = None
            mic_meta = None
            if capture_mos and mos_from_video:
                mos_info.update(
                    {
                        "source": "video",
                        "deferred": True,
                        "ok": True,
                        "path": "",
                        "window_sec": float(cfg.mos.window_sec),
                    }
                )
            elif capture_mos:
                mos_wav = run_dir / "mos_audio" / f"step_{step_i:02d}.wav"
                try:
                    mic_proc, mic_meta = start_host_mic_record(
                        mos_wav,
                        duration_sec=float(cfg.mos.window_sec),
                        ffmpeg_path=cfg.capture.ffmpeg_path,
                        input_format=cfg.mos.input_format,
                        input_device=cfg.mos.input_device,
                        sample_rate=int(cfg.mos.sample_rate),
                    )
                    mos_info.update(host_mic_meta(mic_meta))
                    mos_info["source"] = "host_mic"
                except HostMicError as e:
                    mos_info.update(
                        {"ok": False, "error": str(e), "path": "", "source": "host_mic"}
                    )
            elif cfg.mos.enabled:
                mos_info.update(ok=False, source="video", error="录屏已关闭，未采集视频音轨")

            # ASR may use live images or extract them from the video later.
            post_info: dict[str, Any] = {
                "asr_enabled": asr_enabled,
                "asr_capture_mode": asr_mode,
                "latency_enabled": bool(cfg.latency.enabled),
                "latency_mode": "secperf",
            }
            post_elapsed = 0.0
            launch_ad = None
            if item["launch_package"]:
                ad_started = time.monotonic()
                launch_ad = skip_launch_ad(adb, item["launch_package"])
                post_elapsed = time.monotonic() - ad_started
            do_live_asr = asr_enabled and asr_mode in ("live", "hybrid")
            if do_live_asr:
                _prog_device(
                    case,
                    index=case_index,
                    total=case_total,
                    device_status="running",
                    device_label=(
                        f"ASR 采图 第 {step_i}/{len(stimulus_steps)} 句"
                        f"（{case_index}/{case_total}）"
                    ),
                    status="running",
                )
                poll = poll_post_speech(
                    adb,
                    run_dir / "post_speech_frames",
                    asr=cfg.asr,
                    latency=LatencyConfig(enabled=False),
                    ffmpeg_path=cfg.capture.ffmpeg_path,
                    step_index=step_i,
                )
                post_info.update(post_speech_meta(poll))
                post_elapsed += float(poll.elapsed_sec or 0.0)
            elif asr_enabled and asr_mode == "offline":
                # Keep wall time so on-screen transcript can appear in the recording.
                need = max(0, float(cfg.asr.window_sec) - post_elapsed)
                if need > 0:
                    time.sleep(need)
                post_elapsed += need
                post_info["asr"] = {
                    "enabled": True,
                    "mode": "offline_pending",
                    "paths": [],
                    "offsets_sec": [],
                    "count": 0,
                }

            mos_elapsed = 0.0
            if mic_proc is not None and mic_meta is not None:
                mic_meta = finish_host_mic_record(mic_proc, mic_meta)
                mos_info.update(host_mic_meta(mic_meta))
                mos_elapsed = float(cfg.mos.window_sec)
            elif capture_mos and mos_from_video:
                # Keep wall time so assistant reply lands inside the video window.
                extra = max(0.0, float(cfg.mos.window_sec) - post_elapsed)
                if extra > 0:
                    time.sleep(extra)
                mos_elapsed = float(cfg.mos.window_sec)

            wait_sec = float(item["wait_sec"])
            if item["launch_package"]:
                wait_sec = max(wait_sec, LAUNCH_AD_WINDOW_SEC)
            remain_wait = max(0.0, wait_sec - max(post_elapsed, mos_elapsed))
            if final_play_end is not None:
                # A failed microphone capture can report its full nominal window
                # even when it returned immediately. Check elapsed host time too.
                remain_wait = max(remain_wait, _FINAL_VOICE_MIN_WAIT_SEC - (time.monotonic() - final_play_end))
            if remain_wait > 0:
                time.sleep(remain_wait)

            if capture_stills:
                after_frame = save_case_frame(step_i)
                step_record["evidence_images"] = {"before": last_frame, "after": after_frame}
                last_frame = after_frame
            after_controls = read_system_snapshot(adb)
            if step_i in playback_steps:
                before_rate = before_controls["mango_playback"]
                after_rate = read_mango_playback(adb, mango_package)
                after_controls["mango_playback"] = after_rate
                print(
                    f"[echo-eval] case={case.case_id} step={step_i} 芒果TV MediaSession 倍速 "
                    f"before={before_rate['speed']} ({before_rate['status']}) "
                    f"after={after_rate['speed']} ({after_rate['status']})", flush=True,
                )
            elif step_i in video_packages:
                after_controls["media_session"] = read_video_session(adb, video_packages[step_i])
            if item["observe_app_launch"]:
                app_cleanup.finish_foreground_check(adb)

            asr_poll = post_info.get("asr") or {"enabled": asr_enabled}
            if asr_enabled:
                # normalize paths key for judge (compat with P1 field name)
                asr_poll = {
                    "enabled": True,
                    "paths": asr_poll.get("paths") or [],
                    "offsets_sec": asr_poll.get("offsets_sec") or [],
                    "early_stopped": asr_poll.get("early_stopped"),
                    "count": asr_poll.get("count"),
                }
            step_record.update(
                asr_poll=asr_poll, post_speech=post_info, mos_record=mos_info,
                device_state={"before": before_controls, "after": after_controls}, launch_ad=launch_ad,
            )
        if recording_enabled:
            if tail > 0:
                if text_mode:
                    remaining = duration_sec - (time.monotonic() - recording_timer)
                    time.sleep(max(0.0, min(tail, remaining)))
                else:
                    time.sleep(tail)
            stop_time = time.monotonic()
            stop_info: dict[str, Any] = {
                "request_offset_sec": round(stop_time - recording_timer, 3),
                "requested": False,
            }
            if final_play_end is not None:
                stop_info.update(
                    play_returned_at_host=final_play_end_host,
                    request_at_host=beijing_iso(timespec="milliseconds"),
                    wait_after_play_sec=round(stop_time - final_play_end, 3),
                    min_wait_after_play_sec=_FINAL_VOICE_MIN_WAIT_SEC,
                )
                print(
                    f"[echo-eval] case={case.case_id} 请求停录 host={stop_info['request_at_host']} "
                    f"末句播完后等待={stop_info['wait_after_play_sec']:.3f}s",
                    flush=True,
                )
            timeline["recording_stop"] = stop_info
            if use_scrcpy:
                assert scrcpy_proc is not None and scrcpy_meta is not None
                scrcpy_done = wait_scrcpy_record(
                    scrcpy_proc,
                    scrcpy_meta,
                    timeout_sec=None if text_mode else _SCRCPY_FINALIZE_TIMEOUT_SEC,
                    ffmpeg_path=cfg.capture.ffmpeg_path,
                )
                stop_info.update(
                    requested=bool(scrcpy_done.get("stop_requested")),
                    ended_early=bool(scrcpy_done.get("ended_early")),
                    warning=scrcpy_done.get("stop_warning") or "",
                )
                timeline["scrcpy_record"] = {
                    "audio": scrcpy_done.get("audio"),
                    "returncode": scrcpy_done.get("returncode"),
                    "warn": scrcpy_done.get("warn") or "",
                    "ffprobe": scrcpy_done.get("ffprobe") or "",
                    "stderr_tail": (scrcpy_done.get("stderr") or "")[-800:],
                }
            else:
                assert proc is not None
                try:
                    stop_info["requested"] = adb.screenrecord_stop(
                        proc, remote_path=remote_on_device, pid_file=recorder_pid_file,
                    )
                    stop_info["ended_early"] = not stop_info["requested"]
                except AdbError as exc:
                    stop_info["warning"] = f"ADB 录屏主动停止失败，将等待录屏上限：{exc}"
                    print(f"[echo-eval][warn] {stop_info['warning']}", flush=True)
                # screenrecord_wait adds a finalization allowance. Do not wait a
                # second full recording duration if the device did not acknowledge.
                wait_budget = recording_limit_sec
                if not text_mode:
                    wait_budget = 0 if stop_info["requested"] else max(
                        0, math.ceil(recording_limit_sec - (time.monotonic() - recording_timer))
                    )
                adb.screenrecord_wait(proc, duration_sec=wait_budget)
            if final_play_end is not None:
                stop_info["finalized_at_host"] = beijing_iso(timespec="milliseconds")
                level = "[warn]" if stop_info.get("ended_early") or stop_info.get("warning") else ""
                print(
                    f"[echo-eval]{level} case={case.case_id} 停录处理完成 host={stop_info['finalized_at_host']} "
                    f"提前退出={stop_info.get('ended_early')} 主动停录={stop_info['requested']}",
                    flush=True,
                )
    except Exception:
        if use_scrcpy:
            stop_scrcpy_record(scrcpy_proc)
        elif proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        if timeline["steps"]:
            try:
                save_secperf()
                (run_dir / "timeline.json").write_text(
                    json.dumps(timeline, ensure_ascii=False, indent=2), encoding="utf-8",
                )
            except OSError as exc:
                print(f"[echo-eval][warn] 保存中断用例的 SecPerf 结果失败: {exc}", flush=True)
        raise
    finally:
        finish_timing_stream()
        if recorder_pid_file:
            try:
                adb.rm_remote(recorder_pid_file)
            except (AdbError, OSError) as exc:
                print(f"[echo-eval][warn] 清理 ADB 录屏 PID 文件失败: {exc}", flush=True)

    latency_summary = save_secperf()
    if use_scrcpy:
        _prog_device(
            case,
            index=case_index,
            total=case_total,
            device_status="running",
            device_label=f"整理录屏（{case_index}/{case_total}）",
            status="running",
        )
        if not local_video.is_file():
            raise ScrcpyError(f"scrcpy 未写出 {local_video}")
        timeline["capture_audio"] = probe_has_audio(
            local_video, ffmpeg_path=cfg.capture.ffmpeg_path
        )
        if not timeline["capture_audio"]:
            warn = (timeline.get("scrcpy_record") or {}).get("warn") or ""
            print(
                f"[echo-eval][warn] capture.mp4 无音轨 case={case.case_id} "
                f"ffprobe={(timeline.get('scrcpy_record') or {}).get('ffprobe')} "
                f"{warn}",
                flush=True,
            )
    elif recording_enabled:
        _prog_device(
            case,
            index=case_index,
            total=case_total,
            device_status="running",
            device_label=f"拉取录屏（{case_index}/{case_total}）",
            status="running",
        )
        adb.pull(_device_posix(remote_on_device), local_video)
        adb.rm_remote(remote_on_device)

    # Deferred MOS: cut wav from capture.mp4 after recording is ready.
    if capture_mos and mos_from_video:
        has_a = bool(timeline.get("capture_audio"))
        for step in timeline.get("steps") or []:
            if not isinstance(step, dict):
                continue
            rec = step.get("mos_record") or {}
            if not rec.get("deferred"):
                continue
            step_i = int(step.get("index") or 0)
            mos_wav = run_dir / "mos_audio" / f"step_{step_i:02d}.wav"
            if not has_a:
                if str(cfg.mos.source or "auto").strip().lower() == "auto":
                    # Fall back to empty; host mic already skipped this case.
                    rec.update(
                        {
                            "ok": False,
                            "deferred": False,
                            "error": "mp4 无音轨，auto 本趟未录主机麦",
                            "path": "",
                            "source": "video",
                        }
                    )
                else:
                    sc = timeline.get("scrcpy_record") or {}
                    hint = ""
                    if not sc.get("ffprobe") or "not found" in str(sc.get("ffprobe") or ""):
                        hint = "；请检查 PATH/ffmpeg_path 旁是否有 ffprobe"
                    elif sc.get("warn"):
                        hint = f"；{sc.get('warn')}"
                    rec.update(
                        {
                            "ok": False,
                            "deferred": False,
                            "error": f"capture.mp4 无音轨（no_audio_track）{hint}",
                            "path": "",
                            "source": "video",
                            "code": "no_audio_track",
                        }
                    )
                step["mos_record"] = rec
                continue
            try:
                start = float(_post_input_offset(step) or 0.0)
                extract_wav_segment(
                    local_video,
                    mos_wav,
                    start_sec=start,
                    duration_sec=float(cfg.mos.window_sec),
                    sample_rate=int(cfg.mos.sample_rate),
                    ffmpeg_path=cfg.capture.ffmpeg_path,
                )
                rec.update(
                    {
                        "ok": True,
                        "deferred": False,
                        "path": str(mos_wav),
                        "source": "video",
                        "start_sec": start,
                        "error": "",
                    }
                )
            except VideoAudioError as e:
                rec.update(
                    {
                        "ok": False,
                        "deferred": False,
                        "path": "",
                        "source": "video",
                        "error": str(e),
                    }
                )
            step["mos_record"] = rec

    # Offline / hybrid ASR: sample frames from capture.mp4 after recording.
    if recording_enabled and asr_enabled and asr_mode in ("offline", "hybrid") and local_video.is_file():
        asr_dir = run_dir / "asr_frames"
        for step in timeline.get("steps") or []:
            if not isinstance(step, dict):
                continue
            poll = step.get("asr_poll") if isinstance(step.get("asr_poll"), dict) else {}
            live_paths = [str(p) for p in (poll.get("paths") or []) if p]
            need_offline = asr_mode == "offline" or len(live_paths) < 2
            if not need_offline:
                continue
            start = float(step.get("play_end_offset_sec") or 0.0)
            offline = extract_asr_frames_from_video(
                local_video,
                asr_dir,
                start_sec=start,
                window_sec=float(cfg.asr.window_sec),
                interval_sec=float(cfg.asr.interval_sec),
                ffmpeg_path=cfg.capture.ffmpeg_path,
                step_index=int(step.get("index") or 0),
            )
            merged = live_paths + [str(p) for p in (offline.get("paths") or []) if p]
            seen_p: set[str] = set()
            uniq: list[str] = []
            for p in merged:
                if p not in seen_p:
                    seen_p.add(p)
                    uniq.append(p)
            step["asr_poll"] = {
                "enabled": True,
                "mode": offline.get("mode") or asr_mode,
                "paths": uniq,
                "offsets_sec": list(offline.get("offsets_sec") or []),
                "count": len(uniq),
                "early_stopped": bool(poll.get("early_stopped")),
                "offline": {
                    "ok": offline.get("ok"),
                    "count": offline.get("count"),
                    "error": offline.get("error") or "",
                },
            }

    _prog_device(
        case,
        index=case_index,
        total=case_total,
        device_status="running",
        device_label=f"清理应用与回桌面（{case_index}/{case_total}）",
        status="running",
    )
    timeline["app_cleanup"] = app_cleanup.stop(adb, case_id=case.case_id)
    home_after_pull = _return_to_system_home(
        cfg, adb=adb, case_id=case.case_id, phase="after_pull", wait=True
    )
    timeline["return_home_after_pull"] = home_after_pull
    if cfg.run.mute_after_case:
        timeline["volume_reset_after_case"] = _reset_case_volume(adb, case.case_id)
    timeline["device_finished_at"] = beijing_iso()
    (run_dir / "timeline.json").write_text(
        json.dumps(timeline, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    update_case(
        index=case_index,
        case_id=case.case_id,
        name=case.name,
        status="running",
        device_status="done",
        device_label="设备执行完成",
        judge_status="queued",
        judge_label="排队等待评判",
        run_dir=str(run_dir),
        phase="queued_judge",
        phase_label="设备完成 · 评判排队",
        touch_device_current=True,
    )

    return _DeviceCapture(
        case=case,
        case_index=case_index,
        case_total=case_total,
        run_dir=run_dir,
        local_video=local_video,
        timeline=timeline,
        tts_meta=[] if text_mode else stimulus_steps,
        home_after_pull=home_after_pull,
        extract_frames_flag=extract_frames_flag,
        latency_summary=latency_summary,
        precondition_info=pre_info,
    )


def _post_input_offset(step: dict[str, Any]) -> float | None:
    return step.get("broadcast_return_offset_sec", step.get("latency_start_offset_sec", step.get("play_end_offset_sec")))


def _judge_frame_anchors(timeline: dict[str, Any], fps: float, frame_count: int) -> tuple[int, ...]:
    reference = None
    try:
        reference = datetime.fromisoformat(timeline["record_started_at"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, ValueError):
        pass
    anchors = set()
    for step in timeline.get("steps", []):
        offset = _post_input_offset(step)
        action = (step.get("latency") or {}).get("action_started_at")
        if reference is not None and isinstance(action, str):
            try:
                action_offset = (datetime.fromisoformat(action.replace("Z", "+00:00")) - reference).total_seconds()
                if action_offset >= 0:
                    offset = action_offset
            except (TypeError, ValueError):
                pass
        if isinstance(offset, (int, float)) and math.isfinite(offset) and offset >= 0:
            anchors.add(min(frame_count - 1, math.ceil(offset * fps)))
    return tuple(sorted(anchors))


def judge_one_capture(
    cap: _DeviceCapture,
    cfg: AppConfig,
    *,
    judge_backend: JudgeBackend = "auto",
) -> RunResult:
    """Prepare screenshot evidence, run the judge and write a report."""
    case = cap.case
    idx = cap.case_index
    input_mode = cap.timeline.get("input_mode", "voice")
    text_mode = input_mode == "text"
    recording_enabled = cap.timeline.get("recording_enabled", True)
    asr_enabled = _case_asr_images_enabled(cfg, text_mode=text_mode, recording_enabled=recording_enabled)
    try:
        _prog_judge(
            case,
            index=idx,
            judge_status="running",
            judge_label="抽帧中" if recording_enabled else "整理截图",
            status="running",
        )
        frame_paths: list[str] = []
        frames_dir = cap.run_dir / "frames"
        if not recording_enabled:
            frame_paths = collect_images(cap.run_dir)
        elif cap.extract_frames_flag and cfg.capture.fps > 0:
            frames = extract_frames(
                cap.local_video,
                frames_dir,
                fps=cfg.capture.fps,
                ffmpeg_path=cfg.capture.ffmpeg_path,
            )
            frame_paths = [str(p) for p in frames]

        expects = case.exceptions()
        if not expects:
            raise JudgeError(f"用例 {case.case_id} 无预期结果，无法评判")

        _prog_judge(
            case,
            index=idx,
            judge_status="running",
            judge_label="VL/mock 评判中",
            status="running",
        )
        steps = cap.timeline.get("steps", [])
        case_context = {
            "input_mode": input_mode,
            "capture_backend": cap.timeline.get("capture_backend"),
            "precondition_steps": case.precondition_steps,
            "case_device_state": {
                "before": (steps[0].get("device_state") or {}).get("before") if steps else None,
                "after": (steps[-1].get("device_state") or {}).get("after") if steps else None,
            },
            "steps": [
                {
                    "step_index": step["index"],
                    "round_index": step["round_index"],
                    "utterance": step["text"],
                    "expected": step["expected"],
                    "device_state": step.get("device_state"),
                    **({"evidence_images": step["evidence_images"]} if "evidence_images" in step else {}),
                }
                for step in steps
            ],
        }
        threshold = cfg.capture.judge_frame_change_threshold_pct
        frame_filter = FrameFilterOptions(
            threshold_pct=threshold,
            protected_indices=_judge_frame_anchors(cap.timeline, cfg.capture.fps, len(frame_paths)),
            ffmpeg_path=cfg.capture.ffmpeg_path,
        ) if recording_enabled and threshold > 0 and frame_paths else None
        evaluation = judge_images(
            exceptions=expects, run_dir=cap.run_dir, backend=judge_backend, case_context=case_context,
            frame_filter=frame_filter,
        )
        passed = evaluation.get("passed")

        asr_summary: dict[str, Any] = {
            "enabled": asr_enabled,
            "total": 0,
            "passed": 0,
            "failed": 0,
            "accuracy": None,
            "utterances": [],
        }
        if cfg.asr.enabled and not text_mode and not asr_enabled:
            asr_summary["status_reason"] = "录屏已关闭，未执行离线 ASR 截图评判"
        if asr_enabled:
            _prog_judge(
                case,
                index=idx,
                judge_status="running",
                judge_label="ASR 准确率评判中",
                status="running",
            )
            step_rows = (cap.timeline or {}).get("steps") or []
            asr_out_dir = cap.run_dir / "asr"
            asr_out_dir.mkdir(parents=True, exist_ok=True)
            for step in step_rows:
                if not isinstance(step, dict):
                    continue
                spoken = str(step.get("text") or "")
                poll = step.get("asr_poll") or {}
                paths = [str(p) for p in (poll.get("paths") or []) if p]
                try:
                    asr_eval = judge_asr_utterance(
                        spoken_text=spoken,
                        image_paths=paths,
                        backend=judge_backend,
                        ignore_texts=list(cfg.asr.ignore_texts),
                        write_path=asr_out_dir / f"step_{int(step.get('index') or 0):02d}.json",
                    )
                except Exception as e:
                    asr_eval = {
                        "passed": False,
                        "result_parsed": {
                            "match": False,
                            "recognized_text": "",
                            "spoken_text": spoken,
                            "reason": f"ASR 评判异常: {e}",
                        },
                        "backend": judge_backend,
                    }
                parsed = asr_eval.get("result_parsed") if isinstance(asr_eval, dict) else {}
                if not isinstance(parsed, dict):
                    parsed = {}
                ok = bool(asr_eval.get("passed")) if isinstance(asr_eval, dict) else False
                asr_summary["total"] += 1
                if ok:
                    asr_summary["passed"] += 1
                else:
                    asr_summary["failed"] += 1
                asr_summary["utterances"].append(
                    {
                        "index": step.get("index"),
                        "spoken_text": spoken,
                        "recognized_text": parsed.get("recognized_text") or "",
                        "passed": ok,
                        "reason": parsed.get("reason") or "",
                        "backend": asr_eval.get("backend") if isinstance(asr_eval, dict) else "",
                        "image_count": len(paths),
                        "early_stopped": bool(poll.get("early_stopped")),
                        "evaluation_path": (
                            asr_eval.get("evaluation_path") if isinstance(asr_eval, dict) else ""
                        ),
                    }
                )
            if asr_summary["total"] > 0:
                asr_summary["accuracy"] = round(
                    asr_summary["passed"] / float(asr_summary["total"]), 4
                )
            (cap.run_dir / "asr_summary.json").write_text(
                json.dumps(asr_summary, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        mos_summary: dict[str, Any] = {
            "enabled": bool(cfg.mos.enabled),
            "total": 0,
            "scored": 0,
            "na": 0,
            "mean_mos": None,
            "utterances": [],
        }
        if cfg.mos.enabled:
            _prog_judge(
                case,
                index=idx,
                judge_status="running",
                judge_label="TTS MOS 评判中",
                status="running",
            )
            mos_out = cap.run_dir / "mos"
            mos_out.mkdir(parents=True, exist_ok=True)
            scores: list[float] = []
            for step in (cap.timeline or {}).get("steps") or []:
                if not isinstance(step, dict):
                    continue
                rec = step.get("mos_record") or {}
                wav = rec.get("path") if rec.get("ok") else None
                try:
                    mos_eval = judge_mos_utterance(
                        wav_path=wav,
                        backend="mock" if judge_backend == "mock" else "heuristic",
                        min_speech_sec=float(cfg.mos.min_speech_sec),
                        ignore_non_speech=bool(cfg.mos.ignore_non_speech),
                        write_path=mos_out / f"step_{int(step.get('index') or 0):02d}.json",
                    )
                except Exception as e:
                    mos_eval = {
                        "status": "error",
                        "mos": None,
                        "reason": str(e),
                        "na": False,
                        "passed": False,
                    }
                status = str(mos_eval.get("status") or "error")
                mos_summary["total"] += 1
                if status == "scored" and mos_eval.get("mos") is not None:
                    mos_summary["scored"] += 1
                    scores.append(float(mos_eval["mos"]))
                elif status == "no_speech" or mos_eval.get("na"):
                    mos_summary["na"] += 1
                mos_summary["utterances"].append(
                    {
                        "index": step.get("index"),
                        "status": status,
                        "mos": mos_eval.get("mos"),
                        "reason": mos_eval.get("reason") or "",
                        "wav_path": mos_eval.get("wav_path") or "",
                        "record_error": rec.get("error") or "",
                    }
                )
            if scores:
                mos_summary["mean_mos"] = round(sum(scores) / len(scores), 2)
            (cap.run_dir / "mos_summary.json").write_text(
                json.dumps(mos_summary, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        report_path = cap.run_dir / "report.md"
        payload = {
            "passed": passed,
            "input_mode": input_mode,
            "capture_backend": cap.timeline.get("capture_backend"),
            "judge_backend": evaluation.get("backend"),
            "run_dir": str(cap.run_dir),
            "evaluation": evaluation,
            "asr": asr_summary,
            "latency": cap.latency_summary,
            "mos": mos_summary,
            "tts": cap.tts_meta,
            "frame_count": len(frame_paths),
            "return_home_after_pull": cap.home_after_pull,
            "judge_async": bool(cfg.run.judge_async),
        }
        _write_report(report_path, case, payload)
        (cap.run_dir / "run_meta.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (cap.run_dir / "timeline.json").write_text(
            json.dumps(cap.timeline, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        final_status = (
            "passed" if passed is True else ("failed" if passed is False else "error")
        )
        review = "评判未返回有效结果" if passed is None else ""
        _prog_judge(
            case,
            index=idx,
            judge_status=final_status,
            judge_label=review or "评判完成",
            status=final_status,
            run_dir=cap.run_dir,
            error=review,
        )
        return RunResult(
            case_id=case.case_id,
            name=case.name,
            passed=passed if isinstance(passed, bool) else None,
            run_dir=str(cap.run_dir),
            error=review,
            evaluation_path=str(evaluation.get("evaluation_path") or ""),
            report_path=str(report_path),
            path_labels=case.path_labels,
            started_at=str(cap.timeline.get("device_started_at") or ""),
            finished_at=str(cap.timeline.get("device_finished_at") or ""),
        )
    except Exception as e:
        err = str(e).strip() or type(e).__name__
        print(f"[echo-eval][warn] judge failed case={case.case_id}: {err}", flush=True)
        _prog_judge(
            case,
            index=idx,
            judge_status="error",
            judge_label=f"评判失败: {err[:80]}",
            status="error",
            run_dir=cap.run_dir,
            error=err,
        )
        report_path = cap.run_dir / "report.md"
        payload = {
            "passed": None,
            "input_mode": input_mode,
            "run_dir": str(cap.run_dir),
            "error": err,
            "tts": cap.tts_meta,
        }
        try:
            _write_report(report_path, case, payload)
            (cap.run_dir / "run_meta.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass
        return RunResult(
            case_id=case.case_id,
            name=case.name,
            passed=None,
            run_dir=str(cap.run_dir),
            error=err,
            report_path=str(report_path) if report_path.exists() else "",
            path_labels=case.path_labels,
            started_at=str(cap.timeline.get("device_started_at") or ""),
            finished_at=str(cap.timeline.get("device_finished_at") or ""),
        )


def run_one_case(
    case: EvalCase,
    cfg: AppConfig,
    *,
    judge_backend: JudgeBackend = "auto",
    extract_frames_flag: bool = True,
    case_index: int = 1,
    case_total: int = 1,
    precondition_cache: PreconditionCache | None = None,
    app_cleanup: CaseAppCleanup | None = None,
    wake_audio_cache: _WakeAudioCache | None = None,
) -> RunResult:
    """Synchronous path (device + judge). Used when judge_async is false."""
    cap = capture_one_case(
        case,
        cfg,
        case_index=case_index,
        case_total=case_total,
        extract_frames_flag=extract_frames_flag,
        precondition_cache=precondition_cache,
        judge_backend=judge_backend,
        app_cleanup=app_cleanup,
        wake_audio_cache=wake_audio_cache,
    )
    return judge_one_capture(cap, cfg, judge_backend=judge_backend)


def _mark_wake_failed(
    case: EvalCase,
    *,
    index: int,
    total: int,
    reason: str,
) -> RunResult:
    msg = f"唤醒失败: {reason}" if reason else "唤醒失败"
    print(f"[echo-eval][wake_failed] {case.case_id}: {msg}", flush=True)
    update_case(
        index=index,
        case_id=case.case_id,
        name=case.name,
        status="error",
        device_status="error",
        device_label=(msg[:100] if msg else "唤醒失败"),
        judge_status="skipped",
        judge_label="跳过（唤醒失败）",
        phase="wake_failed",
        phase_label=f"唤醒失败（{index}/{total}）",
        error=msg,
        touch_device_current=True,
    )
    return RunResult(
        case_id=case.case_id,
        name=case.name,
        passed=None,
        run_dir="",
        error=msg,
    )


def _mark_case_skipped(
    case: EvalCase,
    *,
    index: int,
    total: int,
    reason: str,
) -> RunResult:
    print(f"[echo-eval][skip] {case.case_id}: {reason}", flush=True)
    update_case(
        index=index,
        case_id=case.case_id,
        name=case.name,
        status="error",
        device_status="skipped",
        device_label=(reason[:80] if reason else "预置未就绪，已跳过"),
        judge_status="skipped",
        judge_label="跳过",
        phase="skipped",
        phase_label=f"跳过（{index}/{total}）",
        error=reason,
        touch_device_current=True,
    )
    return RunResult(
        case_id=case.case_id,
        name=case.name,
        passed=None,
        run_dir="",
        error=reason,
    )


def run_excel(
    excel_path: Path | str,
    *,
    config_path: Path | str | None = None,
    case_id: str | list[str] | None = None,
    judge_backend: JudgeBackend = "auto",
    fail_fast: bool = False,
    extract_frames_flag: bool = True,
) -> BatchSummary:
    cfg = load_config(config_path) if config_path else load_config()
    print(
        f"[echo-eval] run_excel return_home_after_case={cfg.run.return_home_after_case} "
        f"input_mode={'text' if cfg.run.use_text_interface else 'voice'} "
        f"return_home_wait_sec={cfg.run.return_home_wait_sec} "
        f"judge_async={cfg.run.judge_async} judge_parallel={cfg.run.judge_parallel} "
        f"precondition.enabled={cfg.precondition.enabled} "
        f"verify_after_replay={cfg.precondition.verify_after_replay} "
        f"serial={cfg.adb.resolved_serial}",
        flush=True,
    )
    cases = load_cases(
        excel_path,
        case_id=case_id,
        default_wait_sec=float(cfg.run.step_wait_sec),
    )
    if not cases:
        raise ValueError(f"未解析到任何用例: {excel_path}")
    multi = sum(1 for c in cases if getattr(c, "round_count", 1) > 1)
    print(
        f"[echo-eval] loaded {len(cases)} case(s) from {excel_path} "
        f"(same-ID rows merged; multi-round={multi})",
        flush=True,
    )

    pre_cache = PreconditionCache(cfg.precondition.resolved_cache_dir())
    skip_ids: set[str] = set()
    skip_reasons: dict[str, str] = {}
    if cfg.precondition.enabled and cfg.precondition.coverage_check:
        report = build_coverage_report(
            cases, cfg=cfg.precondition, cache=pre_cache
        )
        print_coverage_report(
            report, cache_path=str(pre_cache.path.resolve())
        )
        skip_ids = report.skip_case_ids
        skip_reasons = {
            c.case_id: c.skip_reason for c in report.cases if c.skip
        }

    init_progress(
        [
            (
                c.case_id,
                (
                    f"{c.name}（{c.round_count}轮）"
                    if getattr(c, "round_count", 1) > 1
                    else c.name
                ),
            )
            for c in cases
        ],
        path_labels_by_id={case.case_id: case.path_labels for case in cases},
    )
    summary = BatchSummary(
        excel=str(Path(excel_path).resolve()),
        started_at=beijing_iso(),
    )
    total = len(cases)
    async_mode = bool(cfg.run.judge_async)
    workers = max(1, int(cfg.run.judge_parallel))
    app_cleanup = CaseAppCleanup()
    wake_audio_cache = _WakeAudioCache()

    if not async_mode:
        for idx, case in enumerate(cases, 1):
            wait_if_paused()
            if case.case_id in skip_ids:
                reason = skip_reasons.get(
                    case.case_id, f"预置条件未就绪，跳过用例 {case.case_id}"
                )
                summary.results.append(
                    _mark_case_skipped(case, index=idx, total=total, reason=reason)
                )
                continue
            try:
                result = run_one_case(
                    case,
                    cfg,
                    judge_backend=judge_backend,
                    extract_frames_flag=extract_frames_flag,
                    case_index=idx,
                    case_total=total,
                    precondition_cache=pre_cache,
                    app_cleanup=app_cleanup,
                    wake_audio_cache=wake_audio_cache,
                )
            except PreconditionSkip as e:
                result = _mark_case_skipped(
                    case, index=idx, total=total, reason=str(e)
                )
            except WakeFailed as e:
                result = _mark_wake_failed(
                    case, index=idx, total=total, reason=str(e)
                )
                _return_to_system_home(
                    cfg, case_id=case.case_id, phase="after_wake_failed", wait=True
                )
            except Exception as e:
                err = str(e).strip() or type(e).__name__
                print(
                    f"[echo-eval] device error case={case.case_id} ({idx}/{total}): {err}",
                    flush=True,
                )
                result = RunResult(
                    case_id=case.case_id,
                    name=case.name,
                    passed=None,
                    run_dir="",
                    error=err,
                )
                short = err if len(err) <= 120 else err[:117] + "…"
                update_case(
                    index=idx,
                    case_id=case.case_id,
                    name=case.name,
                    status="error",
                    device_status="error",
                    device_label=f"设备执行失败：{short}",
                    judge_status="skipped",
                    judge_label="跳过",
                    phase="error",
                    phase_label=f"错误（{idx}/{total}）",
                    error=err,
                    touch_device_current=True,
                )
                _return_to_system_home(
                    cfg, case_id=case.case_id, phase="after_error", wait=True
                )
            summary.results.append(result)
            if fail_fast and result.error:
                break
        finish_batch()
    else:
        # Device serial + background judge pool (TestApp-style).
        futures = []
        results_by_index: dict[int, RunResult] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for idx, case in enumerate(cases, 1):
                wait_if_paused()
                if case.case_id in skip_ids:
                    reason = skip_reasons.get(
                        case.case_id, f"预置条件未就绪，跳过用例 {case.case_id}"
                    )
                    results_by_index[idx] = _mark_case_skipped(
                        case, index=idx, total=total, reason=reason
                    )
                    continue
                try:
                    cap = capture_one_case(
                        case,
                        cfg,
                        case_index=idx,
                        case_total=total,
                        extract_frames_flag=extract_frames_flag,
                        precondition_cache=pre_cache,
                        judge_backend=judge_backend,
                        app_cleanup=app_cleanup,
                        wake_audio_cache=wake_audio_cache,
                    )
                    fut = pool.submit(
                        judge_one_capture,
                        cap,
                        cfg,
                        judge_backend=judge_backend,
                    )
                    futures.append((idx, case, fut))
                    print(
                        f"[echo-eval] queued judge case={case.case_id} "
                        f"({idx}/{total}) workers={workers}",
                        flush=True,
                    )
                except PreconditionSkip as e:
                    results_by_index[idx] = _mark_case_skipped(
                        case, index=idx, total=total, reason=str(e)
                    )
                except WakeFailed as e:
                    results_by_index[idx] = _mark_wake_failed(
                        case, index=idx, total=total, reason=str(e)
                    )
                    _return_to_system_home(
                        cfg, case_id=case.case_id, phase="after_wake_failed", wait=True
                    )
                except Exception as e:
                    err = str(e).strip() or type(e).__name__
                    print(f"[echo-eval] device error case={case.case_id} ({idx}/{total}): {err}", flush=True)
                    result = RunResult(
                        case_id=case.case_id,
                        name=case.name,
                        passed=None,
                        run_dir="",
                        error=err,
                    )
                    results_by_index[idx] = result
                    update_case(
                        index=idx,
                        case_id=case.case_id,
                        name=case.name,
                        status="error",
                        device_status="error",
                        device_label="设备执行失败",
                        judge_status="skipped",
                        judge_label="跳过",
                        phase="error",
                        phase_label=f"设备错误（{idx}/{total}）",
                        error=err,
                        touch_device_current=True,
                    )
                    _return_to_system_home(
                        cfg, case_id=case.case_id, phase="after_error", wait=True
                    )
                    # B1: device fail_fast only stops further device runs;
                    # already-queued judges still finish.
                    if fail_fast:
                        print(
                            f"[echo-eval] fail_fast: stop further device cases "
                            f"after {case.case_id}",
                            flush=True,
                        )
                        break

            set_batch_phase(
                phase="judging",
                phase_label=f"设备侧已结束，等待评判完成（并行={workers}）",
            )
            for idx, case, fut in futures:
                try:
                    results_by_index[idx] = fut.result()
                except Exception as e:
                    err = str(e).strip() or type(e).__name__
                    print(f"[echo-eval] judge error case={case.case_id}: {err}", flush=True)
                    results_by_index[idx] = RunResult(
                        case_id=case.case_id,
                        name=case.name,
                        passed=None,
                        run_dir="",
                        error=err,
                    )
                    _prog_judge(
                        case,
                        index=idx,
                        judge_status="error",
                        judge_label=err[:80],
                        status="error",
                        error=err,
                    )

        for idx in sorted(results_by_index):
            summary.results.append(results_by_index[idx])
        finish_batch()

    summary.finished_at = beijing_iso()
    out_dir = cfg.capture.local_root() / f"batch_{_run_id()}"
    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / "summary.json"
    summary.summary_path = str(summary_path)
    summary_path.write_text(
        json.dumps(
            {
                "excel": summary.excel,
                "started_at": summary.started_at,
                "finished_at": summary.finished_at,
                "passed": summary.passed_count,
                "failed": summary.failed_count,
                "errors": summary.error_count,
                "judge_async": async_mode,
                "judge_parallel": workers if async_mode else 1,
                "precondition": {
                    "enabled": cfg.precondition.enabled,
                    "coverage_check": cfg.precondition.coverage_check,
                    "verify_after_replay": cfg.precondition.verify_after_replay,
                    "skipped_case_ids": sorted(skip_ids),
                },
                "results": [asdict(r) for r in summary.results],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return summary
