"""Correlate S50 SecPerf events with the utterances dispatched by a test case."""
from __future__ import annotations

import json
import math
import re
import unicodedata
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote_plus

from echo_eval.device.secperf_cloud import (
    SecPerfEvent, attach_raw_logs, cloud_turn_marker, control_paths, plan_log_events, summarize_cloud,
)
from echo_eval.device.secperf_turns import LOCAL_PLANS as _LOCAL_PLANS, TurnScope, is_traced_action_start, turn_scopes
from echo_eval.time_display import beijing_iso


_FIELD = re.compile(r'(?:^|\s)([A-Za-z]\w*)=(\[[^\]]*\]|"(?:[^"\\]|\\.)*"|\S+)')
SECPERF_LOGCAT_TAG = re.compile(r"\bSecPerf\s*:\s*")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ONE_MICROSECOND = timedelta(microseconds=1)
_ACTION_SOURCE_PATHS = {"LOCAL": "fast", "CLOUD": "slow"}


def merge_secperf_logs(logcat: str, file_log: str) -> str:
    """Keep the original logcat line when the device file mirrors its payload."""
    records: dict[str, str] = {}
    for line in (*logcat.splitlines(), *file_log.splitlines()):
        payload = SECPERF_LOGCAT_TAG.split(line, maxsplit=1)[-1].strip()
        if payload:
            records.setdefault(payload, line)
    return "\n".join(records.values())


def has_device_control_latency(row: dict[str, Any]) -> bool:
    """Gate WSS reporting per utterance, including older rows without a status."""
    ms = row.get("device_control_ms")
    return (type(ms) in (int, float) and math.isfinite(ms) and ms >= 0
            and row.get("device_control_status", "measured") == "measured")


def _read_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp.astimezone(timezone.utc) if timestamp.tzinfo is not None else None


def _epoch_ms(time: datetime) -> int:
    return ((time - _EPOCH) // _ONE_MICROSECOND) // 1000


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().strip().rstrip(".。!！?？")
    return re.sub(r"[\s,，、。!！?？]", "", text)


def _log_text(value: str) -> str:
    if value.startswith('"'):
        try:
            text = json.loads(value)
            text.encode("utf-8")
            return text
        except ValueError:
            return ""
    return unquote_plus(value)


@dataclass
class _TargetAction:
    start_event: SecPerfEvent
    name: str
    plan: str
    end_event: SecPerfEvent | None = None
    paths: set[str] = field(default_factory=set)


def _target_actions(events: list[SecPerfEvent]) -> list[_TargetAction]:
    plans: dict[str, str] = {}
    plan_paths: dict[str, set[str]] = {}
    plan_actions: dict[str, list[_TargetAction]] = defaultdict(list)
    pending: dict[str, dict[tuple[str, str], _TargetAction]] = defaultdict(dict)
    actions: list[_TargetAction] = []
    for entry in events:
        fields = entry.fields
        stage, event = fields.get("stage"), fields.get("event")
        thread = fields.get("thread", "")
        if is_traced_action_start(fields):
            path = _ACTION_SOURCE_PATHS.get(fields.get("source", "").upper())
            actions.append(_TargetAction(
                entry, fields["action"], fields.get("plan", ""),
                paths={path} if path else control_paths(fields),
            ))
        elif stage == "CONTROL":
            if event == "START":
                plans[thread] = fields.get("plan", "")
                plan_paths[thread] = control_paths(fields)
                plan_actions.pop(thread, None)
                pending.pop(thread, None)
            elif event == "END":
                for action in plan_actions.pop(thread, ()):
                    if not action.paths:
                        action.paths.update(control_paths(fields))
                plans.pop(thread, None)
                plan_paths.pop(thread, None)
                pending.pop(thread, None)
        elif stage == "ACTION":
            name = fields.get("action", "")
            key = (fields.get("seq", ""), name)
            if event == "START":
                plan = plans.get(thread, "")
                # A locally requested screenshot can be a target action.
                if name and (name != "gui_screenshot" or plan.startswith(_LOCAL_PLANS)):
                    action = _TargetAction(entry, name, plan,
                                           paths=control_paths(fields) or plan_paths.get(thread, set()).copy())
                    pending[thread][key] = action
                    actions.append(action)
                    if thread in plans:
                        plan_actions[thread].append(action)
            elif event == "END":
                action = pending[thread].pop(key, None)
                if action is not None:
                    action.end_event = entry
                    action.paths.update(control_paths(fields))
    return actions


def _input_event(fields: dict[str, str], text_mode: bool) -> str | None:
    stage, event = fields.get("stage"), fields.get("event")
    if (stage, event) not in (("INPUT", "START"), ("ASR", "ENTRY")):
        return None
    source = fields.get("source", "").casefold()
    request = fields.get("requestId", "")
    if source in ("voice", "speech"):
        if request.startswith("adb-asr-") or text_mode:
            return None
    elif source in ("text", "adb", "adb_text"):
        if not text_mode:
            return None
    elif not request or request == "-" or request.startswith("adb-asr-") != text_mode:
        return None
    return f"{stage} {event}"


def _actual_path(action: _TargetAction) -> str | None:
    if is_traced_action_start(action.start_event.fields) and len(action.paths) == 1:
        return next(iter(action.paths))
    if action.plan.startswith("cloud_"):
        return "slow"
    if action.plan.startswith(_LOCAL_PLANS):
        return "fast"
    return next(iter(action.paths)) if len(action.paths) == 1 else None


def _control_measurements(
    row: dict[str, Any], *, ingress: tuple[int, str, str] | None, playback_end: datetime | None,
    text_mode: bool, enabled: bool,
) -> None:
    received_at = _EPOCH + timedelta(milliseconds=ingress[0]) if ingress else None
    device_start = _read_time(row.get("intent_started_at")) if text_mode else None
    action_start = _read_time(row.get("action_started_at"))
    row.update(device_received_at=beijing_iso(received_at) if received_at else None,
               device_received_event=ingress[1] if ingress else None,
               device_request_id=(ingress[2] or None) if ingress else None,
               device_control_ms=None, device_control_status=row["status"])
    if not text_mode:
        row.update(playback_ended_at=beijing_iso(playback_end) if playback_end else None,
                   end_to_end_control_ms=None, end_to_end_control_status=row["status"])
    if enabled and action_start is not None:
        if text_mode:
            if device_start is None:
                row["device_control_status"] = "no_intent_start"
            elif action_start < device_start:
                row["device_control_status"] = "invalid_clock"
            else:
                row.update(device_control_status="measured",
                           device_control_ms=round((action_start - device_start).total_seconds() * 1000, 3))
        else:
            row["device_control_status"] = "no_asr_final"
            if playback_end is None:
                row["end_to_end_control_status"] = "invalid_clock"
            else:
                elapsed = round((action_start - playback_end).total_seconds() * 1000, 3)
                row.update(end_to_end_control_ms=elapsed, end_to_end_control_status=(
                    "action_before_start" if elapsed < 0 else "measured"
                ))
    # Keep the primary result consumed by reports and exports for each mode.
    primary = "device_control" if text_mode else "end_to_end_control"
    value = row[f"{primary}_ms"]
    if text_mode:
        row["start_at"] = row.get("intent_started_at")
    row.update(status=row[f"{primary}_status"], latency_sec=value / 1000 if value is not None else None)


def _is_intent_start(fields: dict[str, str]) -> bool:
    return fields.get("stage") == "INTENT" and fields.get("event") == "START"


def _match_compact_step(
    events: list[SecPerfEvent], intent_deadline: int, text: str, later_events: tuple[SecPerfEvent, ...],
    voice_final: tuple[datetime, int] | None = None, turn_scope: TurnScope | None = None,
    *, wss_window: tuple[SecPerfEvent, ...] = (),
) -> tuple[dict[str, Any], list[_TargetAction], list[SecPerfEvent]]:
    intent_indices = [
        i for i, entry in enumerate(events)
        if entry.epoch_ms < intent_deadline and _is_intent_start(entry.fields)
    ]
    if len(intent_indices) > 1:
        return {"status": "ambiguous_trace"}, [], []
    if not intent_indices:
        if turn_scope:
            input_logs = tuple(entry for entry in events if entry.fields.get("stage") in {"ASR", "TURN"})
            cloud, plan = summarize_cloud(events, traced=True, input_events=input_logs, wss_window=wss_window)
            actions = [
                action for action in _target_actions(events)
                if (is_traced_action_start(action.start_event.fields)
                    and action.start_event.fields["trace"] == turn_scope.turn)
                or (plan and action.plan == plan)
            ]
            if cloud or actions:
                result = {
                    "status": "no_action", "trace": turn_scope.turn, "turn": turn_scope.turn,
                    "match_source": "turn_action" if actions else "turn_feedback",
                    "turn_final_cutoff_ms": turn_scope.final_cutoff_ms,
                }
                if cloud:
                    result["cloud"] = cloud
                return result, actions, events
        return {}, [], []
    intent_index = intent_indices[0]
    intent_entry = events[intent_index]
    intent = intent_entry.fields
    # Android's String.length() counts UTF-16 code units.
    match_source = "intent_window"
    if not (turn_scope and turn_scope.voice) and intent.get("textLen") != str(len(text.encode("utf-16-le")) // 2):
        if voice_final is None:
            return {}, [], []
        final_at, final_length = voice_final
        if intent_entry.epoch_ms < _epoch_ms(final_at) or intent.get("textLen") != str(final_length):
            return {}, [], []
        match_source = "asr_final_window"

    result = {
        "status": "no_action",
        "match_source": match_source,
        "intent_started_at": beijing_iso(_EPOCH + timedelta(milliseconds=intent_entry.epoch_ms)),
    }
    # A later intent can start outside the text broadcast bracket but within
    # this observation window. Its actions must never fill this utterance.
    next_intent = next(
        (i for i in range(intent_index + 1, len(events)) if _is_intent_start(events[i].fields)),
        len(events),
    )
    following = events[intent_index + 1:next_intent]
    control_thread = intent.get("thread")
    intent_end = next(
        (i for i, entry in enumerate(following) if entry.fields.get("thread") == control_thread
         and entry.fields.get("stage") == "INTENT" and entry.fields.get("event") == "END"),
        None,
    )
    input_events = (intent_entry, following[intent_end]) if intent_end is not None else (intent_entry,)
    if turn_scope:
        result.update(trace=turn_scope.turn, turn=turn_scope.turn, match_source="turn_id",
                      turn_final_cutoff_ms=turn_scope.final_cutoff_ms)
        input_events += tuple(e for e in events if e.fields.get("stage") in {"ASR", "TURN", "CLOUD_DISPATCH"}
                              or e.fields.get("event") in {"SESSION_BOUND", "RX_NOTIFY", "PREP_HIDE_START"})
    cloud, cloud_plan = summarize_cloud(
        following, traced=turn_scope is not None, later_replies=(*events[next_intent:], *later_events),
        input_events=input_events, wss_window=wss_window,
    )
    if cloud:
        result["cloud"] = cloud
    traced_actions = _target_actions([
        entry for entry in following if is_traced_action_start(entry.fields)
        and entry.fields["trace"] == turn_scope.turn
    ]) if turn_scope else []
    if intent_end is None:
        return result, traced_actions, events if traced_actions else []
    resolved = following[intent_end].fields
    resolved_actions = {action.strip() for action in resolved.get("actions", "").strip("[]").split(",")}
    actions = _target_actions(following[intent_end + 1:])
    # A single utterance can execute a local command and then use the cloud
    # for its remaining intent. Keep the log order of the accepted actions.
    matched_actions = [
        action for action in actions
        if not is_traced_action_start(action.start_event.fields) and (action.plan == cloud_plan or (
            action.plan.startswith(_LOCAL_PLANS)
            and action.start_event.fields.get("thread") == control_thread
            and resolved.get("matched") == "true" and action.name in resolved_actions
        ))
    ]
    if turn_scope:
        matched_actions.extend(traced_actions)
        matched_actions.sort(key=lambda action: (action.start_event.epoch_ms, action.start_event.line_number))
        retry = turn_scope.phonetic_retry
        if retry and resolved.get("matched") == "false" and not matched_actions:
            local = [a for a in _target_actions(retry) if a.plan.startswith(_LOCAL_PLANS)]
            if len(local) == 1 and local[0].name == retry[-1].fields["action"]:
                return result, local, [*events, *retry]
        return result, matched_actions, events
    return result, matched_actions, [intent_entry, *(entry for entry in following if entry.fields.get("thread") == control_thread)]


def summarize_secperf(
    raw: str,
    steps: list[dict[str, Any]],
    *,
    text_mode: bool,
    enabled: bool,
    window_sec: float,
    read_error: str = "",
    control_metrics: bool = False,
    voice_finals: dict[int, tuple[datetime, int]] | None = None,
) -> dict[str, Any]:
    """Set step latency evidence and return the case summary in Beijing time."""
    before_key = "broadcast_started_at" if text_mode else "play_started_at"
    start_event = ("text_intent_start" if control_metrics else "text_broadcast_start") if text_mode else "voice_playback_end"
    end_event = "action_start"
    inputs = [_read_time(step.get(before_key)) for step in steps]
    floor = _epoch_ms(first) if (first := next((value for value in inputs if value), None)) else 0
    traces: dict[str, list[SecPerfEvent]] = defaultdict(list)
    entries: dict[str, list[tuple[int, str]]] = defaultdict(list)
    ingress_events: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    textless_entries: list[tuple[int, str]] = []
    voice_entries: list[tuple[int, str, str]] = []
    compact_events: list[SecPerfEvent] = []
    turn_events: list[SecPerfEvent] = []
    has_turns = False
    cloud_wss: dict[str, list[SecPerfEvent]] = defaultdict(list)
    for line_number, line in enumerate(raw.splitlines(), start=1):
        fields = dict(_FIELD.findall(line))
        timestamp = fields.get("epochMs", "")
        if timestamp.isdigit():
            epoch_ms = int(timestamp)
        else:
            parsed = _read_time(fields.get("ts"))
            if parsed is None:
                continue
            epoch_ms = _epoch_ms(parsed)
        if epoch_ms < floor:
            continue
        event = SecPerfEvent(epoch_ms, fields, line_number, line)
        trace = fields.get("trace")
        if fields.get("stage") in {"ASR", "TURN", "INTENT", "PHONETIC", "CLOUD", "CLOUD_DISPATCH", "CONTROL", "ACTION", "FEEDBACK"}:
            turn_events.append(event)
            if trace and trace != "-" and (
                _is_intent_start(fields) or cloud_turn_marker(fields) or is_traced_action_start(fields)
            ):
                has_turns = True
        if fields.get("stage") == "CLOUD":
            session = fields.get("clientSessionId")
            if session and session != "-" and fields.get("event") in {"TX_WRITTEN", "RX_RECEIVED"}:
                cloud_wss[session].append(event)
            # Some builds use the ACM session itself as the screenshot trace.
            if trace and trace != "-" and trace == session:
                compact_events.append(event)
        if not trace or trace == "-":
            if fields.get("stage") in {"INTENT", "CONTROL", "ACTION", "CLOUD"}:
                compact_events.append(event)
            continue
        traces[trace].append(event)
        request_id = fields.get("requestId", "")
        input_event = _input_event(fields, text_mode) if control_metrics else None
        legacy_entry = (not control_metrics and fields.get("stage") == "ASR" and fields.get("event") == "ENTRY"
                        and (not request_id or request_id.startswith("adb-asr-") == text_mode))
        if input_event or legacy_entry:
            asr_text = _log_text(fields.get("text", ""))
            key = _normalize(asr_text)
            if input_event:
                ingress_events[trace].append((epoch_ms, input_event, request_id))
            if key not in ("", "-"):
                entries[key].append((epoch_ms, trace))
                if not text_mode:
                    voice_entries.append((epoch_ms, trace, asr_text))
            elif input_event == "INPUT START":
                if text_mode:
                    textless_entries.append((epoch_ms, trace))
                else:
                    voice_entries.append((epoch_ms, trace, ""))

    voice_entries.sort(key=lambda entry: entry[0])
    voice_times = [entry[0] for entry in voice_entries]
    # Gateway WSS events can carry trace="-". Attach only sessions identified
    # by the task assignment or an explicit marker from the associated turn.
    for scope in (compact_events, *traces.values()):
        linked_sessions = {
            session for entry in scope if (session := entry.fields.get("clientSessionId")) not in (None, "", "-")
            and (cloud_turn_marker(entry.fields) or (
                is_traced_action_start(entry.fields) and entry.fields.get("source", "").upper() == "CLOUD"
            ))
        }
        sessions = {entry.fields.get("clientSessionId") for entry in scope
                    if entry.fields.get("stage") == "CLOUD" and entry.fields.get("event") == "TX_WRITTEN"
                    and entry.fields.get("messageType") == "TaskAssignment"} | linked_sessions
        if sessions:
            present = {entry.line_number for entry in scope}
            scope.extend(wss for session in sessions if session for wss in cloud_wss.get(session, ())
                         if wss.line_number not in present
                         and (wss.fields.get("event") == "RX_RECEIVED" or session in linked_sessions))
    compact_events.sort(key=lambda event: event.epoch_ms)
    compact_times = [event.epoch_ms for event in compact_events]
    if has_turns:
        turn_events.sort(key=lambda event: event.epoch_ms)
    turn_times = [event.epoch_ms for event in turn_events] if has_turns else []
    utterances = []
    measured = []
    used_traces = set()
    for i, step in enumerate(steps):
        input_at = inputs[i]
        ingress = None
        if text_mode:
            start = input_at
            # Keep the end of the broadcast as the log-correlation bracket and
            # observation-window origin. Older timelines stored it as the start.
            observation_start = _read_time(step.get("broadcast_returned_at") or step.get("latency_started_at"))
        else:
            start = observation_start = _read_time(step.get("play_ended_at"))
        if control_metrics and observation_start is None:
            observation_start = input_at
        next_input = next((value for value in inputs[i + 1:] if value is not None), None)
        row: dict[str, Any] = {
            "mode": "secperf",
            "status": "no_trace",
            "start_event": start_event,
            "end_event": end_event,
            "start_at": beijing_iso(start) if start else None,
            "action_started_at": None,
            "action_ended_at": None,
            "latency_sec": None,
            "actual_path": None,
        }
        if read_error:
            row.update(status="log_unavailable", error=read_error)
        elif input_at and observation_start and observation_start >= input_at:
            observation_ms = _epoch_ms(observation_start)
            reply_stop_at = observation_ms + int(1000 * max(window_sec, float(step.get("wait_sec") or 0))) + 1
            stop_at = reply_stop_at
            if next_input:
                stop_at = min(stop_at, _epoch_ms(next_input))
            input_ms = _epoch_ms(input_at)
            wss_window = tuple(
                turn_events[bisect_left(turn_times, input_ms):bisect_left(turn_times, stop_at)]
            ) if has_turns else ()
            candidates: dict[str, str | None] = {
                trace: None for epoch_ms, trace in entries[_normalize(step["text"])]
                if input_ms <= epoch_ms < stop_at and trace not in used_traces
            }
            if not candidates and voice_entries:
                first_voice = bisect_left(voice_times, input_ms)
                last_voice = bisect_left(voice_times, stop_at)
                # Text may differ after ASR. Only a unique trace in this utterance's window is usable.
                candidates = {
                    trace: asr_text for _, trace, asr_text in voice_entries[first_voice:last_voice]
                    if trace not in used_traces
                }
            if not candidates and textless_entries:
                candidates = {trace: None for at, trace in textless_entries
                              if input_ms <= at < stop_at and trace not in used_traces}
            actions = []
            log_scope: list[SecPerfEvent] = []
            if len(candidates) == 1:
                trace, window_asr_text = next(iter(candidates.items()))
                used_traces.add(trace)
                eligible = [entry for entry in ingress_events.get(trace, ()) if input_ms <= entry[0] < stop_at]
                if eligible:
                    ingress = min(eligible, key=lambda entry: (entry[1] != "INPUT START", entry[0]))
                # Cloud replies can arrive after the next utterance was sent.
                # The trace, rather than the next input boundary, owns its actions.
                trace_events = sorted(traces[trace], key=lambda event: event.epoch_ms)
                log_scope = trace_events
                actions = _target_actions(trace_events)
                row.update(trace=trace, status="no_action")
                if control_metrics and text_mode:
                    intent = next((event for event in trace_events if input_ms <= event.epoch_ms < stop_at
                                   and _is_intent_start(event.fields)), None)
                    if intent is not None:
                        row["intent_started_at"] = beijing_iso(_EPOCH + timedelta(milliseconds=intent.epoch_ms))
                if window_asr_text is not None:
                    row.update(match_source="asr_window", asr_text=window_asr_text)
                input_events = tuple(
                    event for event in trace_events
                    if event.fields.get("stage") == "INTENT" or (control_metrics and _input_event(event.fields, text_mode)) or (
                        event.fields.get("stage") == "ASR" and event.fields.get("event") == "ENTRY"
                    )
                )
                cloud, _ = summarize_cloud(
                    trace_events, traced=True, input_events=input_events, wss_window=wss_window,
                )
                if cloud:
                    row["cloud"] = cloud
            elif candidates:
                row["status"] = "ambiguous_trace"
            elif compact_events or has_turns:
                first = bisect_left(compact_times, input_ms)
                last = bisect_left(compact_times, stop_at)
                reply_stop = bisect_left(compact_times, reply_stop_at)
                bracket_end = observation_ms + 1 if text_mode else stop_at
                scopes = turn_scopes(
                    turn_events[bisect_left(turn_times, input_ms):bisect_left(turn_times, reply_stop_at)],
                    stop_at=stop_at, intent_deadline=bracket_end, text_mode=text_mode,
                    allow_feedback_only=not any(_is_intent_start(entry.fields) for entry in compact_events[first:last]),
                ) if has_turns else []
                if len(scopes) > 1:
                    evidence = {"status": "ambiguous_trace"}
                elif scopes:
                    evidence, actions, log_scope = _match_compact_step(
                        scopes[0].events, stop_at, step["text"], (), turn_scope=scopes[0], wss_window=wss_window,
                    )
                else:
                    evidence, actions, log_scope = _match_compact_step(
                        compact_events[first:last], bracket_end, step["text"], tuple(compact_events[last:reply_stop]),
                        (voice_finals or {}).get(step["index"]) if not text_mode else None,
                        wss_window=wss_window,
                    )
                row.update(evidence)

            if not actions and row.get("cloud", {}).get("actual_path") == "slow":
                row["actual_path"] = "slow"
            if actions:
                action = actions[0]
                action_start = _EPOCH + timedelta(milliseconds=action.start_event.epoch_ms)
                action_end = (
                    _EPOCH + timedelta(milliseconds=action.end_event.epoch_ms)
                    if action.end_event is not None else None
                )
                if control_metrics or is_traced_action_start(action.start_event.fields):
                    path = _actual_path(action)
                else:
                    path = "slow" if any(item.plan.startswith("cloud_") for item in actions) else (
                        "fast" if action.plan.startswith(_LOCAL_PLANS) else None
                    )
                row.update(
                    action_started_at=beijing_iso(action_start),
                    action_ended_at=beijing_iso(action_end) if action_end is not None else None,
                    action=action.name, plan=action.plan, actual_path=path,
                )
                if path == "fast":
                    raw_events = [event for event in log_scope
                                  if event.fields.get("stage") in {"INPUT", "ASR", "TURN", "INTENT", "PHONETIC", "FEEDBACK"}]
                    if action.plan:
                        raw_events.extend(plan_log_events(log_scope, action.plan))
                    raw_events.append(action.start_event)
                    if action.end_event is not None:
                        raw_events.append(action.end_event)
                    local_logs: dict[str, Any] = {}
                    attach_raw_logs(local_logs, raw_events)
                    row["local_logs"] = local_logs
                if not enabled:
                    row["status"] = "skipped"
                elif not control_metrics:
                    elapsed = (action_start - start).total_seconds()
                    row.update(
                        status="action_before_start" if elapsed < 0 else "measured",
                        latency_sec=elapsed,
                    )
                    if elapsed >= 0:
                        measured.append(elapsed)
        else:
            row["status"] = "invalid_clock"

        if control_metrics:
            _control_measurements(row, ingress=ingress, playback_end=start, text_mode=text_mode, enabled=enabled)
            if row["status"] == "measured":
                measured.append(row["latency_sec"])
        step["latency"] = row
        utterances.append({"index": step["index"], "text": step["text"], **row})

    return {
        **({"schema_version": 2, "input_mode": "text" if text_mode else "voice"} if control_metrics else {}),
        "enabled": enabled,
        "mode": "secperf",
        "start_event": start_event,
        "end_event": end_event,
        "total": len(utterances),
        "measured": len(measured),
        "no_action": sum(row["status"] == "no_action" for row in utterances),
        "mean_sec": round(sum(measured) / len(measured), 6) if measured else None,
        "utterances": utterances,
    }
