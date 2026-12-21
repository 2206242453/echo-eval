"""Observe the assistant's in-session follow-up window separately from wake readiness."""
import csv
import re
import time
from datetime import datetime, timedelta

from echo_eval.judge.dialogue_wer import late_asr_note
from echo_eval.runner.voice_state import HEADER, WakeMonitor, state_event
from echo_eval.runner.voice_capture import timing_event


def playback_signal(tag, fields):
    if tag == "VoicePlayback":
        return fields.get("status")
    if (tag == "AISF_OUTPUT" and fields.get("stage") == "host_finish_requested"
            and fields.get("bindingMatches") == "true" and fields.get("playbackOpen") == "true"
            and fields.get("cycleReported") == "false" and fields.get("endOfPlayback") == "false"):
        return "MEDIA_END"


class DialogueMonitor(WakeMonitor):
    tags = ("VoiceCore:V", "AISF_INTERACTION:V", "VoicePlayback:V", "AISF_OUTPUT:V", *WakeMonitor.tags)

    @staticmethod
    def parse_event(line):
        header = HEADER.match(line)
        if header and header[3] in ("VoicePlayback", "AISF_OUTPUT"):
            fields = dict(item.split("=", 1) for item in header[4].split() if "=" in item)
            signal = playback_signal(header[3], fields)
            if signal and fields.get("generation"):
                return dict(event="playback_signal", device_pid=int(header[2]), log_time=header[1],
                            generation=fields["generation"], signal=signal)
        if header and header[3] == "AISF_INTERACTION":
            fields = dict(item.split("=", 1) for item in header[4].split() if "=" in item)
            if fields.get("stage") in ("interaction", "stop_requested") and fields.get("generation"):
                return dict(event="interaction", device_pid=int(header[2]), log_time=header[1], fields=fields)
        if header and header[3] == "VoiceCore":
            snap = re.match(r"snapshot lifecycle=(\w+) phase=(\w+)", header[4])
            if snap:
                return dict(event="phase_snapshot", device_pid=int(header[2]), log_time=header[1],
                            state=snap[1], phase=snap[2])
            match = re.search(r"presentation state=(\w+) phase=(\w+)", header[4])
            if match:
                return dict(event="presentation", device_pid=int(header[2]), log_time=header[1],
                            state=match[1], phase=match[2])
        return state_event(line) or timing_event(line)


def logcat_wall_ms(clock, question_ms, timezone):
    """Resolve Android's yearless threadtime on the device's own clock."""
    day = datetime.fromtimestamp(question_ms / 1000, timezone)
    stamp = datetime.strptime(f"{day.year}-{clock}", "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone)
    if stamp - day > timedelta(days=180):
        stamp = stamp.replace(year=day.year - 1)
    elif day - stamp > timedelta(days=180):
        stamp = stamp.replace(year=day.year + 1)
    return round(stamp.timestamp() * 1000)


def follow_status(events, pid, first):
    active = first
    ready = False
    for e in events:
        if e.get("device_pid") != pid:
            continue
        name = e["event"]
        if name in ("round_finished", "wake_attempt", "WAKE_ACCEPTED", "WAKE_DETECTED"):
            return "会话已结束或切换"
        if name == "service_state" and e["state"] != "ROUND":
            return "会话已结束或切换"
        if name == "presentation":
            if e["phase"] == "IDLE":
                return "会话已结束或切换"
            if e["phase"] != "FOLLOW_UP":
                active = True
            ready = active and e["phase"] == "FOLLOW_UP" and e["state"] == "LISTENING"
    return "可追问" if ready else "等待追问窗口"


def wait_followup(monitor, status, timeout):
    deadline = time.monotonic() + timeout
    while True:
        with monitor.condition:
            monitor.check_live()
        if time.monotonic() >= deadline:
            return "等待追问窗口"
        current = status()
        remaining = deadline - time.monotonic()
        if current != "等待追问窗口" or remaining <= 0:
            return current
        with monitor.condition:
            monitor.condition.wait(min(1.0, remaining))


def utterance_key(e):
    turn = e.get("request_turn") or e.get("turn")
    if turn and e.get("session_id"):
        return (e["session_id"], "turn", turn)
    if e.get("session_id") and e.get("utterance") is not None:
        return (e["session_id"], e["utterance"])


def drained_tracks(dump, pid):
    """Frame positions of current, empty assistant output tracks on this S50 build."""
    return output_tracks(dump, pid, require_empty=True)


def output_tracks(dump, pid, *, require_empty=False):
    """Track positions for this process, including queued audio when measuring progress."""
    tracks = {}
    for line in dump.splitlines():
        row = re.match(r"^\s*(?:F\d+\s+[A-Za-z]\s+)?(\d+)\s+(?:yes|no)\s+(\d+)\s+(\d+)\s+\d+\s+\w+"
                       r"\s+0x\w+\s+\w+\s+\w+\s+\d+\s+\w+\s+(\w+)\s+", line)
        if not row or int(row[2]) != pid or row[4].lower() != "10":
            continue
        counts = re.search(r"\s([\dA-Fa-f]{8})\s+\d+\s+(\d+)\s+[A-Za-z-]\s+\d+\s+\d+\s+", line)
        if not counts or (require_empty and int(counts[2])):
            return None
        tracks[(row[1], row[3])] = counts[1]
    return tracks or None


def write_turns(batch, cases, records):
    from echo_eval.judge.dialogue_links import METRIC_COLUMNS, metric_values
    with (batch / "turn_results.csv").open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(["用例ID", "轮次", "参考问句", "正文已播放", "结果", "关联正文播报", "证据目录", "执行状态", "说明", "ASR原文", "整句匹配", "WER", "上行首包至ASR首文本(ms)", "ASR终稿至TTS首输出(ms)", "问句播完至回复判定(s)", "问句播完至追问判定(s)", "录音结束原因", "判定时连续无进展(s)", "末次进展", "ASR归属", "原窗口结果", "问句-ASR-TTS匹配", "首播匹配依据", *METRIC_COLUMNS])
        for i, case in enumerate(cases, 1):
            record = records[i-1] if i <= len(records) else {}
            results = record.get("rounds", [record] if record else [])
            for j, row in enumerate(case.rounds):
                r = results[j] if j < len(results) else {}
                played = bool(r.get("question_playback_completed"))
                if r.get("outcome") == "reply_output_logged":
                    status = "已完成"
                elif played:
                    status = "已播放但结果未确认"
                elif r.get("question_playback_started"):
                    status = "已开始播放，未确认播完"
                else:
                    status = "未播放"
                diagnostic = late_asr_note(results[j-1], r) if j and r and not r.get("attribution") else ""
                decision = r.get("asr_ownership") or {}
                reason = "；".join(filter(None, (r.get("error") or r.get("note"), decision.get("basis") or r.get("wer_note"), decision.get("wer_error"), diagnostic)))
                if not r:
                    reason = record.get("error") or record.get("note") or ""
                out.writerow([case.case_id, row.turn, row.input_text, bool(r.get("question_playback_completed")),
                              r.get("outcome", "未执行"), r.get("tts_first_output", ""),
                              (f"{i}/turn-{row.turn}" if len(case.rounds) > 1 else str(i)) if r else "", status, reason,
                              decision.get("text") if decision else r.get("asr_text"),
                              decision.get("sentence_match") if decision else r.get("sentence_match"),
                              decision.get("wer") if decision else r.get("wer"), r.get("asr_log_latency_ms"),
                              r.get("tts_log_latency_ms"), r.get("reply_wait_seconds"), r.get("followup_decision_seconds"),
                              r.get("recording_end_reason"), r.get("idle_at_decision_seconds"), r.get("last_progress_source"),
                              (r.get("attribution") or {}).get("status",""), (r.get("window_result") or {}).get("outcome",""), r.get("match_status"),
                              ((r.get("attribution") or {}).get("outputs") or [{}])[0].get("basis"), *metric_values(r)])
