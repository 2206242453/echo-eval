"""Join S50 turn, gateway session and control-plan identifiers."""
from __future__ import annotations

from dataclasses import dataclass

from echo_eval.device.secperf_cloud import SecPerfEvent, cloud_turn_marker, plan_log_events


LOCAL_PLANS = ("turn_", "plan_is_")


@dataclass
class TurnScope:
    turn: str
    events: list[SecPerfEvent]
    final_cutoff_ms: int
    voice: bool
    phonetic_retry: list[SecPerfEvent]


def is_traced_action_start(fields: dict[str, str]) -> bool:
    """Recognize the S50 marker that carries the turn and action together."""
    action = fields.get("action")
    return (
        (fields.get("stage"), fields.get("event")) == ("CONTROL", "ACTION_START")
        and fields.get("trace") not in (None, "", "-")
        and action not in (None, "", "-")
        and (action != "gui_screenshot" or fields.get("plan", "").startswith(LOCAL_PLANS))
    )


def _is_text_turn(fields: dict[str, str]) -> bool:
    return fields.get("asr") == "false" or fields.get("request", "").startswith("adb-asr-")


def _phonetic_retry(
    events: list[SecPerfEvent], intent: SecPerfEvent, stop_at: int,
) -> list[SecPerfEvent]:
    """Keep a single nested untraced intent only inside a confirmed PHONETIC pair."""
    turn, thread = intent.fields["trace"], intent.fields.get("thread")
    retry = []
    nested: list[SecPerfEvent] = []
    for entry in events:
        if entry.epoch_ms >= stop_at:
            break
        if (entry.epoch_ms, entry.line_number) <= (intent.epoch_ms, intent.line_number):
            continue
        f = entry.fields
        stage, event = f.get("stage"), f.get("event")
        if (stage, event) == ("TURN", "START"):
            break
        if stage == "PHONETIC":
            if not thread or f.get("trace") != turn or f.get("turn", turn) != turn or f.get("thread") != thread:
                break
            if event == "START" and not retry:
                retry.append(entry)
                continue
            if (event == "END" and f.get("success") == "true" and f.get("hit") != "false"
                    and f.get("action") and [e.fields["event"] for e in nested] == ["START", "END"]):
                hit = nested[-1].fields
                if hit.get("matched") == "true" and hit.get("actions") == f"[{f['action']}]":
                    return [*retry, entry]
            break
        if stage == "INTENT" and event in ("START", "END") and (retry or event == "START"):
            if not retry or f.get("trace") != "-" or f.get("thread") != thread:
                break
            nested.append(entry)
            retry.append(entry)
        elif retry and stage in ("CONTROL", "ACTION") and f.get("thread") == thread:
            if len(nested) != 2 or f.get("trace") not in ("-", turn):
                break
            retry.append(entry)
    return []


def turn_scopes(
    events: list[SecPerfEvent], *, stop_at: int, intent_deadline: int, text_mode: bool,
    allow_feedback_only: bool = True,
) -> list[TurnScope]:
    """Only an explicitly linked cloud plan may cross the next input boundary."""
    turns: dict[str, SecPerfEvent] = {}
    intents: dict[str, SecPerfEvent] = {}
    final_turns: dict[str, SecPerfEvent] = {}
    feedback_turns: set[str] = set()
    action_turns: set[str] = set()
    voice_turns: set[str] = set()
    superseded: set[str] = set()
    for entry in events:
        f = entry.fields
        key = f.get("stage"), f.get("event")
        trace = f.get("trace", "-")
        if key == ("ASR", "FINAL") and f.get("turn"):
            voice_turns.add(f["turn"])
        if trace == "-":
            continue
        if key == ("TURN", "START"):
            turns[trace] = entry
        elif key == ("TURN", "ASR_FINAL"):
            voice_turns.add(trace)
            if entry.epoch_ms < stop_at:
                final_turns.setdefault(trace, entry)
        elif key == ("TURN", "END") and f.get("result") == "SUPERSEDED":
            superseded.add(trace)
        elif key == ("INTENT", "START") and entry.epoch_ms < stop_at:
            intents.setdefault(trace, entry)
        elif cloud_turn_marker(f) and entry.epoch_ms < stop_at:
            feedback_turns.add(trace)
        elif is_traced_action_start(f) and entry.epoch_ms < stop_at:
            action_turns.add(trace)

    candidates = {}
    for turn, intent in intents.items():
        start = turns.get(turn)
        if start is None and turn not in voice_turns:
            continue
        if (start or intent).epoch_ms >= intent_deadline:
            continue
        fields = start.fields if start else {}
        adb = _is_text_turn(fields)
        voice = not adb and (fields.get("asr") == "true" or turn in voice_turns)
        if (text_mode and voice) or (not text_mode and adb):
            continue
        candidates[turn] = (intent, voice)

    if not candidates:
        if text_mode:
            confirmed = [(turn, start) for turn, start in turns.items()
                         if start.epoch_ms < intent_deadline and _is_text_turn(start.fields)]
            eligible = action_turns
        else:
            confirmed = [(turn, final) for turn, final in final_turns.items()
                         if not _is_text_turn(final.fields)
                         and not (turn in turns and _is_text_turn(turns[turn].fields))]
            eligible = action_turns | (feedback_turns if allow_feedback_only else set())
        confirmed = [(turn, anchor) for turn, anchor in confirmed if turn not in superseded]
        # An accepted ASR or a text turn can identify the action when detailed
        # intent logs are omitted. Keep the intent timestamp unset in that case.
        if len(confirmed) == 1 and confirmed[0][0] in eligible:
            turn, anchor = confirmed[0]
            candidates[turn] = (anchor, not text_mode)

    # A superseded turn can finish its intent scan after its replacement starts.
    # Keep a lone cancelled turn for diagnosis, but never give it an action.
    active = [turn for turn in candidates if turn not in superseded]
    scopes = []
    for turn in active or candidates:
        intent, voice = candidates[turn]
        own = [e for e in events if e.fields.get("trace") == turn]
        bound = [e for e in events if e.fields.get("stage") == "CLOUD"
                 and e.fields.get("event") == "SESSION_BOUND" and e.fields.get("turn") == turn]
        sessions = {e.fields.get("clientSessionId") or e.fields.get("trace") for e in bound}
        plans = set()
        cutoff = intent.epoch_ms
        local_stop = stop_at
        for entry in own:
            f = entry.fields
            key = f.get("stage"), f.get("event")
            if key == ("TURN", "ASR_FINAL"):
                cutoff = min(cutoff, entry.epoch_ms)
            elif key == ("TURN", "END"):
                local_stop = min(local_stop, entry.epoch_ms + 1)
            elif key in (("CLOUD_DISPATCH", "END"), ("CLOUD", "RX_NOTIFY"), ("CLOUD", "SESSION_END")):
                sessions.add(f.get("session"))
            elif cloud_turn_marker(f):
                sessions.add(f["clientSessionId"])
            elif is_traced_action_start(f) and f.get("source", "").upper() == "CLOUD":
                sessions.add(f.get("clientSessionId"))
            elif key in (("CLOUD", "PREP_HIDE_START"), ("CLOUD", "PREP_HIDE_END")):
                if f.get("plan", "").startswith("cloud_"):
                    plans.add(f["plan"])
        sessions.difference_update({None, "", "-"})
        related = [e for e in own if e.fields.get("stage") not in {"CONTROL", "ACTION"}]
        related.extend(bound)
        retry = []
        if turn not in superseded and any(e.fields.get("stage") == "PHONETIC" for e in own):
            retry = _phonetic_retry(events, intent, local_stop)
        for entry in events:
            f = entry.fields
            key = f.get("stage"), f.get("event")
            if key == ("ASR", "FINAL") and f.get("turn") == turn and entry.epoch_ms <= cutoff:
                related.append(entry)
            elif f.get("stage") == "CLOUD" and f.get("clientSessionId") in sessions:
                related.append(entry)
            elif key == ("INTENT", "START") and (entry.epoch_ms, entry.line_number) > (intent.epoch_ms, intent.line_number):
                local_stop = min(local_stop, entry.epoch_ms)
            elif (is_traced_action_start(f) and f["trace"] == turn and turn not in superseded
                  and entry.epoch_ms >= intent.epoch_ms):
                if entry.epoch_ms < local_stop or (
                    f.get("source", "").upper() == "CLOUD" and f.get("clientSessionId") in sessions
                ):
                    related.append(entry)
            elif key == ("CONTROL", "START") and entry.epoch_ms >= intent.epoch_ms:
                plan = f.get("plan", "")
                if plan.startswith(LOCAL_PLANS) and entry.epoch_ms < local_stop and (
                    f.get("thread") == intent.fields.get("thread") and f.get("trace", "-") in ("-", turn)
                ):
                    plans.add(plan)
                elif plan.startswith("cloud_") and (f.get("clientSessionId") in sessions or f.get("trace") == turn):
                    plans.add(plan)
        # CONTROL and ACTION commonly carry trace=-. Never attach an arbitrary
        # cloud_* plan merely because it followed a reply on the same thread.
        if turn not in superseded and len(sessions) <= 1:
            for plan in plans:
                related.extend(e for e in plan_log_events(events, plan)
                               if not plan.startswith(LOCAL_PLANS) or e.epoch_ms < local_stop)
        unique = {e.line_number: e for e in related}
        ordered = sorted(unique.values(), key=lambda e: (e.epoch_ms, e.line_number))
        scopes.append(TurnScope(turn, ordered, cutoff, voice, retry))
    return scopes
