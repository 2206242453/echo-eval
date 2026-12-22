"""Save original device evidence for individual SecPerf utterances."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Any

from echo_eval.device.secperf import _FIELD, _read_time
from echo_eval.runner.secperf_asr import _device_timestamp
from echo_eval.runner.voice_capture import timing_event


def write_utterance_logs(
    directory: Path, steps: list[dict[str, Any]], summary: dict[str, Any],
    secperf: str, voice_log: str, *, text_mode: bool, window_sec: float, read_errors: list[str],
) -> None:
    if not steps:
        return
    entries = []
    for line in secperf.splitlines():
        fields = dict(_FIELD.findall(line))
        if at := _device_timestamp(fields.get("epochMs"), fields.get("ts")):
            entries.append((at, line, fields))
    voice = []
    for line in voice_log.splitlines():
        if (event := timing_event(line)) and (at := _device_timestamp(event.get("observed_at_ms"), event.get("time"))):
            voice.append((at, line))
    entries.sort(key=lambda entry: entry[0])
    voice.sort(key=lambda entry: entry[0])
    times = [entry[0] for entry in entries]
    voice_times = [entry[0] for entry in voice]
    start_key = "broadcast_started_at" if text_mode else "play_started_at"
    end_key = "broadcast_returned_at" if text_mode else "play_ended_at"
    starts = [_read_time(step.get(start_key)) for step in steps]
    identities = defaultdict(set)
    for i, row in enumerate(summary["utterances"]):
        for field, value in (("trace", row.get("trace")),
                             ("clientSessionId", (row.get("cloud") or {}).get("client_session_id"))):
            if value:
                identities[field, value].add(i)
        # Split-trace firmware leaves CONTROL/ACTION untagged. The plan
        # correlation already selected the exact lines for this turn.
        if row.get("turn"):
            for line in (row.get("cloud") or {}).get("raw_log_lines", ()):
                identities["line", line].add(i)
    owners = {key: next(iter(indices)) for key, indices in identities.items() if len(indices) == 1}
    folder = directory / "utterance_logs"
    folder.mkdir(exist_ok=True)
    for i, (step, result, start) in enumerate(zip(steps, summary["utterances"], starts, strict=True)):
        lines = [f"第 {step['index']} 句  {step['text']}", f"采集结果  {result['status']}"]
        if result.get("log_source"):
            lines.append(f"秒控日志来源  {result['log_source']}")
        lines.extend(f"采集提示  {error}" for error in read_errors if error)
        if start is not None:
            sent = _read_time(step.get(end_key)) or start
            deadline = sent + timedelta(seconds=max(window_sec, float(step.get("wait_sec") or 0)))
            next_start = next((at for at in starts[i + 1:] if at is not None), None)
            first = bisect_left(times, start)
            last = bisect_right(times, deadline)
            voice_last = bisect_right(voice_times, deadline)
            if next_start is not None:
                last = max(first, min(last, bisect_left(times, next_start)))
                voice_last = min(voice_last, bisect_left(voice_times, next_start))
            matched = [line for _, line, fields in entries[first:last]
                       if owners.get(("line", line), i) == i
                       and all(owners.get((key, fields.get(key)), i) == i for key in ("trace", "clientSessionId"))]
            # Preserve proven replies or traced actions even after the next utterance began.
            cloud = result.get("cloud") or {}
            session = cloud.get("client_session_id")
            trace = result.get("trace")
            last_action_event = (_read_time(result.get("action_ended_at"))
                                 or _read_time(result.get("action_started_at")))
            trace_last = max(deadline, last_action_event) if trace and last_action_event else deadline
            matched.extend(line for at, line, fields in entries[last:bisect_right(times, trace_last)] if (
                owners.get(("line", line)) == i
                or (trace and last_action_event and at <= last_action_event and fields.get("trace") == trace)
                or (session and owners.get(("clientSessionId", session)) == i
                    and at <= deadline and fields.get("clientSessionId") == session
                    and fields.get("stage") == "CLOUD" and fields.get("event") == "RX_RECEIVED")
            ))
            voice_lines = [line for _, line in voice[bisect_left(voice_times, start):voice_last]]
            lines.extend(["", "[SecPerf]", *(matched or ["未采集到此时间窗口的 SecPerf 日志。"])])
            if not text_mode:
                lines.extend(["", "[AISF_VOICE_TIMING]", *(voice_lines or ["未采集到此时间窗口的语音日志。"])])
            if sdk_lines := cloud.get("sdk_raw_log_lines"):
                lines.extend(["", "[AISF_TEXT_TIMING]", *sdk_lines])
        else:
            lines.append("缺少语料开始时间，无法定位设备日志窗口。")
        (folder / f"step-{step['index']}.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
