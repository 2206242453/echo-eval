"""Collect the primary logcat timing records and recover missing points from disk."""
from __future__ import annotations

from typing import Any

from echo_eval.device.adb import AdbClient, AdbError
from echo_eval.device.secperf import SECPERF_LOGCAT_TAG, merge_secperf_logs, summarize_secperf
from echo_eval.device.secperf_sdk import TEXT_TIMING_LOGCAT_TAG, attach_sdk_timing
from echo_eval.runner.secperf_asr import summarize_voice_secperf


def _missing_timing(
    row: dict[str, Any], asr: dict[str, Any], *, text_mode: bool, enabled: bool,
) -> bool:
    if row["status"] == "invalid_clock" and (text_mode or asr.get("status") == "invalid_clock"):
        return False
    if not row["action_started_at"] or not row["actual_path"]:
        return True
    if text_mode and not row.get("intent_started_at"):
        return True
    if not text_mode and not asr.get("end_at"):
        return True
    cloud = row.get("cloud") or {}
    return enabled and row["actual_path"] == "slow" and cloud.get("wss_output_status") != "measured"


def collect_case_timing(
    adb: AdbClient, steps: list[dict[str, Any]], voice_log: str, *, text_mode: bool,
    enabled: bool, window_sec: float, voice_error: str = "",
    streamed_logcat: str = "", stream_error: str = "",
) -> tuple[dict[str, Any], str, list[str]]:
    logcat, logcat_error = streamed_logcat, ""
    sdk_only = TEXT_TIMING_LOGCAT_TAG.search(logcat) and not SECPERF_LOGCAT_TAG.search(logcat)
    if steps and (not logcat or stream_error or sdk_only):
        try:
            retained = adb.read_secperf_logcat()
            logcat = merge_secperf_logs(logcat, retained) if logcat else retained
        except (AdbError, OSError) as exc:
            logcat_error = f"logcat SecPerf：{exc}"

    def summarize(raw: str, file_log: str = "", read_error: str = "") -> dict[str, Any]:
        if text_mode:
            return summarize_secperf(
                raw, steps, text_mode=True, enabled=enabled, window_sec=window_sec,
                read_error=read_error, control_metrics=True,
            )
        return summarize_voice_secperf(
            steps, file_log, voice_log, enabled=enabled, window_sec=window_sec,
            secperf_error=read_error, voice_error=voice_error, secperf_logcat=logcat,
        )

    primary = summarize(logcat, read_error=logcat_error if not logcat else "")
    primary_asr = primary.get("asr_tail", {}).get("utterances", [{} for _ in steps])
    missing = [
        _missing_timing(row, asr, text_mode=text_mode, enabled=enabled)
        for row, asr in zip(primary["utterances"], primary_asr, strict=True)
    ]
    raw, file_error = logcat, ""
    summary = primary
    if any(missing):
        try:
            file_log = adb.read_secperf_log()
        except (AdbError, OSError) as exc:
            file_error = f"SecPerf 文件：{exc}"
        else:
            if file_log.strip():
                raw = merge_secperf_logs(logcat, file_log) if logcat else file_log
                summary = summarize(raw, file_log)
                recovered_asr = summary.get("asr_tail", {}).get("utterances")
                for i, (row, needs_fallback) in enumerate(zip(primary["utterances"], missing, strict=True)):
                    recovered = summary["utterances"][i]
                    conflicts = any(
                        row.get(field) is not None and row[field] != recovered.get(field)
                        for field in ("intent_started_at", "action_started_at", "action")
                    )
                    if not needs_fallback or conflicts:
                        # A fallback fills gaps while keeping verified logcat points.
                        missing[i] = False
                        summary["utterances"][i] = row
                        if recovered_asr is not None:
                            recovered_asr[i] = primary_asr[i]
                measured = [row["latency_sec"] for row in summary["utterances"] if row["status"] == "measured"]
                summary.update(measured=len(measured),
                               mean_sec=round(sum(measured) / len(measured), 6) if measured else None,
                               no_action=sum(row["status"] == "no_action" for row in summary["utterances"]))
                if recovered_asr is not None:
                    tails = [row["latency_ms"] for row in recovered_asr if row["latency_ms"] is not None]
                    summary["asr_tail"].update(measured=len(tails),
                                               mean_ms=round(sum(tails) / len(tails), 3) if tails else None)

    summary["log_source"] = (
        ("logcat+secperf_file" if logcat.strip() else "secperf_file") if summary is not primary
        else "logcat" if logcat.strip() else None
    )
    if enabled:
        attach_sdk_timing(summary["utterances"], logcat)
    for step, row, needs_fallback in zip(steps, summary["utterances"], missing, strict=True):
        row["log_source"] = summary["log_source"] if needs_fallback else "logcat"
        step["latency"] = {key: value for key, value in row.items() if key not in ("index", "text")}
    errors = [message for message in (stream_error, logcat_error, voice_error, file_error) if message]
    return summary, raw, errors
