from datetime import datetime, timedelta, timezone
import json

from echo_eval.runner.secperf_asr import summarize_asr_tail


BASE = datetime(2026, 12, 11, tzinfo=timezone.utc)
EPOCH_MS = int(BASE.timestamp() * 1000)


def stamp(ms):
    return (BASE + timedelta(milliseconds=ms)).isoformat()


def step(index, before, after, text="增大音量"):
    return {"index": index, "text": text, "play_started_at": stamp(before), "play_ended_at": stamp(after)}


def secperf(ms, trace, event, tail=""):
    return f"epochMs={EPOCH_MS+ms} stage=ASR event={event} source=VOICE trace={trace} {tail}"


def voice(ms, event="ASR_FINAL", **extra):
    time = (BASE + timedelta(milliseconds=ms, hours=8)).strftime("%Y-%m-%d %H:%M:%S.%f +08:00")
    return "AISF_VOICE_TIMING: " + json.dumps({
        "time": time, "event": event, "run": "boot", "request_id": "request",
        "generation": 2, "session_id": "session", "turn": "first", "text": "减小音量", **extra,
    })


def test_tail_keeps_mistranscription_and_reuses_playback_end():
    raw = "\n".join([
        secperf(80, "one", "START"),
        secperf(240, "one", "ENTRY", "text=未确认"),
        secperf(410, "one", "FINAL", "revision=1 text=减小音量"),
        secperf(450, "one", "FINAL", "revision=2 text=返回桌面"),
        secperf(480, "one", "FINAL", "revision=2 text=返回桌面"),
    ])
    summary = summarize_asr_tail([step(1, 10, 300)], raw, "", window_sec=3, log_errors=[])
    [row] = summary["utterances"]
    assert (row["text"], row["asr_text"], row["status"]) == ("增大音量", "返回桌面", "measured")
    assert row["start_at"] == "2026-12-11T08:00:00.300000+08:00"
    assert row["end_at"] == "2026-12-11T08:00:00.450000+08:00"
    assert summary["mean_ms"] == row["latency_ms"] == 150
    assert row["text_differs"] is True


def test_tail_keeps_signed_delta_from_complete_final_parts():
    log = "\n".join([
        voice(110, event="ASR_FIRST_TEXT"),
        voice(270, revision="7", text="减小", part=1, parts=2),
        voice(280, revision="7", text="音量", part=2, parts=2),
        voice(320, turn="ignored", suppressed="backchannel"),
    ])
    summary = summarize_asr_tail([step(1, 10, 300)], "", log, window_sec=3, log_errors=[])
    [row] = summary["utterances"]
    assert (row["source"], row["asr_text"], row["status"]) == ("voice_logcat", "减小音量", "final_before_start")
    assert summary["mean_ms"] == row["latency_ms"] == -20


def test_tail_leaves_missing_or_ambiguous_finals_out_of_mean():
    raw = "\n".join([
        secperf(400, "late", "START"),
        secperf(700, "late", "FINAL", "text=上一轮"),
        secperf(760, "injected", "FINAL", "requestId=adb-asr-1 text=文字"),
        secperf(800, "one", "FINAL", "text=关灯"),
        secperf(850, "two", "FINAL", "text=亮灯"),
        secperf(1500, "three", "ENTRY", "text=转写"),
    ])
    summary = summarize_asr_tail([
        step(1, 10, 300), step(2, 600, 750), step(3, 1100, 1400),
    ], raw, "", window_sec=3, log_errors=[])
    assert [row["status"] for row in summary["utterances"]] == ["no_final", "ambiguous", "no_final"]
    assert summary["measured"] == 0
    assert summary["mean_ms"] is None


def test_tail_uses_matched_control_trace_when_another_final_is_in_window():
    utterance = step(1, 10, 300)
    utterance["latency"] = {"trace": "actual"}
    raw = "\n".join([
        secperf(310, "unrelated", "FINAL", "text=增大音量"),
        secperf(330, "actual", "FINAL", "text=返回桌面"),
    ])
    [row] = summarize_asr_tail([utterance], raw, "", window_sec=3, log_errors=[])["utterances"]
    assert row["asr_text"] == "返回桌面"
    assert row["latency_ms"] == 30


def test_metadata_only_finals_keep_follow_up_turns_on_the_same_trace_separate():
    raw = "\n".join([
        secperf(100, "shared", "START"),
        secperf(320, "shared", "FINAL", "turn=first textLen=6"),
        secperf(710, "shared", "FINAL", "turn=second textLen=4"),
        secperf(990, "shared", "FINAL", "turn=third textLen=0"),
    ])
    steps = [step(1, 110, 300), step(2, 500, 700), step(3, 800, 950)]
    summary = summarize_asr_tail(steps, raw, "", window_sec=1, log_errors=[])
    first, second, third = summary["utterances"]
    assert (first["latency_ms"], second["latency_ms"], third["latency_ms"]) == (20, 10, None)
    assert (first["asr_text_length"], second["asr_text_length"]) == (6, 4)
    assert first["asr_text"] is second["text_differs"] is None
    assert summary["measured"] == 2


def test_metadata_only_final_uses_transcript_from_the_same_logcat_turn():
    raw = secperf(320, "shared", "FINAL", "turn=first textLen=5")
    voice_log = "\n".join([
        voice(309, turn="other", text="请增大音量"),
        voice(318, text="调大音量。"),
    ])
    [row] = summarize_asr_tail([step(1, 110, 300)], "", voice_log, window_sec=1, log_errors=[],
                               secperf_logcat=raw)["utterances"]
    assert (row["source"], row["latency_ms"], row["asr_text"], row["text_differs"]) == (
        "secperf_logcat", 20, "调大音量。", True,
    )


def test_metadata_only_final_keeps_transcript_empty_when_same_turn_length_differs():
    raw = secperf(320, "shared", "FINAL", "turn=first textLen=5")
    [row] = summarize_asr_tail([step(1, 110, 300)], "", voice(318), window_sec=1, log_errors=[],
                               secperf_logcat=raw)["utterances"]
    assert (row["asr_text"], row["asr_text_length"], row["latency_ms"]) == (None, 5, 20)


def test_metadata_only_finals_in_the_same_window_must_be_unambiguous():
    raw = "\n".join([
        secperf(320, "shared", "FINAL", "turn=first textLen=6"),
        secperf(340, "shared", "FINAL", "turn=second textLen=6"),
    ])
    summary = summarize_asr_tail([step(1, 110, 300)], raw, "", window_sec=1, log_errors=[])
    [row] = summary["utterances"]
    assert row["status"] == "ambiguous"
    assert row["end_at"] is None


def test_handoff_supplies_quoted_transcript_without_shifting_asr_final_time():
    text = '打开 电影 "预告"。'
    raw = "\n".join([
        secperf(320, "stream", "FINAL", f"turn=first textLen={len(text)}"),
        f"epochMs={EPOCH_MS+330} stage=TURN event=ASR_FINAL trace=other textLen=2 text=\"取消\"",
        f"epochMs={EPOCH_MS+335} stage=TURN event=ASR_FINAL trace=first textLen={len(text)} "
        f"text={json.dumps(text, ensure_ascii=False)}",
    ])
    utterance = step(1, 110, 300, text=text)
    utterance["latency"] = {"turn": "first", "turn_final_cutoff_ms": EPOCH_MS + 335}
    [row] = summarize_asr_tail([utterance], "", "", window_sec=1, log_errors=[],
                               secperf_logcat=raw)["utterances"]
    assert (row["asr_text"], row["text_source"], row["latency_ms"], row["text_differs"]) == (
        text, "turn_asr_final", 20, False,
    )
