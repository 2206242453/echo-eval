from array import array
from datetime import datetime, timezone
import json
import random
import wave

from echo_eval.judge import dialogue_quality as quality
from echo_eval.judge.dialogue_independent import supplement, window_reply, partial_text, owned_text_events
from echo_eval.judge.dialogue_evidence import asr_score, scored_clip
from echo_eval.judge.dialogue_timing import measure_owned_audio, turn_timing

SCOPE = dict(request_id="r", generation=3, session_id="s", run="boot")


def row(n=1, question="请帮我查询天气"):
    return dict(case_id="145", turn=n, expected_text=question, question_event_index=0,
                question_device_start_ms=n*10000, question_playback_completed=True,
                wake_event=SCOPE, match_status="no_asr", attribution={"status":"window"})


def event(n, text, kind="ASR_FINAL", turn="u"):
    return dict(SCOPE, event=kind, text=text, turn=turn, revision=str(n), complete=True,
                time=datetime.fromtimestamp(10*n+1,timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f %z"),
                record_seq=n, part=1, parts=1)


def test_cumulative_preserves_mistakes_and_does_not_reuse_first_timestamp():
    rows = [row(),row(2,"明天出门带什么"),row(3,"周末可以去哪玩")]
    text = "请帮我查询天汽。明天出门带伞。周末可以。"
    w = [[],[event(2,"请帮我查询天汽。")],[event(3,text)]]
    decisions = supplement(rows,w,{})
    assert "".join(d["text"] for d in decisions.values())==text
    assert decisions[2]["text"]=="明天出门带伞。"
    assert asr_score(dict(rows[2],asr_ownership=decisions[3]),[])["errors"]==3
    assert owned_text_events(dict(rows[1],asr_ownership=decisions[2]),w[1])[0]["suppressed"]
    w[2][0]["session_id"]="another"
    assert 3 not in supplement(rows,w,{})


def test_unscored_partial_and_wake_or_empty_exclusions():
    m=row()
    assert partial_text(m,[event(1,"明天","ASR_TEXT")])=="明天"
    for e in [event(1,"小艺管家"),dict(event(1,"正文"),gap=True),event(1,"")]:
        assert not supplement([m],[[e]],{})
    assert not supplement([dict(m,missing_asr_kind="empty_final")],[[event(1,"正文")]],{})
    assert not partial_text(m,[event(1,"天气","ASR_TEXT"),event(1,"")])
    assert supplement([m],[[event(1,"完全错了")]],{})[1]["text"]=="完全错了"
    assert supplement([m],[[event(1,"只识别了部分",turn=None)]],{})[1]["text"]=="只识别了部分"


def test_missing_second_prefix_preserves_original_and_counts_deletions():
    rows=[row(1,"我每次都想着今天一定健身"),row(2,"有时候我明明挺想去练，手却一直划手机。这算是没动力吗？")]
    text="我每次都想着今天一定健身，挺想去练，手却是一直滑，这这算是没动力吗？"
    result=supplement(rows,[[],[event(2,text)]],{})
    assert result[1]["text"]+result[2]["text"]==text
    assert result[2]["text"].startswith("挺想去练")
    assert asr_score(dict(rows[1],asr_ownership=result[2]),[])["errors"]>=6


def test_independent_caption_rejects_replay_wake_and_conflicts():
    m=row()
    bot=event(1,"今天晴天","TTS_TEXT","b")
    assert window_reply(m,[bot],set())[0]=="今天晴天"
    assert not window_reply(m,[bot],{("s","b")})[0]
    for rows in ([dict(bot,request_turn="other")],[dict(bot,complete=False)],
                 [event(1,"小翼管家"),bot],[bot,dict(bot,turn="other")],
                 [bot,event(2,"下一句")],[dict(bot,session_id="x")]):
        assert not window_reply(m,rows,set())[0]
    assert window_reply(dict(m,asr_turn="u"),[dict(bot,request_turn="u")],set())[0]


def audio(d, voiced=True, *, tail=None):
    rng = random.Random(123)
    def noise(n):
        return [rng.randrange(-4000,4000) for _ in range(n*160)]
    def save(name,data):
        with wave.open(str(d/name),"wb") as f:
            f.setparams((1,2,16000,0,"NONE",""))
            f.writeframes(array("h",data).tobytes())
    q = [0]*1600+noise(31)+[0]*4000+noise(46)+[0]*3200
    save("question.wav",q)
    reply = noise(60) if voiced else [0]*9600
    save("microphone.wav", [0]*8000 + q + [0]*12800 + reply + ([0]*16000 if tail is None else tail))


def test_mic_only_and_no_reply(tmp_path):
    audio(tmp_path)
    m = dict(row(),independent_reply=True)
    t = turn_timing(tmp_path,m,[])
    assert t["first_audio_ms"]==1000 and "推定" in t["audio_source"]
    assert scored_clip(tmp_path,m,t)[0][:4]==b"RIFF"
    assert turn_timing(tmp_path,dict(m,match_exclusion="previous_turn_only"),[])["first_audio_ms"] is None
    audio(tmp_path,False)
    assert turn_timing(tmp_path,m,[])["first_audio_ms"] is None


def test_first_reply_precedes_shifted_device_clock_and_cached_estimate(tmp_path):
    # The device timestamp lands in the second phrase. The first phrase starts
    # at 2620 ms and the recorded question ends at 1620 ms.
    audio(tmp_path)
    path = tmp_path/"microphone.wav"
    with wave.open(str(path), "rb") as stream:
        data = stream.readframes(stream.getnframes())
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(data + data[2620*32:])
    output = dict(event(1, "", "TTS_FIRST_OUTPUT"), request_turn="u")
    m = dict(row(), match_status="matched", asr_turn="u", asr_text="天气",
             tts_first_output=True, audio_in_window=True,
             mic_start_device_bounds_ms=[6500, 6500],
             attribution={"outputs": [dict(output_ms=11000, source_turn=1)]},
             voice_metrics={"version": 2, "first_audio_ms": 2880, "asr_observed_ms": 320})
    result = turn_timing(tmp_path, m, [output])
    assert result["first_audio_ms"] == 1000 and result["asr_first_ms"] == 320
    assert (result["question_tail_ms"], result["acoustic_onset_ms"]) == (1620, 2620)
    assert measure_owned_audio(tmp_path, m)["first_audio_ms"] == 1000
    assert turn_timing(tmp_path, m, [dict(output, request_turn="other")])["first_audio_ms"] is None
    assert turn_timing(tmp_path, dict(m, match_status="empty_asr"), [output])["first_audio_ms"] is None
    audio(tmp_path, False)
    assert turn_timing(tmp_path, m, [output])["first_audio_ms"] is None


def test_high_pass_restores_only_corroborated_onset_without_changing_pcm(tmp_path):
    import math
    audio(tmp_path)
    path = tmp_path/"microphone.wav"
    with wave.open(str(path),"rb") as f:
        raw = array("h",f.readframes(f.getnframes()))
    for i in range(len(raw)):
        raw[i] += round(1200*math.sin(2*math.pi*21*i/16000))
    with wave.open(str(path),"wb") as f:
        f.setparams((1,2,16000,0,"NONE",""))
        f.writeframes(raw.tobytes())
    original = path.read_bytes()
    output = dict(event(1, "", "TTS_FIRST_OUTPUT"), request_turn="u", output_epoch=4)
    meta = dict(row(), match_status="matched", asr_turn="u", tts_first_output=True,
                mic_start_device_bounds_ms=[8380,8380], voice_metrics={"version":2},
                attribution={"outputs":[dict(output,source_turn=1,output_ms=11000)]})
    result = turn_timing(tmp_path,meta,[output])
    assert result["first_audio_ms"] == 1000 and "高通复核" in result["audio_source"]
    assert turn_timing(tmp_path,dict(meta,mic_start_device_bounds_ms=[4000,4000]),[output])["first_audio_ms"] is None
    assert turn_timing(tmp_path,meta,[dict(output,request_turn="other")])["first_audio_ms"] is None
    assert path.read_bytes() == original


def test_verified_manual_onset_precedes_auto(tmp_path):
    from echo_eval.judge.voice_first_sound import descriptor, recording_token
    media = tmp_path/"steps"
    media.mkdir()
    audio(media)
    mark = dict(latency_ms=980, recording=dict(token=recording_token(tmp_path, descriptor(tmp_path))))
    (tmp_path/"first_sound_review.json").write_text(json.dumps(mark), encoding="utf8")
    result = turn_timing(tmp_path, dict(row(), tts_first_output=True), [])
    assert result["first_audio_ms"] == 980 and result["audio_source"] == "人工听标"


def test_model_inputs_do_not_require_asr_or_output(tmp_path,monkeypatch):
    d=tmp_path/"1"
    d.mkdir()
    audio(d)
    (d/"voice.json").write_text(json.dumps(row()),encoding="utf8")
    (d/"timeline.json").write_text(json.dumps([event(1,"今天晴天","TTS_TEXT","b")]),encoding="utf8")
    calls=[]
    def fake(kind,model,data,old,audio=None):
        calls.append((kind,data,audio))
        return dict(status="scored",score=4)
    monkeypatch.setattr(quality,"configured",lambda *args:{})
    monkeypatch.setattr(quality,"evaluate",fake)
    monkeypatch.setattr(quality,"score_session",lambda *args:{"status":"skipped"})
    out=tmp_path/"quality"
    summary=quality.score_batch(tmp_path,out,None,"","")
    assert [x[0] for x in calls]==["text","mos"]
    assert calls[0][1]["answer"]=="今天晴天" and calls[1][2].startswith(b"RIFF")
    assert summary["coverage"]["text"]==dict(total=1,scored=1,inferred=1)
    assert summary["coverage"]["mos"]["inferred"]==1
    assert summary["coverage"]["asr"]["scored"]==0


def test_supported_onset_does_not_use_clock_as_latency():
    from echo_eval.judge.dialogue_timing import _supported_onset
    mic = [0]*200+[150]*70
    assert _supported_onset(mic,1000,[2000,2060,2090],450)==2000
    assert _supported_onset(mic,1000,[2000,2160,2290],450) is None
    assert _supported_onset(mic,1000,[2000,2060,2090],None) is None
    assert _supported_onset(mic,1000,[2000,2060,2090],3200) is None
    mic[145:155] = [300]*10
    assert _supported_onset(mic,1000,[2000,2060,2090],450) is None


def test_idle_tail_rejects_cutoff_and_second_phrase_but_tolerates_noise():
    from echo_eval.judge.dialogue_timing import _linked_tail
    def end(mic):
        return _linked_tail(mic,[i for i,v in enumerate(mic) if v>=20],0,20)
    first = [130]*50
    assert end(first+[0]*200+[26]*6+[0]*40)==500
    assert end(first+[0]*200+[130]*20+[0]*40) is None
    assert end(first+[0]*9) is None
    assert end([0]*120) is None


def test_nonfinal_mos_caption_needs_local_uncontested_output():
    from echo_eval.judge.dialogue_independent import mos_caption
    o = dict(event(3,"","TTS_FIRST_OUTPUT"),request_turn="u",output_epoch=3)
    m = dict(row(),match_status="matched",tts_first_output=True,asr_turn="u",
             attribution=dict(outputs=[dict(o,source_turn=1)]))
    bot = dict(event(2,"明天多云","TTS_TEXT","b"),complete=False)
    first = dict(bot,revision="1",text="明天")
    assert mos_caption(m,[first,bot,o],set())=="明天多云"
    assert not mos_caption(m,[bot,o],{("s","b")})
    for bad in (dict(bot,parts=2),dict(bot,request_turn="other"),dict(bot,complete=True),
                dict(bot,session_id="other"),dict(bot,text="小翼管家")):
        assert not mos_caption(m,[bad,o],set())
    assert not mos_caption(m,[bot,o,dict(o,output_epoch=4)],set())
    assert not mos_caption(m,[bot,dict(bot,turn="b2"),o],set())
    assert not mos_caption(dict(m,match_status="empty_asr"),[bot,o],set())
    assert not mos_caption(dict(m,attribution=dict(outputs=[dict(o,source_turn=2)])),[bot,o],set())


def test_partial_caption_with_clear_audio_scores_only_mos(tmp_path,monkeypatch):
    d=tmp_path/"1"
    d.mkdir()
    audio(d)
    o=dict(event(3,"","TTS_FIRST_OUTPUT"),request_turn="u",output_epoch=3)
    m=dict(row(),match_status="matched",tts_first_output=True,asr_turn="u",playback_end_confirmed=True,
           mic_start_device_bounds_ms=[1000,1010],voice_metrics={"version":2},
           attribution=dict(outputs=[dict(o,source_turn=1,output_ms=3610)]))
    bot=dict(event(2,"今天晴天","TTS_TEXT","b"),complete=False)
    (d/"voice.json").write_text(json.dumps(m),encoding="utf8")
    (d/"timeline.json").write_text(json.dumps([bot,o]),encoding="utf8")
    calls=[]
    def fake(kind,model,data,old,audio=None):
        calls.append((kind,data,audio))
        return dict(status="scored",score=4)
    monkeypatch.setattr(quality,"configured",lambda *args:{})
    monkeypatch.setattr(quality,"evaluate",fake)
    monkeypatch.setattr(quality,"score_session",lambda *args:{"status":"skipped"})
    out=tmp_path/"quality"
    summary=quality.score_batch(tmp_path,out,None,"","")
    assert [c[0] for c in calls]==["mos"]
    assert calls[0][1]["subtitle"]=="今天晴天" and "字幕说明" in calls[0][1]
    assert calls[0][2].startswith(b"RIFF")
    result=json.loads((out/"1/metrics.json").read_bytes())
    assert not result["reply"] and result["mos"]["caption_source"]=="window_partial"
    assert result["mos"]["start_ms"]==2620 and result["mos"]["end_ms"]==3220
    assert summary["coverage"]["mos"]["inferred"]==1
    assert summary["coverage"]["text"]["scored"]==0
    replay=quality.score_batch(tmp_path,out,None,"","",report_only=True)
    assert replay["coverage"]["mos"]["scored"]==1
    (d/"timeline.json").write_text(json.dumps([dict(bot,text="另一条字幕"),o]),encoding="utf8")
    replay=quality.score_batch(tmp_path,out,None,"","",report_only=True)
    assert replay["coverage"]["mos"]["scored"]==0


def test_asr_failure_keeps_complete_reply_but_never_grades_cut_audio(tmp_path, monkeypatch):
    d = tmp_path/"1"
    d.mkdir()
    audio(d)
    o = dict(event(3, "", "TTS_FIRST_OUTPUT"), request_turn="u", output_epoch=3)
    meta = dict(row(), match_status="matched", asr_text="错", tts_first_output=True,
                asr_turn="u", outcome="reply_output_logged", playback_end_confirmed=True,
                mic_start_device_bounds_ms=[1000,1010], voice_metrics={"version":2},
                attribution=dict(outputs=[dict(o, source_turn=1, output_ms=3610)]))
    bot = dict(event(2, "今天晴天。", "TTS_TEXT", "b"), request_turn="u")
    (d/"timeline.json").write_text(json.dumps([bot, o]))
    monkeypatch.setattr(quality, "configured", lambda *args: {})
    monkeypatch.setattr(quality, "score_session", lambda *args: {"status":"skipped"})
    calls = []
    def evaluate(kind, *args):
        calls.append(kind)
        return dict(status="scored", score=4 if kind=="mos" else 85)
    monkeypatch.setattr(quality, "evaluate", evaluate)
    for confirmed in (False, True):
        calls.clear()
        (d/"voice.json").write_text(json.dumps(dict(meta, playback_end_confirmed=confirmed)))
        s = quality.score_batch(tmp_path, tmp_path/"quality", None, "", "")
        assert s["qa"]["success"] == 0 and s["text_mean"] == 85
        assert calls == (["text", "mos"] if confirmed else ["text"])
        assert s["mos_mean"] == (4 if confirmed else None)


def test_qwen_suffix_does_not_move_the_latency_origin_or_hide_a_possible_overlap():
    from echo_eval.judge.dialogue_timing import _reply_search_start, _supported_onset
    result = dict(mark_source="Qwen 强制对齐")
    ref = [200]*130
    start = _reply_search_start(result, ref, 500, 1500, .8, 2400)
    assert start == 1800 and result["question_suffix_ms"] == 300
    assert _reply_search_start(result, ref+[0]*20, 500, 1500, .8, 2400) == start
    assert _reply_search_start(result, ref+[0]*16+[600], 500, 1500, .8, 2400) == start
    mic = [10]*150+[300]*30+[10]*300
    peaks = [4380, 4450, 5340]
    assert _supported_onset(mic, 1500, peaks, 2400) is None
    assert _supported_onset(mic, 1500, peaks, 2400, search_start=start) - 1500 == 2880
    mic[190:220] = [300]*30
    assert _supported_onset(mic, 1500, peaks, 2400, search_start=start) is None
    for audio, score, hint in ((ref,.6,2400), (ref,.8,None), (ref,.8,400),
                               (ref+[200]*30,.8,2400), ([0]*130,.8,2400)):
        assert _reply_search_start(result, audio, 500, 1500, score, hint) == 1500


def test_mos_separates_delayed_captions_by_verified_player_hash():
    from echo_eval.judge.dialogue_independent import mos_caption
    from echo_eval.judge.dialogue_links import device_ms, device_hash
    output = dict(event(3,"","TTS_FIRST_OUTPUT"),request_turn="u",output_epoch=3)
    link = dict(output, source_turn=1, asr_turn="u", response_hash=device_hash("b"), output_ms=device_ms(output))
    m = dict(row(),match_status="matched",tts_first_output=True,asr_turn="u",
             attribution=dict(outputs=[link], status="window", asr_turns=["u"]))
    head = dict(event(2,"明天","TTS_TEXT","b"),complete=False)
    old = dict(head, turn="older", record_seq=1, text="上一问。")
    late = dict(head, record_seq=4, revision="3", text="明天多云。")
    assert mos_caption(m,[old,head,output],set(),[late,dict(late,run="other",text="错")]) == "明天多云。"
    assert mos_caption(m,[old,head,output],set(),[dict(late,interrupted=True)]) == "明天"
    assert not mos_caption(m,[old,output],set(),[late])
    assert not mos_caption(m,[old,head,dict(output,session_id="other")],set(),[late])


def test_followup_silence_ignores_only_one_weak_isolated_frame(tmp_path):
    from echo_eval.judge.dialogue_links import device_hash
    from echo_eval.judge.dialogue_qa import decide

    output = dict(event(1, "", "TTS_FIRST_OUTPUT"), request_turn="u", output_epoch=8,
                  time="1970-01-01 00:00:03.000 +0000")
    link = dict(output, source_turn=1, asr_turn="u", response_hash=device_hash("answer"), output_ms=3000)
    state = dict(playback_estimated=True, playback="IDLE", reply_quiet_seconds=5.8, playedFrames="60800",
                 acceptedMedia="48", observedMedia="48", generation="3", responseHash=link["response_hash"],
                 epoch="8", device_ms=7000, cloudBotVoice="false")
    meta = dict(row(), match_status="matched", asr_turn="u", outcome="reply_output_logged",
                tts_first_output=True, recording_end_reason="follow_up_ready", followup_device_state=state,
                mic_start_device_bounds_ms=[490, 510], playback_end_confirmed=False,
                attribution=dict(status="window", asr_turns=["u"], outputs=[link]))
    asr = dict(status="scored", text="问题", reference_units=2, errors=0)

    def measure(frames, **changes):
        audio(tmp_path, tail=[level for level in frames for _ in range(160)])
        m = dict(meta, followup_device_state=dict(state, **changes))
        timing = turn_timing(tmp_path, m, [output])
        return timing, decide(m, asr, timing)

    # Case 62: the only sound after the last phrase is a 10 ms tick just over the gate.
    clean, verdict = measure([0]*608)
    assert verdict == ("成功", "") and clean["local_drain_quiet_ms"] == 6080
    tick = [0]*513 + [19] + [0]*94
    actual, verdict = measure(tick)
    assert verdict == ("成功", "")
    for key in ("linked_clip_end_ms", "local_drain_quiet_ms", "first_audio_ms"):
        assert actual[key] == clean[key]
    assert measure([0]*105 + [19] + [0]*94)[1] == ("成功", "")  # exactly 2 s
    for frames in ([0]*513 + [80] + [0]*94, [0]*513 + [19]*2 + [0]*93,
                   [0]*513 + [120]*20 + [0]*75, [0]*104 + [19] + [0]*94,
                   [0]*607 + [19]):
        assert measure(frames)[1] == ("待确认", "播完未确认")
    assert measure(tick, playback="PLAYING")[1] == ("待确认", "播完未确认")
    assert measure(tick, responseHash="other")[1] == ("待确认", "播完未确认")
