"""Regression cases for the S50 main-dialogue v2 report and v84 close sequence."""
import json

import pytest

from echo_eval.judge import dialogue_qa as qa
from echo_eval.judge.dialogue_evidence import (
    asr_score, caption_index, drained_caption, late_captions, units,
)
from echo_eval.judge.dialogue_links import device_hash
from echo_eval.judge.dialogue_table import character_counts
from echo_eval.judge.dialogue_timing import question_bounds, reference_tail
from echo_eval.runner.voice_state import can_request_new_admission


def evidence():
    scope = dict(session_id="session", request_id="request", generation=1, run="run", version=2)
    output = dict(scope, event="TTS_FIRST_OUTPUT", record_seq=2, utterance=2, request_turn="user",
                  time="1970-01-01 00:00:03.000 +0000", output_epoch=8)
    link = dict(record_seq=2, output_ms=3000, session_id="session", output_epoch=8,
                source_turn=1, asr_turn="user", response_hash=device_hash("answer"))
    meta = dict(turn=1, asr_turn="user", local_output_epoch=8, match_status="matched",
                question_playback_completed=True, playback_end_confirmed=True, tts_first_output=True,
                recording_end_reason="local_playback_drained", outcome="reply_output_logged",
                mic_start_device_bounds_ms=[90, 110], attribution=dict(outputs=[link]))
    final = dict(scope, event="ASR_FINAL", record_seq=1, turn="user", text="你好", complete=True,
                 time="1970-01-01 00:00:01.000 +0000")
    caption = dict(scope, event="TTS_TEXT", record_seq=3, utterance=2, turn="answer",
                   revision=2, text_id="a", complete=False, text="回答。")
    return meta, final, output, caption


def test_numeric_normalization_and_qa_boundary():
    meta, *_ = evidence()
    assert units("第十二，Ａ。", "zh") == units("第12a", "zh")
    meta.update(expected_text="今天天气好", asr_text="今天天气差")
    score = asr_score(meta, [])
    timing = dict(first_audio_ms=100)
    assert qa.decide(meta, score, timing)[0] == "失败"  # exactly 80%
    meta.update(expected_text="今天天气好吗", asr_text="今天天气差吗")
    score = asr_score(meta, [])
    assert qa.decide(meta, score, timing) == ("成功", "")
    assert qa.decide(meta, score, {})[0] == "待确认"
    assert qa.decide(dict(meta, playback_end_confirmed=False), score, timing)[0] == "待确认"
    assert qa.decide(dict(meta, question_playback_completed=False, outcome="wake_unconfirmed"), score, {})[0] == "失败"


def test_weighted_accuracy_includes_failures_and_missing_rounds_only_affect_qa():
    meta, *_ = evidence()
    rows = []
    for ref, hyp in [("今天天气好吗", "今天天气差吗"), ("天气", "雨天")]:
        record = dict(played=True, timing=dict(first_audio_ms=234),
                      asr=asr_score(dict(meta, expected_text=ref, asr_text=hyp), []))
        qa.annotate(record, meta, [])
        rows.append(record)
    summary = dict(planned_rounds=3, state="completed")
    valid = qa.aggregate(summary, rows, character_counts, lambda v, p: v[0] if v else None)
    assert valid == rows[:1]
    stats = summary["qa"]
    assert (stats["planned"], stats["success"], stats["not_run"]) == (3, 1, 1)
    assert stats["asr_accuracy"] == 1 - 3/8
    assert stats["asr_success_accuracy"] == 1 - 1/6
    assert summary["latency_segments"]["tail_to_audio_ms"]["count"] == 2


def test_signed_segments_exclude_other_sessions_and_uncertain_clock():
    meta, final, output, _ = evidence()
    timing = dict(first_audio_ms=1800, question_tail_ms=1500)
    events = [final, dict(final, session_id="other", time=output["time"]), output]
    qa.segments(meta, events, timing)
    assert timing["tail_to_final_ms"] == -600
    assert timing["tail_to_output_ms"] == 1400
    assert timing["final_to_output_ms"] == 2000
    assert timing["output_to_audio_ms"] == 400
    t = dict(question_tail_ms=1500)
    qa.segments(dict(meta, mic_start_device_bounds_ms=[0, 1001]), events, t)
    assert "tail_to_output_ms" not in t


@pytest.mark.parametrize("bounds,tail", [([90, 110], None), (None, 1150), ([0, 1001], 1150),
                                         ([90, 110], "bad"), ([90, 110], float("nan"))])
def test_device_interval_survives_missing_microphone_alignment(bounds, tail):
    meta, final, output, _ = evidence()
    meta.update(mic_start_device_bounds_ms=bounds, expected_text="你好", asr_text="你好")
    revision = dict(final, time="1970-01-01 00:00:02.100 +0000")
    later = dict(final, time="1970-01-01 00:00:04.000 +0000")
    record = dict(played=True, timing=dict(question_tail_ms=tail), asr=asr_score(meta, []))
    qa.annotate(record, meta, [final, revision, output, later])

    assert record["qa"] == dict(status="待确认", reason="缺少可听回复证据", truncated=False)
    assert qa.csv_cells(record, (0, 2))[2:6] == [None, 900, None, None]
    summary = dict(planned_rounds=1, state="completed")
    qa.aggregate(summary, [record], character_counts, lambda v, p: v[0] if v else None)
    stats = summary["latency_segments"]
    assert stats["final_to_output_ms"]["mean"] == 900
    assert sum(s["count"] for s in stats.values()) == 1


@pytest.mark.parametrize("bad", [
    dict(session_id="other"), dict(turn="other"), dict(complete=False), dict(gap=True),
    dict(suppressed=True), dict(interrupted=True), dict(capture_source="dump"), dict(time="invalid"),
    dict(time="1970-01-01 00:00:04.000 +0000"), dict(text=""),
])
def test_missing_alignment_still_requires_a_valid_owned_final(bad):
    meta, final, output, _ = evidence()
    timing = {}
    qa.segments(meta, [dict(final, **bad), output], timing)
    assert timing == {}


@pytest.mark.parametrize("review", [dict(status="uncertain"), dict(reply_reassigned=True),
                                     dict(reply_source_turns=[2])])
def test_missing_alignment_still_rejects_uncertain_or_transferred_output(review):
    meta, final, output, _ = evidence()
    meta["attribution"].update(review)
    timing = {}
    qa.segments(meta, [final, output], timing)
    assert timing == {}


def test_device_interval_can_be_zero():
    meta, final, output, _ = evidence()
    timing = {}
    qa.segments(meta, [dict(final, time=output["time"]), output], timing)
    assert timing == {"final_to_output_ms": 0}


def test_timeout_is_pending_after_output_unless_confirmed_interrupted():
    meta, final, output, caption = evidence()
    meta.update(recording_end_reason="no_progress_timeout", outcome="playback_end_unconfirmed",
                playback_end_confirmed=False, asr_text="你好", expected_text="你好")
    score = asr_score(meta, [])
    stopped = dict(output, event="INTERRUPT_STOPPED", confirmed=True, record_seq=5)
    for e in [dict(stopped, session_id="foreign"), dict(stopped, record_seq=1),
              dict(caption, snapshot_reason="INTERRUPTED")]:
        assert not qa.confirmed_interrupt(meta, [final, output, e])
    assert qa.decide(meta, score, {})[0] == "待确认"
    assert qa.confirmed_interrupt(meta, [final, output, stopped])
    assert qa.decide(dict(meta,reply_interrupted=True), score, {}) == ("失败","回复被打断")


def test_late_v2_captions_require_owned_drained_complete_revision(tmp_path):
    meta, _, output, caption = evidence()
    lines = [caption, dict(caption, record_seq=4, run="other"), caption]
    (tmp_path/"s50-timing.log").write_text("".join("AISF_VOICE_TIMING: "+json.dumps(e)+"\n" for e in lines))
    late = late_captions(tmp_path, [output])
    assert late == [caption]
    assert drained_caption(meta, [output, *late]) == "回答。"
    assert not caption_index([late])
    for bad in [dict(parts=2), dict(interrupted=True), dict(gap=True), dict(request_turn="other"),
                dict(turn="other"), dict(utterance=3), dict(text="回"), dict(version=1)]:
        assert not drained_caption(meta, [output, dict(caption, **bad)])
    assert not drained_caption(dict(meta, playback_end_confirmed=False), [output, caption])
    assert not caption_index([[dict(caption, complete=True, interrupted=True)]])


def test_qwen_projection_not_retrimmed():
    meta = dict(speech_onset_ms="30", speech_offset_ms="903", speech_annotation_method="qwen_forced_aligner")
    marks = question_bounds(meta, [100]*100, 1000, 0, 99, 510)
    assert marks == (540, 1413, "Qwen 强制对齐")
    with pytest.raises(ValueError):
        reference_tail([10]*125, [], 0, 99, 510, marks[1], dict(mark_source=marks[2]))
    assert question_bounds(dict(meta, speech_offset_ms=2000), [100]*100, 1000, 0, 99, 510)[2] == "录音对齐估算"


def test_v84_stop_receipt_only_allows_new_admission_in_adb_mode():
    old = dict(wake_mode="adb", session_close=dict(ok=False, receipt=dict(error="STOP_NOT_CONFIRMED")),
               wake_event=dict(event="WAKE_ACCEPTED", request_id="old", generation=2, device_pid=100))
    proof = dict(status="未见完整就绪信号", attempt=26, device_pid=100, finished_at="now")
    fields = dict(stage="interaction", lifecycle="INACTIVE", admitted="false", generation="2",
                  requestHash=device_hash("old"), playback="IDLE", mic="READY", reusable="false")
    events = [dict(event="round_finished", attempt=26, device_pid=100, log_time="now"),
              dict(event="service_state", state="LISTENING"), dict(event="interaction", fields=fields)]
    assert can_request_new_admission(events, old, proof)
    assert not can_request_new_admission(events, dict(old, wake_mode="voice"), proof)
    assert not can_request_new_admission(events[1:], old, proof)
    assert not can_request_new_admission(events+[dict(event="WAKE_ACCEPTED")], old, proof)
    for change in [dict(playback="PLAYING"), dict(requestHash="unknown"), dict(mic="OFF")]:
        assert not can_request_new_admission(events[:-1]+[dict(event="interaction", fields=dict(fields, **change))], old, proof)


def test_empty_final_is_zero_but_missing_log_is_unscored():
    meta, *_ = evidence()
    meta.update(expected_text="问题", attribution={"status": "empty_in_window"})
    assert asr_score(meta, [])["status"] == "skipped"
    meta["missing_asr_kind"] = "empty_final"
    asr = asr_score(meta, [])
    assert asr["accuracy"] == 0
    assert qa.decide(meta, asr, {}) == ("失败", "空识别")


def test_first_epoch_only_when_all_outputs_belong_to_one_verified_response():
    meta, final, output, caption = evidence()
    first = meta["attribution"]["outputs"][0]
    second = dict(first, record_seq=5, output_epoch=9, output_ms=5000)
    meta["attribution"].update(asr_turns=["user"], status="window", outputs=[first,second])
    later = dict(output, record_seq=5, output_epoch=9, time="1970-01-01 00:00:05.000 +0000", request_turn=None)
    rows = [final,output,caption,later]
    timing = dict(question_tail_ms=1200)
    qa.segments(meta,rows,timing)
    assert timing["tail_to_output_ms"] == 1700
    for changes in (dict(response_hash="different"),dict(asr_turn="other"),dict(source_turn=2)):
        meta["attribution"]["outputs"] = [first,dict(second,**changes)]
        timing = dict(question_tail_ms=1200)
        qa.segments(meta,rows,timing)
        assert "tail_to_output_ms" not in timing


def test_followup_requires_owned_playback_and_acoustic_silence():
    from echo_eval.judge.dialogue_timing import _followup_drain
    meta, final, output, caption = evidence()
    meta["attribution"].update(status="window", asr_turns=["user"])
    state = dict(playback_estimated=True, playback="IDLE", reply_quiet_seconds=5, playedFrames="1220",
                 acceptedMedia="42", observedMedia="42", generation="1", responseHash=device_hash("answer"),
                 epoch="8", device_ms=7000, cloudBotVoice="false")
    meta.update(recording_end_reason="follow_up_ready", playback_end_confirmed=False, followup_device_state=state)
    rows = [final,output,caption]
    assert _followup_drain(meta, rows, 2000)
    assert not _followup_drain(meta, rows, 1999)
    assert not _followup_drain(meta, rows+[dict(event="INTERRUPT_REQUESTED",record_seq=4)], 5100)
    for change in (dict(epoch="7"), dict(responseHash="other"), dict(device_ms=2000), dict(observedMedia="41"),
                   dict(playedFrames="0"), dict(playback="PLAYING"), dict(reply_quiet_seconds=4)):
        assert not _followup_drain(dict(meta,followup_device_state=dict(state,**change)), rows, 3000)
    assert not drained_caption(meta, rows)
    assert drained_caption(meta, rows, dict(local_drain_quiet_ms=2000)) == "回答。"
    assert not drained_caption(meta, rows+[dict(caption, interrupted=True)], dict(local_drain_quiet_ms=2000))


def test_delayed_followup_final_needs_matching_snapshot_and_stop_after_question():
    from echo_eval.judge.dialogue_evidence import recovered_reply
    meta, final, output, caption = evidence()
    meta.update(question_event_index=0, case_id="38")
    meta["attribution"].update(status="window", asr_turns=["user"])
    rows = [final, output, dict(caption, text="银行")]
    following = dict(turn=2, case_id="38", inherited_session=True,
                     question_device_start_ms=8000, question_playback_started=True)
    stamp = "1970-01-01 00:00:09.000 +0000"
    snap = dict(caption, text="银行报价。", record_seq=4, snapshot_reason="INTERRUPTED")
    stop = dict(output, event="INTERRUPT_REQUESTED", origin="cloud_playback_stop", record_seq=5, time=stamp)
    late = dict(caption, text="银行报价。", record_seq=6, revision=3,
                complete=True, interrupted=True, time=stamp)
    later = [snap,stop,late]
    text, reason = recovered_reply(meta, rows, following, later)
    assert text == "银行报价。" and "追问" in reason
    for change in (dict(turn=3), dict(case_id="x"), dict(inherited_session=False),
                   dict(question_device_start_ms=9100), dict(question_playback_started=False)):
        assert not recovered_reply(meta, rows, dict(following, **change), later)[0]
    for bad in ([snap,late], [snap,dict(stop,origin="local"),late],
                [snap,dict(stop,time=output["time"]),late], [snap,stop,dict(late,parts=2)],
                [snap,stop,dict(late,turn="other")], [dict(snap,session_id="other"),stop,late],
                [snap,stop,dict(late,text="不同。")], [snap,stop,dict(late,gap=True)]):
        assert not recovered_reply(meta, rows, following, bad)[0]
    assert not recovered_reply(meta, rows+[dict(stop, record_seq=3)], following, later)[0]


def test_preplay_snapshot_requires_same_player_and_no_newer_text_progress():
    from echo_eval.judge.dialogue_evidence import recovered_reply
    meta, final, output, caption = evidence()
    meta.update(question_event_index=0)
    meta["attribution"].update(status="window", asr_turns=["user"])
    head = dict(caption, text="约25克。", record_seq=1)
    assert recovered_reply(meta, [head,output])[0] == "约25克。"
    for change in (dict(part=2,parts=2), dict(text="约25"), dict(turn="other"),
                   dict(run="other"), dict(interrupted=True), dict(request_turn="other")):
        assert not recovered_reply(meta, [dict(head,**change),output])[0]
    progress = dict(head,event="TTS_TEXT_PROGRESS",record_seq=3)
    assert not recovered_reply(meta,[head,output,progress])[0]


def test_latest_caption_on_close_can_use_scoped_bot_when_player_utterance_advanced(tmp_path):
    from echo_eval.judge.dialogue_evidence import recovered_reply
    meta, _, output, caption = evidence()
    meta.update(question_event_index=0)
    meta["attribution"].update(status="window", asr_turns=["user"])
    rows = [dict(caption, text="约24.69", record_seq=1, utterance=1), output]
    closing = dict(caption, text="约24.69克。", record_seq=4, utterance=1, revision=3)
    def recover(record):
        (tmp_path/"s50-timing.log").write_text("AISF_VOICE_TIMING: "+json.dumps(record))
        assert not late_captions(tmp_path, rows)
        return recovered_reply(meta, rows, directory=tmp_path)[0]
    assert recover(closing) == "约24.69克。"
    for changes in (dict(utterance=3), dict(turn="other"), dict(run="other"), dict(session_id="other"),
                    dict(request_turn="other"), dict(interrupted=True), dict(parts=2), dict(gap=True)):
        assert not recover(dict(closing, **changes))
