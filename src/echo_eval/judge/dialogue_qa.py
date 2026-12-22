"""Turn-level QA decisions and the three intervals on the microphone time axis."""
from collections import Counter
from math import isfinite

from echo_eval.judge.dialogue_links import device_ms, scope, verified_response

THRESHOLD = 80
COLUMNS = ("问答结果", "问答原因", "尾音至末次终稿(ms)", "末次终稿至首播(ms)", "首播至首音(ms)",
           "尾音至首播(ms)", "ASR文本事件", "问句标注来源", "参考字符数", "字符错误数", "正文已播放", "疑似截断", "中断时字幕（仅复核）")


def segments(meta, events, timing):
    """Use only a unique owned output. Never pair a backchannel or a later revision after first output."""
    owner = meta.get("attribution") or {}
    outputs = owner.get("outputs") or []
    if (meta.get("match_status") != "matched" or not outputs or owner.get("status") == "uncertain"
            or owner.get("reply_reassigned") or owner.get("reply_source_turns")
            or (meta.get("asr_ownership") or {}).get("inferred")):
        return
    output = outputs[0]
    turn = output.get("asr_turn")
    if not turn or turn != meta.get("asr_turn") or output.get("source_turn") != meta.get("turn"):
        return
    matches = [e for e in events if e.get("event") == "TTS_FIRST_OUTPUT" and e.get("request_turn") == turn
               and e.get("record_seq") == output.get("record_seq") and e.get("session_id") == output.get("session_id")
               and e.get("output_epoch") == output.get("output_epoch") and device_ms(e) == output.get("output_ms")]
    if len(outputs) > 1 or not matches:
        rows = verified_response(meta, events[meta.get("question_event_index") or 0:])
        matches = rows[:1]
    if len(matches) != 1 or None in scope(matches[0]):
        return
    stamp = device_ms(matches[0])
    if stamp is None:
        return
    # Both endpoints use the device clock. They do not require microphone alignment.
    output_scope = scope(matches[0])
    last_final = max((
        ms for e in events
        if e.get("event") == "ASR_FINAL" and e.get("turn") == turn
        and scope(e) == output_scope and e.get("complete") and e.get("text")
        and not any(e.get(k) for k in ("gap", "suppressed", "interrupted", "capture_source"))
        and (ms := device_ms(e)) is not None and ms <= stamp
    ), default=None)
    if last_final is not None:
        timing["final_to_output_ms"] = stamp - last_final

    bounds = meta.get("mic_start_device_bounds_ms")
    tail = timing.get("question_tail_ms")
    if (type(tail) not in (int, float) or not isfinite(tail) or not isinstance(bounds,list) or len(bounds) != 2 or
            not all(type(x) in (int,float) and isfinite(x) for x in bounds) or not 0 <= bounds[1]-bounds[0] <= 1000):
        return
    output_delta = round(stamp - sum(bounds)/2 - tail)
    timing["tail_to_output_ms"] = output_delta
    if timing.get("first_audio_ms") is not None:
        timing["output_to_audio_ms"] = timing["first_audio_ms"] - output_delta
    if last_final is not None:
        timing.update(tail_to_final_ms=output_delta - timing["final_to_output_ms"],
                      clock_width_ms=bounds[1]-bounds[0])


def confirmed_interrupt(meta, events):
    """Ignore cleanup captions and interruptions before the latest owned output."""
    owner = meta.get("attribution") or {}
    outputs = [o for o in owner.get("outputs", []) if o.get("source_turn") == meta.get("turn")
               and type(o.get("record_seq")) is int]
    if not outputs:
        return False
    last = max(outputs, key=lambda o: o["record_seq"])
    found = [e for e in events if e.get("event") == "TTS_FIRST_OUTPUT" and None not in scope(e)
             and e.get("session_id") == last.get("session_id") and e.get("record_seq") == last["record_seq"]
             and e.get("output_epoch") == last.get("output_epoch")]
    return len(found) == 1 and any(
        e.get("event") == "INTERRUPT_STOPPED" and e.get("confirmed") is True and scope(e) == scope(found[0])
        and type(e.get("record_seq")) is int and e["record_seq"] > last["record_seq"] for e in events)


def playback_confirmed(meta, timing):
    return bool(meta.get("playback_end_confirmed")
                or (meta.get("followup_device_state") or {}).get("playback_confirmed")
                or timing.get("local_drain_quiet_ms", 0) >= 2000)


def decide(meta, asr, timing):
    if not meta.get("question_playback_completed"):
        if meta.get("outcome") == "wake_unconfirmed":
            return "失败", "唤醒未确认"
        if meta.get("question_playback_started"):
            return "失败", "问句未播完"
        return "未执行", "未播放"
    if meta.get("recording_end_reason") == "playback_timeout" and not (
            meta.get("match_status") == "matched" and meta.get("tts_first_output")):
        return "失败", "播报等待超时"
    if meta.get("missing_asr_kind") == "empty_final" and not meta.get("asr_text"):
        return "失败", "空识别"
    if asr.get("status") != "scored" or not asr.get("reference_units"):
        return "待确认", "识别证据不足"
    if not asr.get("text"):
        return "失败", "空识别"
    if 100 * asr["errors"] >= (100 - THRESHOLD) * asr["reference_units"]:
        return "失败", "ASR 准确率未超过 80%"
    reason = meta.get("recording_end_reason")
    if reason == "interrupted_reply_ready" or meta.get("reply_interrupted"):
        return "失败", "回复被打断"
    if reason in ("no_progress_timeout", "playback_timeout", "no_audible_reply_timeout"):
        if meta.get("match_status") == "matched" and meta.get("tts_first_output"):
            return "待确认", "播报达到上限，播完未确认" if reason == "playback_timeout" else "已首播，播完未确认"
        return "失败", "等待回复超时"
    if meta.get("match_status") != "matched" or not meta.get("tts_first_output"):
        return "待确认", "未关联本轮播报"
    if meta.get("outcome") != "reply_output_logged" or not playback_confirmed(meta, timing):
        return "待确认", "播完未确认"
    if timing.get("first_audio_ms") is None or timing["first_audio_ms"] < 0:
        return "待确认", "缺少可听回复证据"
    return "成功", ""


def annotate(record, meta, events):
    t, asr = record["timing"], record["asr"]
    segments(meta,events,t)
    status, reason = decide(meta,asr,t)
    # Negative time alone can be within clock uncertainty. This flag is diagnostic only.
    early = t.get("tail_to_final_ms",0) < -max(200, t.get("clock_width_ms",0)/2)
    record["qa"] = dict(status=status,reason=reason, truncated=bool(early and asr.get("sentence_match") is False))


def csv_cells(r, pair):
    qa, t = r["qa"], r["timing"]
    return [qa["status"],qa["reason"],t.get("tail_to_final_ms"),t.get("final_to_output_ms"),
            t.get("output_to_audio_ms"),t.get("tail_to_output_ms"),t.get("asr_event"),t.get("mark_source"),
            pair[1] or None,pair[0] if pair[1] else None,"是" if r["played"] else "否","是" if qa["truncated"] else "否", r.get("interrupted_caption")]


def successful(r):
    return r.get("qa",{}).get("status") == "成功"


def timing_value(record, key):
    """Check the evidence for this metric independently of the final QA decision."""
    timing = record["timing"]
    value = timing.get(key)
    if type(value) not in (int, float) or not isfinite(value):
        return None
    if "qa" in record:
        if not record.get("played") or (key == "asr_first_ms" and timing.get("asr_event") == "ASR_FINAL"):
            return None
        if key in ("asr_first_ms", "first_audio_ms") and value < 0:
            return None
    return value


def aggregate(summary, records, count_chars, percentile):
    valid = [r for r in records if successful(r)]
    def accuracy(rows):
        pairs = [count_chars(r) for r in rows]
        n = sum(size for _,size in pairs)
        return (1-sum(e for e,_ in pairs)/n if n else None), sum(size>0 for _,size in pairs)
    full, n = accuracy(records)
    ok, m = accuracy(valid)
    planned = summary["planned_rounds"]
    reasons = Counter(r["qa"]["reason"] for r in records if not successful(r))
    missing = max(0,planned-len(records)) if summary["state"] != "running" else 0
    if missing:
        reasons["未播放"] += missing
    summary["qa"] = dict(planned=planned,success=len(valid),played=sum(r["played"] for r in records),
                         threshold=THRESHOLD,asr_accuracy=full,asr_success_accuracy=ok,asr_count=n,asr_success_count=m,
                         empty_asr=reasons.get("空识别",0),sentence_matches=sum(r["asr"].get("sentence_match") is True for r in records),
                         suspected_truncations=sum(r["qa"]["truncated"] for r in records),
                         pending=sum(r["qa"]["status"]=="待确认" for r in records),
                         not_run=reasons.get("未播放",0),reasons=dict(reasons))
    summary["metric_scope"] = "per_metric"
    stats = summary["latency_segments"] = {}
    for name in ("tail_to_final_ms","final_to_output_ms","output_to_audio_ms","tail_to_output_ms","tail_to_audio_ms"):
        key = "first_audio_ms" if name == "tail_to_audio_ms" else name
        values = sorted(v for r in records if (v := timing_value(r, key)) is not None)
        stats[name] = dict(count=len(values),mean=sum(values)/len(values) if values else None,
                           p50=percentile(values,.5),p90=percentile(values,.9))
    return valid
