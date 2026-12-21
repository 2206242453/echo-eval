from types import SimpleNamespace
from threading import Condition
import hashlib
import json

import pytest

from echo_eval.cases.dialogue_cases import DialogueCase, DialogueRound
from echo_eval.runner import dialogue_voice as voice
from echo_eval.runner.voice_followup import DialogueMonitor, drained_tracks, follow_status
from echo_eval.judge.dialogue_attribution import reconcile_rounds, segment_origin
from echo_eval.judge.dialogue_links import OutputLinks, device_hash, device_ms


@pytest.mark.parametrize("change,remaining", [
    ({}, 0), ({"now": 11999}, 1), ({"playback": "PLAYING"}, None),
    ({"seconds": 2, "now": 8999}, 1), ({"seconds": 2, "now": 9000}, 0),
    ({"seconds": 9, "caption": 11500}, 8500), ({"seconds": 25}, 20000),
    ({"admitted": "false"}, None), ({"generation": "4"}, None),
    ({"stage": "stop_requested"}, None), ({"observedMedia": "106"}, None),
    ({"busy": 7100}, None), ({"new_output": 7100}, None), ({"caption": 11500}, 4500),
])
def test_unowned_idle_epoch_only_schedules_next_prompt(change, remaining):
    wake = dict(generation=3, request_id="r")
    state = dict(generation="3", stage="interaction", admitted="true", mic="READY", lifecycle="ACTIVE",
                 playback="IDLE", epoch="8", playedFrames="0", acceptedMedia="107", observedMedia="107")
    state.update({k: v for k, v in change.items() if k in state})
    first = dict(wake, event="TTS_FIRST_OUTPUT", observed_at_ms=2000, output_epoch=7)
    stopped = dict(wake, event="INTERRUPT_STOPPED", observed_at_ms=6000)
    events = [first, stopped]
    if "new_output" in change:
        events.append(dict(first, observed_at_ms=change["new_output"], output_epoch=9))
    if "caption" in change:
        events.append(dict(wake, event="TTS_TEXT", observed_at_ms=change["caption"]))
    assert voice.next_question_wait_ms(state, 7000, change.get("now", 12000), wake, 1000, events, (),
                                       change.get("busy", 5000), quiet_seconds=change.get("seconds", 5)) == remaining


def test_idle_epoch_reset_survives_preplay_recheck(tmp_path, monkeypatch):
    wake = dict(event="WAKE_ACCEPTED", request_id="r", session_id="s", generation=2, device_pid=51)
    monitor = SimpleNamespace(items=[], adb=object(), condition=Condition(), check_live=lambda: None)
    monitor.mark = lambda: len(monitor.items)
    state = "stage=interaction lifecycle=ACTIVE admitted=true mic=READY playback=IDLE generation=2 epoch=8 playedFrames=0 acceptedMedia=107 observedMedia=107"
    full = "13000\n7000 t INFO 51-2 AISF_INTERACTION: " + state
    monkeypatch.setattr(voice, "shell_bytes", lambda adb, cmd, **kwargs: "1000" if cmd == "date +%s%3N" else full)
    events = [dict(wake, event="TTS_FIRST_OUTPUT", output_epoch=7, observed_at_ms=2000),
              dict(wake, event="INTERRUPT_STOPPED", observed_at_ms=6000)]
    def capture(args, case, index, path, seen, strict, before_wake, **kw):
        kw["before_question"](wake)
        if kw["row"].turn == 1:
            monitor.items.extend(events)
            capture_state = {}
            assert kw["next_phase"](events, capture_state) == "可追问"
            assert capture_state["handoff_only"] and not capture_state.get("output_association")
        return dict(outcome="reply_unconfirmed", question_playback_completed=True,
                    question_device_start_ms=1000, wake_event=wake)
    monkeypatch.setattr(voice, "capture_case", capture)
    rows = [DialogueRound(i, "正文", i, {}) for i in (1, 2)]
    case = voice.capture_multi(SimpleNamespace(), DialogueCase("c", rows), 1, tmp_path, set(), monitor, None)
    assert case["played_rounds"] == 2 and case["outcome"] == "reply_unconfirmed"


def test_logcat_marker_retries_first_miss_without_guessing_a_boundary(tmp_path):
    from echo_eval.runner.voice_capture import TimingStream
    tokens=[]
    stream=TimingStream(SimpleNamespace(),tmp_path)
    stream.check_live=lambda: None
    class InstantCondition(Condition):
        def wait_for(self,predicate,timeout=None):
            return predicate()
    def shell(command,timeout):
        tokens.append(command.split()[-1])
        if len(tokens)==2:
            stream.marks[tokens[-1]]=7
    stream.adb.shell=shell
    stream.condition=InstantCondition()
    assert stream.mark()==7 and len(tokens)==2 and tokens[0]==tokens[1]


def test_session_stops_after_admission_before_next_question(tmp_path,monkeypatch):
    monitor=SimpleNamespace(items=[],adb=object(),condition=Condition(),check_live=lambda:None)
    monitor.mark=lambda:len(monitor.items)
    wake=dict(request_id="r",device_pid=7,generation=11)
    def capture(args,case,index,path,seen,strict,before_wake,**kw):
        turn=kw["row"].turn
        path.mkdir()
        if turn==1:
            kw["before_question"](wake)
            return dict(outcome="reply_output_logged",turn=1,question_playback_completed=True,wake_event=wake)
        monitor.items.append(dict(event="interaction",device_pid=7,log_time="12-05 18:50:35.070",
            fields=dict(stage="stop_requested",generation="11",reason="ERROR",failureLayerHash="websocket")))
        return dict(outcome="boundary_unconfirmed",turn=2,question_playback_completed=False,
                    error="播放追问前复核：会话已结束或切换")
    monkeypatch.setattr(voice,"capture_case",capture)
    monkeypatch.setattr(voice,"wait_followup",lambda *a,**k:"可追问")
    monkeypatch.setattr(voice,"shell_bytes",lambda *a,**k:"1000")
    rows=[DialogueRound(i,"问句",i,{}) for i in (1,2,3)]
    record=voice.capture_multi(SimpleNamespace(),DialogueCase("c",rows),1,tmp_path,set(),monitor,None)
    assert record["played_rounds"]==1 and record["device_session_stop"]["generation"]=="11"
    assert record["rounds"][1]["outcome"]==record["outcome"]=="device_session_ended"
    assert voice.stop_reason(record,monitors_readiness=True)==""


def test_gateway_stopped_before_first_question_is_not_pickup_failure(tmp_path,monkeypatch):
    monitor=SimpleNamespace(items=[],adb=object(),condition=Condition(),check_live=lambda:None)
    monitor.mark=lambda:len(monitor.items)
    wake=dict(request_id="r",device_pid=7,generation=40)
    def capture(args,case,index,path,seen,strict,before_wake,**kw):
        monitor.items.append(dict(event="interaction",device_pid=7,log_time="12-05 18:54:15.860",
            fields=dict(stage="stop_requested",reason="ERROR",generation="40",lifecycle="PREPARING",bound="NOT_READY")))
        kw["before_question"](wake)
        return dict(turn=1,question_playback_completed=True,wake_event=wake,outcome="asr_body_missing",
                    missing_asr_kind="no_final",note="疑似拾音失败")
    monkeypatch.setattr(voice,"capture_case",capture)
    monkeypatch.setattr(voice,"shell_bytes",lambda *a,**k:"1000")
    monkeypatch.setattr(voice,"wait_followup",lambda *a,**k:"会话已结束或切换")
    rows=[DialogueRound(i,"问句",i,{}) for i in (1,2)]
    result=voice.capture_multi(SimpleNamespace(),DialogueCase("c",rows),1,tmp_path,set(),monitor,None)
    assert result["rounds"][0]["missing_asr_kind"]=="device_prepare_error"
    assert result["device_session_stop"]["bound"]=="NOT_READY" and "疑似拾音" not in result["error"]


def test_single_round_receives_same_scoped_match_in_legacy_directory(tmp_path,monkeypatch):
    ident=dict(request_id="r",generation=1,session_id="s",run="run")
    row=dict(case_id="c",turn=1,expected_text="问句",question_playback_completed=True,question_event_index=0,
             asr_text="问句",outcome="reply_unconfirmed",wake_event=dict(request_id="r",generation=1))
    seg=dict(ident,text="问句",turn="u",scope="本次请求",before_question=False)
    row["asr_segments"]=[seg]
    events=[dict(ident,event="ASR_FINAL",text="问句",turn="u",record_seq=1),
            dict(ident,event="TTS_FIRST_OUTPUT",request_turn="u",output_epoch=7,record_seq=2)]
    (tmp_path/"timeline.json").write_text(json.dumps(events),encoding="utf8")
    monkeypatch.setattr(voice,"shell_bytes",lambda *a,**k:"")
    voice.review_case_scores(tmp_path,[row],None,single=True)
    assert json.loads((tmp_path/"voice.json").read_text("utf-8-sig"))["match_status"]=="matched"


def test_dump_final_joins_live_partial_only_with_unchanged_identity_and_text():
    from echo_eval.judge.dialogue_links import corroborate_dump
    native=dict(event="ASR_TEXT",text="真到了该办的时候。",turn="u",session_id="s",request_id="r",
                generation=3,run="sdk",utterance=330,time="2026-12-05 18:18:42.403 +0800")
    when=device_ms(native)
    dump=dict(event="ASR_FINAL",turn="u",session_id="s",request_id="r",generation=3,
              text=native["text"],observed_at_ms=when+6000,capture_source="s50_asr_dump")
    joined=corroborate_dump(dump,[native])
    assert joined["utterance"]==330 and joined["run"]=="sdk" and device_ms(joined)==when+6000
    for other in (dict(native,session_id="other"),dict(native,text="另外一句"),dict(native,suppressed=True)):
        assert corroborate_dump(dump,[other]) is None
    assert corroborate_dump(dump,[native,dict(native,utterance=331)]) is None
    assert corroborate_dump(dump,[native],when+1) is None


def test_matching_denominator_includes_unexplained_skips():
    from echo_eval.judge.dialogue_links import match_summary
    cases=[SimpleNamespace(rounds=[1,2,3]) for _ in range(3)]
    hit=dict(question_playback_completed=True,match_status="matched",asr_text="正文",wer=0,
             attribution={"outputs":[{"record_seq":8}]})
    lost=dict(question_playback_completed=True,match_exclusion="websocket_error",asr_text="另一句",wer=.2,
              device_session_stop=dict(reason="ERROR",failureLayerHash="sha256_613aa7bb72d3d082a45f9b505378eb45"))
    records=[dict(outcome="reply_unconfirmed",rounds=[hit]),
             dict(outcome="reply_unconfirmed",rounds=[lost]), dict(outcome="in_progress",rounds=[])]
    summary=match_summary(cases,records)
    assert (summary["matched"],summary["eligible"],summary["pending"],summary["played"]) == (1,3,3,2)
    assert summary["excluded"]=={"websocket_error":3} and summary["coverage"]["wer"]==2
    assert match_summary(cases,records[:2],stopped=True)["eligible"]==6


@pytest.mark.parametrize("changed,events,quiet,expected", [
    ({},[],9,True), ({"capture":"STOPPING"},[],9,False), ({"playedFrames":"120"},[],9,False),
    ({"observedMedia":"9"},[],9,False), ({},[dict(event="TTS_FIRST_AUDIO",record_seq=2)],9,False),
    ({},[dict(event="TTS_TEXT",record_seq=8)],9,False), ({},[],3,False)])
def test_stalled_first_audio_allows_handoff_only_after_silence(changed,events,quiet,expected):
    fields=dict(stage="interaction",lifecycle="ACTIVE",admitted="true",mic="READY",capture="CAPTURING",
                playback="IDLE",playedFrames="0",mediaWait="WAITING_FIRST_AUDIO",cloudBotVoice="false",
                acceptedMedia="10",observedMedia="10")
    last=dict(recording_end_reason="no_progress_timeout",idle_at_decision_seconds=20.2,
              last_seq_at_timeout=7,mic_quiet_at_timeout_seconds=quiet)
    assert voice.stalled_first_audio(dict(fields,**changed),last,events) == expected


@pytest.mark.parametrize("wrong_hash,late_final,expected", [(False,False,True),(True,False,False),(False,True,False)])
def test_output_joins_caption_and_player_only_with_scoped_prior_final(wrong_hash,late_final,expected):
    ident=dict(request_id="req",session_id="session",generation=8,run="run")
    def event(kind, turn, stamp, **fields):
        return dict(ident,event=kind,turn=turn,time="2026-12-05 12:01:"+stamp+" +0800",**fields)
    final=event("ASR_FINAL","user","03.100" if late_final else "01.000",text="长问句",utterance=31)
    text=event("TTS_TEXT","bot","01.100",text="正文",utterance=31)
    output=event("TTS_FIRST_OUTPUT",None,"02.229",output_epoch=7,utterance=32,record_seq=99)
    state=dict(stage="interaction",lifecycle="ACTIVE",playback="PLAYING",playedFrames="320",
               epoch="7",generation="8",sessionHash=device_hash("session"),requestHash=device_hash("req"),
               responseHash=device_hash("other" if wrong_hash else "bot"))
    link=OutputLinks([[final],[text,output]], [(device_ms(output)+12,state)]).resolve(output,{})
    assert bool(link) is expected
    if link:
        assert (link["asr_turn"],link["basis"],link["latency_ms"])==("user","playback_epoch_caption_hash",1229)


@pytest.mark.parametrize("spoken,old,new,expected",[
    ("碳水占多少合适","怎么搭配，碳水占多少合适","凌晨去机场如何约车","previous"),
    ("该怎么穿最近会挺多","冬天该怎么穿","最近会挺多，怎么排会","uncertain"),
    ("怎么预约","怎么预约","怎么预约","uncertain"),
    ("好的","好的","好的","uncertain"),
    ("凌晨去机场","怎么搭配","凌晨去机场怎么约车","current"),
])
def test_conservative_adjacent_assignment(spoken,old,new,expected):
    assert segment_origin(spoken,old,new,"zh",voice.normalized) == expected


def test_late_answer_moves_once_and_keeps_both_original_verdicts():
    wake=dict(request_id="r",generation=1)
    ident=dict(wake,session_id="s")
    first=dict(case_id="case",turn=1,expected_text="第一次安排去哪儿查",question_playback_completed=True,
               outcome="asr_body_missing",missing_asr_kind="empty_final",wake_event=wake)
    seg=dict(ident,turn="u",text="第一次安排去哪儿查",scope="本次请求",before_question=False)
    second=dict(case_id="case",turn=2,expected_text="核实电梯的步骤",question_playback_completed=True,
                outcome="reply_output_logged",tts_first_output=True,asr_turn="u",asr_segments=[seg],wake_event=wake)
    e=dict(ident,event="TTS_FIRST_OUTPUT",request_turn="u",output_epoch=4,record_seq=9)
    rows=[first,second]
    for repeat in range(2):
        reconcile_rounds(rows,[[dict(ident,event="ASR_FINAL",text="")],[e,e]],[[],[]],voice.normalized,score=lambda *args:{"wer":0})
        assert first["outcome"]=="reply_output_logged" and first["wer"]==0
        assert second["outcome"]=="reply_unconfirmed" and not second["tts_first_output"]
        assert second.get("wer") is None and first["attribution"]["reply_source_turns"]==[2]
        assert len(first["attribution"]["outputs"])==1
        assert first["window_result"]["outcome"]=="asr_body_missing"


def test_never_transfers_to_a_different_session_or_generation():
    wake=dict(request_id="r",generation=2)
    seg=dict(wake,session_id="new",turn="u",text="上一条独有问句",scope="本次请求",before_question=False)
    rows=[dict(case_id="c",turn=1,expected_text="上一条独有问句",wake_event=wake,question_playback_completed=True,
               outcome="asr_body_missing",missing_asr_kind="empty_final"),
          dict(case_id="c",turn=2,expected_text="下一条问题",wake_event=wake,question_playback_completed=True,
               outcome="reply_unconfirmed",asr_text=seg["text"],asr_segments=[seg])]
    reconcile_rounds(rows,[[dict(wake,session_id="old")],[]],[[],[]],voice.normalized)
    assert rows[0]["attribution"]["status"]=="empty_in_window"
    assert not rows[0].get("asr_text")


@pytest.mark.parametrize("override", [{}, {"requestId": "foreign"}, {"observedAtMillis": 9},
                                       {"isFinal": False}, {"interrupted": True}, {"text": None}])
def test_empty_asr_dump_scoped_to_current_question(override):
    row = dict(recordType="asr", isFinal=True, text="", sessionId="s", turn="u", requestId="r",
               generation=3, observedAtMillis=10)
    event = voice.dump_final_event(json.dumps(dict(row, **override)), dict(request_id="r", generation=3), 10)
    assert bool(event) == (not override)
    if event:
        assert event["text"] == "" and "latency_ms" not in event


def test_live_dump_requires_current_output_and_unique_question(monkeypatch):
    row = dict(recordType="asr", isFinal=True, text="最近行情", sessionId="s", turn="u", requestId="r",
               generation=3, observedAtMillis=11, revision="1")
    wake = dict(request_id="r", generation=3)
    output = dict(wake, event="TTS_FIRST_OUTPUT", session_id="s", request_turn="u", observed_at_ms=12)
    stream = SimpleNamespace(items=[], condition=Condition(), file_keys=set())
    monkeypatch.setattr(voice, "shell_bytes", lambda *a, **kw: json.dumps(row))
    def poll(previous="某个别的问题"):
        voice.recover_reply_events(stream, None, wake, 10, set(), "帮我看看最近行情", previous)
    poll()
    assert not stream.items
    stream.items.append(output)
    poll("最近行情怎么样")
    assert stream.items == [output]
    poll()
    poll()
    assert len(stream.items) == 2 and "latency_ms" not in stream.items[1]
    native = dict(stream.items[1], run="run", record_seq=99, capture_source="aisf_file")
    assert list(voice.final_groups([*stream.items, native])) == [[native]]


def test_recover_missing_segment_from_continuous_monitor():
    wake = dict(run="run", generation=3, request_id="r")
    base = dict(wake, session_id="s", time="2026-12-05 14:25:04.469 +08:00")
    first = dict(base, record_seq=10, turn="u1", event="ASR_FINAL", complete=True, text="前半句")
    second = dict(first, record_seq=11, turn="u2", text="后半句")
    output = dict(base, record_seq=12, event="TTS_FIRST_OUTPUT", request_turn="u2",
                  basis="asr_final_to_first_output", status="measured", latency_ms=1219)
    stream = SimpleNamespace(items=[first, output], condition=Condition(), file_keys=set())
    candidates = [first, second, second, dict(second, record_seq=13, request_id="other"),
                  dict(second, record_seq=14, time="2026-12-05 14:24:00.000 +08:00"),
                  dict(second, record_seq=15, turn="prior")]
    voice.recover_monitor_records(stream, candidates, wake, 1796451904000, {("s", "turn", "prior")})
    assert [e["record_seq"] for e in stream.items] == [10, 12, 11]
    result = dict(voice.evidence(stream.items, "前半句后半句", wake, True), wake_event=wake)
    assert result["tts_first_output"] and result["asr_turn"] == "u2"
    voice.record_window_asr(result, stream.items, 0, "前半句后半句")
    assert result["asr_text"] == "前半句后半句"


def test_last_completed_segment_identifies_reply_without_collapsing_two_latencies():
    wake = dict(request_id="r", generation=3)
    base = dict(wake, session_id="s")
    rows = []
    for i, text in enumerate(["第一句", "第二句"], 1):
        turn = f"u{i}"
        rows.append(dict(base, event="ASR_FINAL", turn=turn, utterance=i, text=text, complete=True))
        rows.append(dict(base, event="TTS_FIRST_OUTPUT", request_turn=turn, utterance=i,
                         latency_ms=100*i, basis="asr_final_to_first_output"))
    assert not voice.evidence(rows, "第一句第二句", wake, True)["tts_first_output"]
    selected = voice.evidence(rows, "第一句第二句", wake, True, dict(session_id="s", asr_turn="u2"))
    assert selected["tts_first_output"] and selected["asr_turn"] == "u2"
    assert not selected.get("tts_log_latency_ms")
    selected["wake_event"] = wake
    voice.record_window_asr(selected, rows, 0, "第一句第二句")
    assert selected["asr_text"] == "第一句第二句"


@pytest.mark.parametrize("change", ["", "pending", "foreign", "new_output", "early_snapshot", "old_stop"])
def test_interrupted_reply_can_release_after_empty_and_input_ready(change):
    fields = dict(voice.FOLLOWUP_FIELDS, stage="interaction", device="READY", cloudBotVoice="false",
                  mediaWait="NOT_WAITING", activeRole="null", playedFrames="0")
    wake = dict(request_id="r", generation=3)
    events = [dict(wake, event="INTERRUPT_STOPPED", observed_at_ms=10),
              dict(wake, event="ASR_FINAL", text="", complete=True, observed_at_ms=12)]
    if change == "pending":
        fields["responsePending"] = "true"
    if change == "foreign":
        events[1]["request_id"] = "other"
    if change == "new_output":
        events.append(dict(wake, event="TTS_FIRST_OUTPUT", observed_at_ms=13))
    ready = voice.listening_after_interrupted_reply(events, wake, set(), 11 if change == "old_stop" else 9,
                                                     fields, 11 if change == "early_snapshot" else 14)
    assert bool(ready) == (not change)


def presentation(phase):
    state = "LISTENING" if phase == "FOLLOW_UP" else phase
    return DialogueMonitor.parse_event(f"12-03 20:01:01.000 51 120 I VoiceCore: presentation state={state} phase={phase} revision=2")


@pytest.mark.parametrize("invalid", [None, "responseHash", "sessionHash", "requestHash", "utterance", "excluded"])
def test_unlabelled_output_matches_current_bot_caption_only(continuation, invalid):
    events, history = continuation
    final, _, output = events
    caption = dict(final, event="TTS_TEXT", turn="bot", complete=False, text="回复")
    state = dict(history[-1][1])
    for field, value in (("sessionHash", "s"), ("requestHash", "r"), ("responseHash", "bot")):
        state[field] = "sha256_" + hashlib.sha256(value.encode()).hexdigest()[:32]
    if invalid == "utterance":
        caption["utterance"] += 1
    elif invalid in state:
        state[invalid] = "none"
    excluded = {voice.utterance_key(caption)} if invalid == "excluded" else set()
    proof = {}
    _, _, activity = voice.body_playback_evidence([final, caption, output], dict(request_id="r", generation=3),
        excluded, 1000, state, 6000, [], association=proof)
    assert bool(activity) == (invalid is None)
    assert proof.get("asr_turn") == ("u" if invalid is None else None)
    assert output.get("latency_ms") is None


@pytest.mark.parametrize("change", ["partial_text", "frames", "media", "new_epoch", "busy", "mic"])
def test_five_seconds_since_last_reply_activity(monkeypatch, change):
    clock = [0.0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    quiet = voice.ReplyQuietWindow()
    common = dict(request_id="r", session_id="s", utterance=2, time="1970-01-01 00:00:01.500 +00:00")
    output = dict(common, event="TTS_FIRST_OUTPUT", request_turn="u", output_epoch=4)
    events = [dict(common, event="ASR_FINAL", turn="u", text="正文"), output]
    fields = dict(stage="interaction", lifecycle="ACTIVE", admitted="true", mic="READY", generation="3",
                  playback="IDLE", epoch="4", acceptedMedia="10", observedMedia="10", playedFrames="80")
    def check(now, signals=()):
        clock[0] = now
        return voice.body_playback_decision(events, dict(request_id="r", generation=3), (), 1000,
                                            fields, 7000, signals, quiet)
    assert not check(10)[0]
    assert not check(14.999)[0]
    if change == "partial_text":
        events.append(dict(common, event="TTS_TEXT", complete=False, text="还有", record_seq=4))
    elif change == "frames":
        fields["playedFrames"] = "81"
    elif change == "media":
        fields.update(acceptedMedia="11", observedMedia="11")
    elif change == "new_epoch":
        fields["epoch"] = "5"
        events.append(dict(output, output_epoch=5, time="1970-01-01 00:00:02.000 +00:00"))
    else:
        fields.update({"mic": "NOT_READY"} if change == "mic" else {"playback": "PLAYING"})
        assert not check(15)[0]
        fields.update(mic="READY", playback="IDLE")
    assert not check(15)[0]
    events.extend(events[:])  # Both collectors can report the same evidence.
    assert not check(19.999)[0]
    ready, reason = check(20)
    assert ready and "推定播完" in reason
    # A late unowned output invalidates an already qualified turn at pre-play recheck.
    events.append(dict(output, request_turn=None, time="1970-01-01 00:00:04.000 +00:00"))
    assert not check(21)[0]
    assert not check(28)[0]


def test_completed_does_not_wait_for_subtitle_or_timer():
    common = dict(request_id="r", session_id="s", utterance=1, time="1970-01-01 00:00:01.500 +00:00")
    events = [dict(common, event="ASR_FINAL", text="正文", turn="u"),
              dict(common, event="TTS_FIRST_OUTPUT", request_turn="u", output_epoch=4)]
    fields = dict(stage="interaction", lifecycle="ACTIVE", mic="READY", admitted="true",
                  generation="3", playback="IDLE", epoch="4")
    quiet = voice.ReplyQuietWindow()
    ready, reason = voice.body_playback_decision(events, dict(request_id="r", generation=3), set(), 1000,
                                                fields, 2200, [(2000, "COMPLETED")], quiet)
    assert ready and "COMPLETED" in reason and quiet.since is None


@pytest.fixture
def continuation():
    common = dict(session_id="s", request_id="r", generation=3, run="run",
                  time="1970-01-01 00:00:01.500 +00:00", utterance=10)
    final = dict(common, event="ASR_FINAL", turn="u", text="正文")
    first = dict(common, event="TTS_FIRST_OUTPUT", request_turn="u", output_epoch=694,
                 time="1970-01-01 00:00:02.000 +00:00", latency_ms=500, basis="asr_final_to_first_output")
    second = dict(first, time="1970-01-01 00:00:04.000 +00:00", request_turn=None,
                  utterance=11, output_epoch=695, latency_ms=None)
    state = dict(stage="interaction", generation="3", lifecycle="ACTIVE", admitted="true", mic="READY",
                 playback="IDLE", acceptedMedia="646", observedMedia="646", playedFrames="100", epoch="694",
                 sessionHash="sha256_session", requestHash="sha256_request", responseHash="sha256_response",
                 windowStart="958", flush="635")
    drained = dict(state, epoch="695", acceptedMedia="1272", observedMedia="1272", playedFrames="250240")
    return [final, first, second], [(2500, state), (4200, dict(drained, playback="PLAYING")), (6000, drained)]


def test_continuation_restarts_timer_and_preserves_first_latency(continuation, monkeypatch):
    events, history = continuation
    wake = dict(request_id="r", generation=3)
    quiet = voice.ReplyQuietWindow()
    clock = [0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    def check(rows, samples):
        ms, state = samples[-1]
        return voice.body_playback_decision(rows, wake, (), 1000, state, ms, (), quiet, interactions=samples)
    assert not check(events[:2], history[:1])[0]
    clock[0] = 4
    assert not check(events, history[:2])[0]
    clock[0] = 7
    assert not check(events, history)[0]
    clock[0] = 11.999
    assert not check(events, history)[0]
    clock[0] = 12
    ready, why = check(events, history)
    assert ready and "694→695" in why and "5 秒" in why
    assert voice.evidence(events, "正文", wake, require_identity=True)["tts_log_latency_ms"] == 500
    assert events[-1]["request_turn"] is None


@pytest.mark.parametrize("changed", ["responseHash", "windowStart", "flush", "sessionHash", "requestHash",
                                     "new_input", "interrupt", "new_session", "different_owner", "missing_anchor",
                                     "missing_hash", "playback_stopped", "stage", "no_anchored_output"])
def test_unowned_output_cannot_cross_boundaries(continuation, changed):
    events, history = continuation
    signals = []
    if changed in ("new_input", "interrupt"):
        name = "ASR_FIRST_TEXT" if changed == "new_input" else "INTERRUPT_STOPPED"
        events.append(dict(events[0], event=name, turn="u2", time="1970-01-01 00:00:03.000 +00:00"))
    elif changed == "new_session":
        events[-1]["session_id"] = "s2"
    elif changed == "different_owner":
        events[-1]["request_turn"] = "other"
    elif changed == "missing_anchor":
        history.pop(0)
    elif changed == "no_anchored_output":
        events.pop(1)
    elif changed == "missing_hash":
        for _, state in history:
            state.pop("responseHash")
    elif changed == "playback_stopped":
        signals.append((3000, "STOPPED"))
    else:
        # Even a transient change that reverts by drain time cancels inheritance.
        history.insert(1, (3200, dict(history[0][1], **{changed: "other"})))
    ready, _, activity = voice.body_playback_evidence(events, dict(request_id="r", generation=3), (), 1000,
                                                      history[-1][1], 6000, signals, history)
    assert not ready and activity is None


@pytest.mark.parametrize("change", ["none", "time", "input", "stop", "window", "session", "watermark",
                                     "anchor", "previous_text", "late_audio", "busy"])
def test_only_release_next_question_after_unowned_tail(continuation, monkeypatch, change):
    events, history = continuation
    final, first, last = events
    final["text"] = "处理营销数据"
    first["request_turn"] = None
    earlier = dict(final, event="TTS_TEXT", turn="first", text="帮您处理", complete=True)
    later = dict(last, event="TTS_TEXT", turn="second", text="暂时无法操作", complete=True,
                 utterance=33, time="1970-01-01 00:00:03.900 +00:00")
    events.extend((earlier, later))
    digest = lambda text: "sha256_" + hashlib.sha256(text.encode()).hexdigest()[:32]
    for _, f in history:
        f.update(sessionHash=digest("s"),requestHash=digest("r"),
                 responseHash=digest("first" if f["epoch"]=="694" else "second"))
    ref=("请帮我处理营销数据","明天几点出发")
    if change=="input":
        events.append(dict(final,event="ASR_FIRST_TEXT",time="1970-01-01 00:00:03.000 +00:00"))
    if change=="late_audio":
        events.append(dict(last,event="TTS_FIRST_AUDIO",time="1970-01-01 00:00:04.990 +00:00"))
    if change=="anchor":
        earlier["utterance"]=99
    if change=="stop":
        history.insert(1,(3300,dict(history[0][1],stage="stop_requested")))
    if change=="window":
        history.insert(1,(3300,dict(history[0][1],windowStart="1100")))
    if change=="session":
        history[-1][1]["sessionHash"]=digest("another")
    if change=="watermark":
        history[-1][1]["observedMedia"]="1"
    if change=="previous_text":
        ref=(ref[0],final["text"])
    quiet=voice.ReplyQuietWindow()
    wall,state=history[-1]
    clock=[0.]
    monkeypatch.setattr(voice.time,"monotonic",lambda:clock[0])
    for seconds in (0.,4.99,5.):
        clock[0]=seconds
        if change=="busy" and seconds==5.:
            state["playedFrames"]="302000"
        proof={}
        ok,_=voice.body_playback_decision(events,dict(request_id="r",generation=3),set(),1000,state,wall,[],
                quiet,interactions=history,association=proof,handoff_reference=ref if change!="time" else None)
        assert ok == (change=="none" and seconds==5.)
        assert set(proof) <= {"handoff_only"}
        if ok:
            assert proof["handoff_only"] and last.get("latency_ms") is None


@pytest.mark.parametrize("source", ["logcat", "device_file"])
def test_case_runner_passes_continuation_evidence_to_preplay_check(tmp_path, monkeypatch, continuation, source):
    events, history = continuation
    monitor = SimpleNamespace(items=[], adb=object(), condition=Condition(), check_live=lambda: None)
    monitor.mark = lambda: len(monitor.items)
    wake = dict(event="WAKE_ACCEPTED", generation=3, request_id="r", device_pid=51,
                time="1970-01-01 00:00:00.000 +00:00")
    lines = []
    monkeypatch.setattr(voice, "shell_bytes", lambda *a, **k: "1000" if a[1] == "date +%s%3N"
                        else "\n".join(["8000", *lines]))
    clock = [10.0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    def capture(args, case, index, path, seen, strict, before_wake, **kw):
        kw["before_question"](wake)
        if kw["row"].turn == 1:
            monitor.items.extend(events)
            for ms, state in history:
                text = " ".join(f"{k}={v}" for k, v in state.items())
                if source == "device_file":
                    lines.append(f"{ms} date INFO 51-2 AISF_INTERACTION: {text}")
                else:
                    stamp = f"01-01 00:00:{ms//1000:02d}.{ms%1000:03d}"
                    monitor.items.append(DialogueMonitor.parse_event(f"{stamp} 51 2 I AISF_INTERACTION: {text}"))
            assert kw["next_phase"](events) == "等待追问窗口"
            clock[0] += 5.0
            assert kw["next_phase"](events) == "可追问"
        return dict(outcome="reply_output_logged", question_playback_completed=True, wake_event=wake)
    monkeypatch.setattr(voice, "capture_case", capture)
    rows = [DialogueRound(i, "正文", i, {}) for i in (1, 2)]
    result = voice.capture_multi(SimpleNamespace(), DialogueCase("c", rows), 1, tmp_path, set(), monitor, None)
    assert result["played_rounds"] == 2
    assert "694→695" in result["rounds"][0]["followup_basis"]
    assert result["rounds"][0]["followup_device_state"]["playback_estimated"]


@pytest.mark.parametrize("signal,changes,extra,ready", [
    ("COMPLETED", {}, [], True), ("MEDIA_END", {}, [], True), (None, {}, [], False),
    ("MEDIA_END", {"observedMedia": "9"}, [], False), ("COMPLETED", {"mic": "UNKNOWN"}, [], False),
    ("COMPLETED", {"epoch": "5"}, [], False), ("COMPLETED", {}, [(2100, "FIRST_OUTPUT")], False),
    ("COMPLETED", {"generation": "2"}, [], False), ("COMPLETED", {}, [(1950, "FAILED")], False),
])
def test_local_input_and_owned_media_end(signal, changes, extra, ready):
    fields = dict(stage="interaction", generation="3", lifecycle="ACTIVE", admitted="true", mic="READY",
                  playback="IDLE", epoch="4", acceptedMedia="10", observedMedia="10", playedFrames="80",
                  semantic="SPEAKING", responsePending="true", sync="SUSPECT")
    fields.update(changes)
    common = dict(session_id="s", request_id="r", utterance=2, time="1970-01-01 00:00:01.500 +00:00")
    events = [dict(common, event="ASR_FINAL", text="正文", turn="u"), dict(common, event="TTS_FIRST_OUTPUT",
              output_epoch=4, request_turn="u"), dict(common, event="TTS_TEXT", text="答复", complete=True)]
    signals = ([(2000, signal)] if signal else []) + extra
    def decision():
        return voice.body_playback_decision(events, dict(request_id="r", generation=3), set(), 1000,
                                            fields, 2200, signals)[0]
    assert decision() is ready
    events.append(dict(events[1], time="1970-01-01 00:00:02.100 +00:00", request_turn=None))
    assert not decision()


def test_reply_anchor_excludes_previous_turn_and_wake_output():
    common = dict(request_id="r", session_id="s", utterance=2, time="1970-01-01 00:00:01.500 +00:00")
    final = dict(common, event="ASR_FINAL", text="正文")
    out = dict(common, event="TTS_FIRST_OUTPUT")
    def anchor(events, floor=1000, excluded=()):
        return voice.latest_body_reply_ms(events, {"request_id": "r"}, excluded, floor)
    assert anchor([out, final]) == 1500
    assert not anchor([out, final], floor=2000)
    assert not anchor([out, final], excluded={("s", 2)})
    assert not anchor([out, dict(final, text="小翼管家")])
    assert not anchor([dict(out, request_turn="other"), final])
    assert not anchor([dict(out, request_id="other"), final])


@pytest.mark.parametrize("close, count, live", [(False, 3, False), (False, 3, True), (True, 1, False)])
def test_one_wake_per_case_and_scoped_turn_windows(tmp_path, monkeypatch, close, count, live):
    monitor = SimpleNamespace(items=[], adb=object(), condition=Condition(), check_live=lambda: None)
    monitor.mark = lambda: len(monitor.items)
    ready = "lifecycle=ACTIVE mic=READY admitted=true epoch=4 playback=IDLE semantic=SPEAKING"
    def shell(adb, cmd, **kw):
        if cmd == "date +%s%3N" or live:
            return "1000"
        return ("1950 stamp INFO 51-1 VoicePlayback: status=COMPLETED generation=3\n"
                "2000 stamp INFO 51-1 AISF_INTERACTION: stage=interaction generation=3 " + ready)
    monkeypatch.setattr(voice, "shell_bytes", shell)
    wake = dict(event="WAKE_ACCEPTED", request_id="same", device_pid=51, generation=3,
                time="1970-01-01 00:00:00.700 +00:00")
    rows = [DialogueRound(i, f"question {i}", i, {}) for i in (1, 2, 3)]
    calls = []

    def capture(args, case, index, path, seen, strict, before_wake, **kw):
        row = kw["row"]
        assert kw["close_at_end"] == (row.turn == len(case.rounds))
        calls.append((row.turn, kw["inherited_wake"], bool(before_wake)))
        if before_wake:
            before_wake()
        excluded = kw["before_question"](wake)
        assert excluded == {("s", "turn", f"u{i}") for i in range(1, row.turn)} | {
            ("s", i) for i in range(1, row.turn)}
        common = dict(request_id="same", session_id="s", utterance=row.turn, time="1970-01-01 00:00:01.500 +00:00")
        monitor.items.extend([dict(common, event="ASR_FINAL", text="hello", turn=f"u{row.turn}"),
                              dict(common, event="TTS_TEXT", complete=True, text="answer"),
                              dict(common, event="TTS_FIRST_OUTPUT", output_epoch=4, request_turn=f"u{row.turn}"),
                              presentation("THINKING"), presentation("FOLLOW_UP")])
        if live:
            monitor.items.append(DialogueMonitor.parse_event(
                "01-01 00:00:01.950 51 120 I VoicePlayback: status=COMPLETED generation=3"))
            monitor.items.append(DialogueMonitor.parse_event(
                "01-01 00:00:02.000 51 120 I AISF_INTERACTION: stage=interaction generation=3 " + ready))
        if close:
            monitor.items.append(dict(event="round_finished", device_pid=51))
        return dict(outcome="reply_output_logged", question_playback_completed=True,
                    wake_event=wake, wake_accepted=True if before_wake else None)
    monkeypatch.setattr(voice, "capture_case", capture)
    result = voice.capture_multi(SimpleNamespace(), DialogueCase("c", rows), 1, tmp_path, set(), monitor, lambda: None)
    assert calls == [(1, None, True), (2, wake, False), (3, wake, False)][:count]
    assert result["played_rounds"] == count
    assert (result["outcome"] == "followup_not_run") == close


@pytest.mark.parametrize("floor, excluded, expected", [(1000, set(), 1), (2000, set(), 0), (1000, {("s", "turn", "u")}, 0)])
def test_file_recovery_is_scoped_and_deduplicated(tmp_path, monkeypatch, floor, excluded, expected):
    import json
    from echo_eval.runner.voice_state import CaseTimingStream

    event = dict(event="TTS_FIRST_OUTPUT", run="r", record_seq=9, request_id="right", session_id="s",
                 time="1970-01-01 00:00:01.500 +00:00", request_turn="u")
    payload = "\n".join("3000 date INFO 51-1 AISF_VOICE_TIMING: " + json.dumps(row)
                        for row in (event, dict(event, request_id="other", record_seq=10)))
    monkeypatch.setattr(voice, "shell_bytes", lambda *a, **k: payload)
    stream = CaseTimingStream(None, tmp_path)
    for _ in range(2):
        voice.recover_reply_events(stream, None, dict(request_id="right"), floor, excluded)
    assert len(stream.items) == expected
    if expected:
        assert stream.items[0]["capture_source"] == "aisf_file"


@pytest.mark.parametrize("capture, finished, expected", [("yes 58 51 68345", False, "follow_up_ready"),
                                                          ("", False, "no_progress_timeout"),
                                                          ("yes 58 51 68345", True, "session_finished")])
def test_empty_final_uses_live_capture_and_session_boundary(monkeypatch, capture, finished, expected):
    clock = [0.0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(voice.time, "sleep", lambda n: clock.__setitem__(0, clock[0] + n))
    monkeypatch.setattr(voice, "shell_bytes", lambda *a, **k: capture)
    events = [dict(event="ASR_FINAL", text="", request_id="r", session_id="s", turn="u", record_seq=12)]
    if finished:
        events.append(dict(event="round_finished", device_pid=51))
    result, _ = voice.wait_for_reply(SimpleNamespace(items=events, check_live=lambda: None), 0, "question",
                                     {"request_id": "r"}, object(), 51, {}, 10, 180, lambda _: None,
                                     require_identity=True, next_phase=lambda: "等待追问窗口", idle={"last": 0.0})
    assert result == expected
    if result == "follow_up_ready":
        assert clock[0] == 2


def test_stale_followup_and_active_track():
    assert follow_status([presentation("FOLLOW_UP")], 51, False) != "可追问"
    row = "  69 no 51 233 44 I 0x209 00000001 00000001 16000 11 10 1 -11 0 0 0 00249291 1296 0 f 429432 1071 78.6 k"
    assert drained_tracks(row, 51) == {("69", "233"): "00249291"}
    assert drained_tracks(row.replace("1296 0 f", "1296 25 f"), 51) is None


def test_unanswered_turn_requires_capture_and_no_pending_media():
    fields = dict(voice.FOLLOWUP_FIELDS, stage="interaction", device="READY", activeRole="null",
                  mediaWait="NOT_WAITING", cloudBotVoice="false", playedFrames="0", responsePending="true")
    assert voice.listening_without_reply(fields)
    assert voice.listening_without_reply(dict(fields, activeRole="bot"))
    for key, value in (("mediaWait", "WAITING_MORE_MEDIA"), ("activeRole", "user"), ("playedFrames", "1600"),
                       ("capture", "UNKNOWN"), ("sync", "SUSPECT"), ("device", "BUFFERING")):
        assert not voice.listening_without_reply(dict(fields, **{key: value}))


def test_backchannel_keeps_only_the_prior_drained_output():
    previous = dict(local_playback_drained_positions=[["59", "81", "01812F80"]], local_output_epoch=457)
    fields = dict(voice.FOLLOWUP_FIELDS, stage="interaction", device="BUFFERING", epoch="457",
                  captureReleased="false", cloudBotVoice="false", activeRole="null",
                  mediaWait="WAITING_MORE_MEDIA", responsePending="true")
    events = [dict(event="ASR_FINAL", complete=True, suppressed="backchannel")]
    assert voice.backchannel_on_previous_output(fields, previous, events)
    assert voice.backchannel_on_previous_output(dict(fields, activeRole="bot"), previous, events)
    for key, value in (("epoch", "458"), ("playback", "PLAYING"), ("semantic", "THINKING"),
                       ("activeRole", "user"), ("cloudBotVoice", "true"), ("mediaWait", "WAITING_FIRST_AUDIO")):
        assert not voice.backchannel_on_previous_output(dict(fields, **{key: value}), previous, events)
    assert not voice.backchannel_on_previous_output(fields, previous, events + [dict(event="TTS_FIRST_AUDIO")])
    assert not voice.backchannel_on_previous_output(fields, previous, [dict(event="ASR_FINAL", complete=True)])


def test_device_rejection_requires_explicit_suppression_without_a_valid_final():
    wake = dict(request_id="r")
    reject = dict(request_id="r", session_id="s", turn="u-bc-00000001", event="ASR_FINAL",
                  complete=True, suppressed="backchannel", text="嗯（backchannel拒识）")
    def evidence(events):
        return voice.evidence(events, "原问句", wake, require_identity=True)
    assert evidence([reject])["missing_asr_kind"] == "backchannel_rejected"
    empty = dict(reject, turn="u", suppressed=False, text="")
    assert evidence([empty])["missing_asr_kind"] == "empty_final"
    assert evidence([reject, dict(empty, text="原问句")])["asr_text"] == "原问句"
    assert evidence([dict(reject, request_id="other")]).get("missing_asr_kind") != "backchannel_rejected"


@pytest.mark.parametrize("phase_ms,mic_active", [(22500, False), (3500, True), (3500, False)])
@pytest.mark.parametrize("override", [{}, {"mediaWait":"WAITING_MORE_MEDIA"},
    {"semantic":"SPEAKING"}, {"playback":"PLAYING"}, {"cloudBotVoice":"true"}])
def test_recheck_unanswered_timeout_before_playback(tmp_path, monkeypatch, override, phase_ms, mic_active):
    clock = [30.]
    class ClockCondition(Condition):
        def wait(self, timeout=None):
            clock[0] += timeout or 1
    monitor = SimpleNamespace(items=[], adb=object(), condition=ClockCondition(), check_live=lambda: None)
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(voice, "read_players", lambda *_: {7: ("started" if clock[0] < 33 else "paused", None)})
    monitor.mark = lambda: len(monitor.items)
    fields = dict(voice.FOLLOWUP_FIELDS, stage="interaction", generation="3", device="READY",
                  mediaWait="NOT_WAITING", playedFrames="0", activeRole="bot", cloudBotVoice="false",
                  responsePending="true")
    fields.update(override)
    text = " ".join(f"{key}={value}" for key, value in fields.items())
    def shell(adb, cmd, **kw):
        if cmd == "date +%s%3N":
            return "1000"
        return ("23000\n3000 stamp INFO 51-1 AISF_INTERACTION: " + text +
                f"\n{phase_ms} stamp INFO 51-1 VoiceCore: snapshot lifecycle=ACTIVE phase=LISTENING")
    monkeypatch.setattr(voice, "shell_bytes", shell)
    monkeypatch.setattr(voice, "mic_capture_active", lambda *_: mic_active)
    monkeypatch.setattr(voice, "close_session", lambda *a: {"ok": True})
    wake = dict(event="WAKE_ACCEPTED", request_id="r", device_pid=51, generation=3)
    def capture(args, case, index, path, seen, strict, before_wake, **kw):
        kw["before_question"](wake)
        if kw["row"].turn == 2 and override.get("playback") == "PLAYING":
            assert clock[0] >= 33
        monitor.items.append(dict(event="ASR_FINAL", request_id="r", text="正文", turn="u"))
        return dict(outcome="reply_unconfirmed", wake_event=wake, question_playback_completed=True,
                    asr_text="正文", recording_end_reason="no_progress_timeout", last_progress_monotonic=0)
    monkeypatch.setattr(voice, "capture_case", capture)
    rows = [DialogueRound(i, "正文", i, {}) for i in (1, 2)]
    c = voice.capture_multi(SimpleNamespace(), DialogueCase("c", rows), 1, tmp_path, set(), monitor, None)
    assert c["played_rounds"] == 2
    assert c["rounds"][0]["outcome"] == "reply_unconfirmed"


def test_empty_final_rechecks_capture_after_cached_confirmation_expires(tmp_path, monkeypatch):
    monitor = SimpleNamespace(items=[], adb=object(), condition=Condition(), check_live=lambda: None)
    monitor.mark = lambda: len(monitor.items)
    fields = dict(voice.FOLLOWUP_FIELDS, stage="interaction", generation="3", device="READY",
                  mediaWait="NOT_WAITING", playedFrames="0", activeRole="null", cloudBotVoice="false")
    text = " ".join(f"{key}={value}" for key, value in fields.items())
    def shell(adb, cmd, **kw):
        if cmd == "date +%s%3N":
            return "1000"
        if "media.audio_flinger" in cmd:
            return "yes 4 51"
        return "14000\n3000 stamp INFO 51-1 AISF_INTERACTION: " + text
    monkeypatch.setattr(voice, "shell_bytes", shell)
    wake = dict(event="WAKE_ACCEPTED", request_id="r", device_pid=51, generation=3)
    def capture(args, case, index, path, seen, strict, before_wake, **kw):
        kw["before_question"](wake)
        monitor.items.append(dict(event="ASR_FINAL", request_id="r", text="", record_seq=4))
        return dict(outcome="asr_body_missing", wake_event=wake, question_playback_completed=True,
                    empty_ready_at=voice.time.monotonic()-8, empty_record_seq=4, last_progress_monotonic=0)
    monkeypatch.setattr(voice, "capture_case", capture)
    rows = [DialogueRound(i, "问句", i, {}) for i in (1, 2)]
    c = voice.capture_multi(SimpleNamespace(), DialogueCase("c", rows), 1, tmp_path, set(), monitor, None)
    assert c["played_rounds"] == 2
    assert "开播前复核" in c["rounds"][0]["followup_basis"]


@pytest.mark.parametrize("audible_until,limit,moving,expected,seconds", [
    (0, 180, False, "no_progress_timeout", 20),
    (32, 180, False, "no_progress_timeout", 20),
    (32, 15, False, "playback_timeout", 15),
    (100, 45, True, "playback_timeout", 45),
])
def test_reply_idle_watchdog(monkeypatch, audible_until, limit, moving, expected, seconds):
    clock = [0.0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(voice.time, "sleep", lambda n: clock.__setitem__(0, clock[0] + n))
    monkeypatch.setattr(voice, "read_players", lambda *_: {1: ("started", "new")})
    common = dict(session_id="s", request_id="w", utterance=1)
    final = dict(common, event="ASR_FINAL", text="hello", turn="u")
    output = dict(common, event="TTS_FIRST_OUTPUT", request_turn="u")

    class Stream:
        def check_live(self):
            pass

        @property
        def items(self):
            # Repeating the same log record or player state is not progress.
            return [final, output] + [dict(final, record_seq=i) for i in range(int(clock[0]))]

    levels = SimpleNamespace(mark=lambda: 0, status=lambda _: (
        bool(audible_until), max(0.0, clock[0] - audible_until)))
    idle = dict(last=0.0, source="start")
    def tracks(*args):
        frame = 1 + int(clock[0]) if moving else 1
        return f"69 yes 5 233 44 I 0x209 00000001 00000001 16000 11 10 1 -11 0 0 0 {frame:08x} 1296 25 f 0 0 0"
    monkeypatch.setattr(voice, "audio_track_dump", tracks)
    end, _ = voice.wait_for_reply(Stream(), 0, "hello", {"request_id": "w"}, None,
                                  5, {}, 10, limit, lambda _: None, levels, True, idle=idle)
    assert end == expected and clock[0] == seconds
    if moving:
        assert idle["source"] == "S50 音轨播放位置前进"


@pytest.mark.parametrize("speaking_until, end_at", [(0, 7), (12, 20)])
def test_local_drain_requires_stable_empty_frames_after_reply(monkeypatch, speaking_until, end_at):
    clock = [0.0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(voice.time, "sleep", lambda n: clock.__setitem__(0, clock[0] + n))
    monkeypatch.setattr(voice, "read_players", lambda *_: {1: ("started", "new")})
    def positions(*args, **kwargs):
        if clock[0] == 3:
            return None  # More audio arrived during a gap.
        frame = 10 if clock[0] < 5 else 20
        return [["2", "7", frame]]
    monkeypatch.setattr(voice, "local_output_positions", positions)
    stem = dict(session_id="s", request_id="w", utterance=1)
    events = [dict(stem, event="ASR_FINAL", text="hello", turn="u"),
              dict(stem, event="TTS_FIRST_OUTPUT", request_turn="u")]
    stream = SimpleNamespace(items=events, check_live=lambda: None)
    levels = SimpleNamespace(mark=lambda: 0, status=lambda _: (True, clock[0]))
    idle = dict(last=0.0, source="start")
    end, _ = voice.wait_for_reply(stream, 0, "hello", {"request_id": "w"}, None,
                                  5, {}, 30, 180, lambda _: None, levels, True,
                                  next_phase=(lambda *_: "设备仍在思考或播报" if clock[0] < speaking_until
                                              else "等待追问窗口") if speaking_until else None,
                                  idle=idle)
    assert end == ("no_progress_timeout" if speaking_until else "local_playback_drained")
    assert clock[0] == end_at
    assert idle.get("drained_positions") == (None if speaking_until else [["2", "7", 20]])


@pytest.mark.parametrize("epoch, state, drain, expected", [
    (7, "IDLE", "", True), (7, "IDLE", "drained=true", True), (7, "IDLE", "drained=false", False),
    (8, "IDLE", "drained=true", False), (7, "PLAYING", "drained=true", False),
])
def test_local_idle_with_pending_reply(monkeypatch, epoch, state, drain, expected):
    fields = (f"stage=interaction generation=3 epoch={epoch} lifecycle=ACTIVE admitted=true "
              f"playback={state} {drain} responsePending=true playedFrames=32000 capture=CAPTURING mic=READY")
    def shell(adb, command, timeout):
        if "media.audio_flinger" in command:
            return ""
        return "10000\n9500 stamp INFO 51-7 AISF_INTERACTION: " + fields

    monkeypatch.setattr(voice, "shell_bytes", shell)
    positions = voice.local_output_positions(object(), 51, require_capture=True, output_epoch=7, generation=3)
    assert bool(positions) is expected


def test_explicit_output_uses_latest_cumulative_revision_without_changing_raw_segments():
    wake = dict(request_id="r", session_id="s", generation=7, run="a")
    first = dict(wake, event="ASR_FINAL", turn="u", complete=True, utterance=6, text_id=18,
                 record_seq=51, revision="10", text="怎么选？")
    last = dict(first, text_id=19, record_seq=52, revision="11", text="怎么选？适合什么口味？")
    out = dict(wake, event="TTS_FIRST_OUTPUT", request_turn="u", record_seq=56, utterance=6)
    expected = last["text"]
    events = [last, first, out]
    row = voice.evidence(events, expected, wake, True)
    assert row["tts_first_output"] and row["asr_text"] == expected and not row["reply_text"]
    row["wake_event"] = wake
    voice.record_window_asr(row, events, 0, expected)
    assert len(row["asr_segments"]) == 2 and row["asr_text"] == expected
    for changes in (dict(text="另一个问句"), dict(utterance=7), dict(record_seq=57), dict(revision="10"),
                    dict(revision=None), dict(gap=True), dict(interrupted=True)):
        assert not voice.evidence([first, dict(last, **changes), out], expected, wake, True)["tts_first_output"]
    assert not voice.evidence([first, last, dict(out, request_turn=None)], expected, wake, True)["tts_first_output"]


def test_mistranscribed_wake_is_not_the_body_first_text():
    from echo_eval.judge.dialogue_timing import first_text
    wake = dict(request_id="r", generation=1, session_id="s")
    stamp = "2026-12-17 12:23:53.549 +0800"
    events = [dict(wake, event="ASR_FIRST_TEXT", turn="w", time=stamp, text="小"),
              dict(wake, event="ASR_FINAL", turn="w", time=stamp, text="小玉管家。"),
              dict(wake, event="ASR_FINAL", turn="u", time="2026-12-17 12:23:56.984 +0800", text="喝什么？")]
    row = voice.evidence(events, "喝什么？", wake, True)
    row.update(wake_event=wake, expected_text="喝什么？", question_event_index=0)
    voice.record_window_asr(row, events, 0, "喝什么？")
    assert row["asr_text"] == "喝什么？"
    assert first_text(row, events, 0)[2] == "ASR_FINAL"


def test_playback_deadline_ends_multi_turn_case_without_followup(tmp_path, monkeypatch):
    from echo_eval.judge.dialogue_qa import decide

    def capture(*args, **kw):
        assert kw["row"].turn == 1
        return dict(outcome="playback_end_unconfirmed", turn=1, question_playback_completed=True,
                    wake_event=dict(event="WAKE_ACCEPTED", request_id="r", device_pid=51),
                    recording_end_reason="playback_timeout", session_close=dict(ok=True, status="CLOSED"))

    monitor = SimpleNamespace(items=[], adb=object())
    monkeypatch.setattr(voice, "review_case_scores", lambda *_: None)
    monkeypatch.setattr(voice, "capture_case", capture)
    case = DialogueCase("c", [DialogueRound(i, "正文", i, {}) for i in (1, 2)])
    record = voice.capture_multi(SimpleNamespace(), case, 1, tmp_path, set(), monitor, None)
    assert record["played_rounds"] == 1 and record["planned_rounds"] == 2
    assert record["session_close"]["ok"]
    assert decide(record["rounds"][0], {}, {}) == ("失败", "播报等待超时")
    assert not voice.stop_reason(record, monitors_readiness=True)


@pytest.mark.parametrize("state,queue,reason", [
    ("responsePending=false", 0, "local_playback_drained"),
    ("responsePending=true", 0, "no_progress_timeout"),
    ("responsePending=false", 5, "no_progress_timeout"),
    ("responsePending=false epoch=8", 0, "no_progress_timeout"),
    ("responsePending=false generation=9", 0, "no_progress_timeout"),
])
def test_noisy_last_turn_requires_same_empty_device_and_stable_frames(monkeypatch, state, queue, reason):
    clock = [0.]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(voice.time, "sleep", lambda n: clock.__setitem__(0, clock[0] + n))
    monkeypatch.setattr(voice, "read_players", lambda *_: {1: ("started", "new")})
    dump = ("yes 4 5 100\n69 yes 5 233 44 I 0x209 00000001 00000001 16000 11 10 1 -11 0 0 0 "
            f"00000041 1296 {queue} f 0 0 0")
    monkeypatch.setattr(voice, "audio_track_dump", lambda *_: dump)
    def shell(*args, **kwargs):
        return ("10000\n9500 stamp INFO 5-7 AISF_INTERACTION: stage=interaction generation=3 epoch=7 "
                "lifecycle=ACTIVE admitted=true playback=IDLE drained=true mic=READY capture=CAPTURING "
                "cloudBotVoice=false playedFrames=900 " + state)
    monkeypatch.setattr(voice, "shell_bytes", shell)
    scope = dict(session_id="s", request_id="w", utterance=1, generation=3)
    stream = SimpleNamespace(check_live=lambda: None, items=[
        dict(scope, event="ASR_FINAL", text="hello", turn="u"),
        dict(scope, event="TTS_FIRST_OUTPUT", request_turn="u", output_epoch=7)])
    levels = SimpleNamespace(mark=lambda: 0, status=lambda _: (True, 0.0))
    idle = dict(last=0., playback_hard_limit=600)
    result, _ = voice.wait_for_reply(stream, 0, "hello", scope, object(), 5, {}, 10, 180,
                                     lambda _: None, levels, True, idle=idle)
    assert result == reason
    assert clock[0] == (7 if reason == "local_playback_drained" else 20)


def test_advancing_frames_can_cross_180_but_not_absolute_cap(monkeypatch):
    clock = [0.]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(voice.time, "sleep", lambda n: clock.__setitem__(0, clock[0] + n))
    monkeypatch.setattr(voice, "read_players", lambda *_: {1: ("started", "new")})
    monkeypatch.setattr(voice, "audio_track_dump", lambda *_:
        f"69 yes 5 233 44 I 0x209 00000001 00000001 16000 11 10 1 -11 0 0 0 {int(clock[0]):08x} 1296 25 f 0 0 0")
    scope = dict(session_id="s", request_id="w", utterance=1)
    stream = SimpleNamespace(check_live=lambda: None, items=[
        dict(scope, event="ASR_FINAL", text="hello", turn="u"),
        dict(scope, event="TTS_FIRST_OUTPUT", request_turn="u")])
    idle = dict(last=0., playback_hard_limit=230)
    result, _ = voice.wait_for_reply(stream, 0, "hello", scope, None, 5, {}, 10, 180,
                                     lambda _: None, idle=idle)
    assert result == "playback_timeout" and clock[0] == 230
    assert idle["playback_extensions"] == 2
