"""Measure seconds-control speech tails from device ASR terminal events."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import unquote_plus

from echo_eval.device.secperf import _EPOCH, _FIELD, _normalize, _read_time
from echo_eval.time_display import beijing_iso


_VOICE_TIMING_TAG = re.compile(r"\bAISF_VOICE_(?:TIMING|TIMEING)\s*:\s*(\{.*)")


def _voice_timing_event(line: str) -> dict[str, Any]:
    if match := _VOICE_TIMING_TAG.search(line):
        try:
            payload, _ = json.JSONDecoder().raw_decode(match[1])
        except ValueError:
            return {}
        if isinstance(payload, dict):
            return payload
    return {}


@dataclass(frozen=True)
class AsrRecord:
    identity: tuple[str, ...]
    at: datetime
    source: str
    is_final: bool
    text: str = ""
    revision: str = ""
    text_id: str = ""
    part: int = 1
    parts: int = 1
    request_id: str = ""
    trace: str = ""
    text_length: int | None = None


def _identifier(value: Any) -> str:
    return "" if value is None or value == "-" else str(value).strip()


def _device_timestamp(value: Any, fallback: Any) -> datetime | None:
    if isinstance(value, int) or (isinstance(value, str) and value.isdecimal()):
        try:
            return _EPOCH + timedelta(milliseconds=int(value))
        except (ValueError, OverflowError):
            pass
    return _read_time(fallback) if isinstance(fallback, str) else None


def _read_event(line: str, source: str) -> AsrRecord | None:
    trace = ""
    text_length = None
    if source == "secperf":
        fields = dict(_FIELD.findall(line))
        if fields.get("stage") != "ASR":
            return None
        event = fields.get("event")
        is_final = event == "FINAL" or (event == "ENTRY" and fields.get("isFinal") == "true")
        if not is_final and event not in ("START", "FIRST_TEXT"):
            return None
        at = _device_timestamp(fields.get("epochMs"), fields.get("ts"))
        request = _identifier(fields.get("requestId"))
        turn = _identifier(fields.get("turn") or fields.get("utteranceId"))
        trace = _identifier(fields.get("trace"))
        scope = _identifier(fields.get("sessionId"))
        text = unquote_plus(fields.get("text", ""))
        length = fields.get("textLen", "")
        if length.isdecimal() and int(length) > 0:
            text_length = int(length)
        if request.startswith("adb-asr-") or fields.get("source", "").upper() in ("TEXT", "ADB", "ADB_TEXT"):
            return None
        # SecPerf can keep one trace across several follow-up turns.
        identity = (source, trace, turn) if trace else (source, request, scope, turn) if request and turn else ()
    else:
        fields = _voice_timing_event(line)
        event = fields.get("event")
        is_final = event == "ASR_FINAL"
        if not is_final and event not in ("ASR_START", "ASR_FIRST_TEXT"):
            return None
        at = _device_timestamp(fields.get("observed_at_ms"), fields.get("time"))
        request = _identifier(fields.get("request_id"))
        turn = _identifier(fields.get("turn") or fields.get("utterance"))
        scope = _identifier(fields.get("session_id"))
        generation = _identifier(fields.get("generation"))
        run = _identifier(fields.get("run"))
        if request.startswith("adb-asr-") or not ((request or (run and generation)) and turn):
            return None
        identity = (source, run, request, generation, scope, turn)
        text = fields.get("text") or ""

    if not identity or at is None:
        return None
    if any(fields.get(flag) not in (None, False, "", "false", "0", "-")
           for flag in ("suppressed", "gap", "interrupted", "afterAudioClosed")):
        return None
    if is_final and fields.get("complete") in (False, "false"):
        return None
    if not isinstance(text, str):
        return None
    if text.strip() == "-":
        text = ""
    try:
        part, parts = int(fields.get("part", 1)), int(fields.get("parts", 1))
    except (TypeError, ValueError):
        return None
    if not 1 <= part <= parts:
        return None
    if is_final and parts == 1 and not text.strip() and text_length is None:
        return None
    return AsrRecord(
        identity, at, source, is_final, text, _identifier(fields.get("revision")),
        _identifier(fields.get("text_id") or fields.get("textId")), part, parts, request, trace, text_length,
    )


def _latest_final(records: list[AsrRecord]) -> tuple[datetime, str | None, int | None] | None:
    ordered = sorted(records, key=lambda record: record.at)
    latest = ordered[-1]
    if all(record.revision.isdecimal() for record in ordered):
        latest = max(ordered, key=lambda record: (int(record.revision), record.at))
    version = [record for record in ordered
               if (record.revision, record.text_id) == (latest.revision, latest.text_id)]
    # Repeated delivery of an identical finalized revision keeps its original timestamp.
    if not (latest.revision or latest.text_id) and latest.parts == 1:
        version = [record for record in version if record.text == latest.text]
    fragments: dict[int, AsrRecord] = {}
    for record in version:
        prior = fragments.get(record.part)
        if record.parts != latest.parts or (prior is not None and prior.text != record.text):
            return None
        fragments.setdefault(record.part, record)
    if len(fragments) != latest.parts:
        return None
    text = "".join(fragments[index].text for index in range(1, latest.parts + 1)).strip()
    if not text or text == "-":
        # A positive textLen marks a SecPerf final whose transcript was omitted.
        if latest.text_length is not None and latest.parts == 1 and len({(record.at, record.text_length) for record in version}) == 1:
            return latest.at, None, latest.text_length
        return None
    return max(record.at for record in fragments.values()), text, latest.text_length


def summarize_asr_tail(
    steps: list[dict[str, Any]], secperf: str, voice_log: str, *,
    window_sec: float, log_errors: list[str],
) -> dict[str, Any]:
    """Associate ASR results by device identity and playback window."""
    starts: dict[tuple[str, ...], datetime] = {}
    finals: list[AsrRecord] = []
    for source, raw in (("secperf", secperf), ("voice_logcat", voice_log)):
        for line in raw.splitlines():
            record = _read_event(line, source)
            if record is None:
                continue
            if record.is_final:
                finals.append(record)
            else:
                starts[record.identity] = min(starts.get(record.identity, record.at), record.at)

    inputs = [_read_time(step.get("play_started_at")) for step in steps]
    used: set[tuple[str, ...]] = set()
    rows = []
    values = []
    for index, (step, playback_start) in enumerate(zip(steps, inputs)):
        start = _read_time(step.get("play_ended_at"))
        row = {
            "index": step["index"], "text": step["text"],
            "start_at": beijing_iso(start) if start is not None else None,
            "end_at": None, "asr_text": None, "latency_ms": None, "status": "invalid_clock",
        }
        rows.append(row)
        if playback_start is None or start is None or start < playback_start:
            continue
        observed = start + timedelta(seconds=max(window_sec, float(step.get("wait_sec") or 0)))
        next_input = next((stamp for stamp in inputs[index + 1:] if stamp is not None), None)
        if next_input is not None:
            observed = min(observed, next_input - timedelta(microseconds=1))
        control = step.get("latency") or {}
        trace = _identifier(control.get("trace"))
        request = _identifier(control.get("device_request_id"))
        by_source: dict[str, dict[tuple[str, ...], list[AsrRecord]]] = defaultdict(lambda: defaultdict(list))
        for record in finals:
            if record.identity in used or not playback_start <= record.at <= observed:
                continue
            if starts.get(record.identity, record.at) < playback_start:
                continue
            if trace and record.trace and record.trace != trace:
                continue
            by_source[record.source][record.identity].append(record)
        # A final from the seconds-control log takes precedence over the shared voice stream.
        candidates = by_source.get("secperf") or by_source.get("voice_logcat") or {}
        if request:
            linked = {identity: records for identity, records in candidates.items()
                      if any(record.request_id == request for record in records)}
            candidates = linked or candidates
        row["status"] = "no_final"
        if len(candidates) > 1:
            row["status"] = "ambiguous"
            used.update(candidates)
            continue
        if not candidates:
            if len(log_errors) == 2:
                row["status"] = "log_unavailable"
            continue

        identity, records = next(iter(candidates.items()))
        used.add(identity)
        matched = _latest_final(records)
        if matched is None:
            continue
        end, text, text_length = matched
        elapsed = round((end - start).total_seconds() * 1000, 3)
        row.update(
            end_at=beijing_iso(end), asr_text=text, latency_ms=elapsed,
            status="final_before_start" if elapsed < 0 else "measured", source=records[0].source,
            text_differs=_normalize(text) != _normalize(step["text"]) if text is not None else None,
        )
        if text_length is not None:
            row["asr_text_length"] = text_length
        values.append(elapsed)

    summary = {"utterances": rows, "measured": len(values),
               "mean_ms": round(sum(values) / len(values), 3) if values else None}
    if log_errors:
        summary["log_errors"] = log_errors
    return summary


def apply_voice_control_latency(steps: list[dict[str, Any]], summary: dict[str, Any]) -> None:
    """Use the same accepted ASR final for both ASR tail and device control timing."""
    summary["device_control_start_event"] = "asr_final"
    for step, row, tail in zip(steps, summary["utterances"], summary["asr_tail"]["utterances"], strict=True):
        start = _read_time(tail["end_at"])
        end = _read_time(row["action_ended_at"])
        measurement: dict[str, Any] = {
            "device_control_start_event": "asr_final",
            "device_control_started_at": tail["end_at"],
        }
        if summary["enabled"] and start is not None and end is not None:
            elapsed = round((end - start).total_seconds() * 1000, 3)
            measurement.update(device_control_ms=elapsed,
                               device_control_status="action_before_start" if elapsed < 0 else "measured")
        row.update(measurement)
        step["latency"].update(measurement)
