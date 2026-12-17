"""Read completed S50 evidence; never accesses ADB or opens an audio device."""
from __future__ import annotations

from collections import defaultdict
import io
import json
from pathlib import Path
import re
import unicodedata
import wave

from echo_eval.judge.dialogue_wer import edit_distance
from echo_eval.judge.asr_numbers import normalize_numbers
from echo_eval.judge.voice_first_sound import align_question, quantile, read_levels, speech_bounds
from echo_eval.runner.dialogue_voice import joined_parts, record_window_asr, same_reply
from echo_eval.runner.voice_capture import timing_event


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def turn_directories(case):
    turns = sorted((p for p in case.glob("turn-*") if p.name[5:].isdigit()),
                   key=lambda p: int(p.name[5:]))
    return turns or [case]


def units(text, language):
    if language == "zh":
        text = normalize_numbers(text)
    text = unicodedata.normalize("NFKC", text).casefold()
    if language not in ("en", "ar"):
        return "".join(c for c in text if c.isalnum())
    if language == "ar":
        text = "".join(c for c in text if c != "ـ" and unicodedata.category(c) != "Mn")
    return [w.replace("'", "") for w in re.findall(r"[^\W_]+(?:'[^\W_]+)*", text.replace("’", "'"))]


def asr_score(meta, events):
    language = str(meta.get("language") or "zh").lower().split("-")[0]
    unit = "WER" if language in ("en", "ar") else "CER"
    info = dict(language=language, metric=unit)
    ref = meta.get("expected_text") or ""
    ownership = meta.get("asr_ownership") or {}
    if ownership:
        info["ownership"] = ownership
        if ownership["status"] != "corrected":
            return dict(info,status="skipped",reason="ASR 文本归属待复核："+ownership["basis"])
    review = meta.get("attribution") or {}
    confirmed_empty = meta.get("missing_asr_kind") == "empty_final" and not meta.get("asr_text")
    if ((review.get("status") == "empty_in_window" and not confirmed_empty)
            or (review.get("status") == "uncertain" and not ownership.get("inferred"))):
        return dict(info,status="skipped",reason=meta.get("wer_note") or meta.get("note") or "ASR 归属待确认")
    if not meta.get("question_playback_completed") or not units(ref, language) or not meta.get("transcript_reliable", True):
        return dict(info, status="skipped", reason="未完整播放或无可靠参考转写")
    idx = meta.get("question_event_index")
    # Replay the current attribution rules for recordings made before split-final support.
    if not ownership and not review and type(idx) is int and 0 <= idx <= len(events) and events:
        record_window_asr(meta, events, idx, ref, language)
    hypothesis = ownership["text"] if ownership else meta.get("asr_text")
    empty = meta.get("missing_asr_kind") == "empty_final" and not hypothesis
    if hypothesis is None and not empty:
        return dict(info, status="skipped", reason="无可归属的完整 ASR 终稿")
    reference = units(ref, language)
    hypothesis = hypothesis or ""
    errors = edit_distance(reference, units(hypothesis, language))
    return dict(info, status="scored", text=hypothesis, errors=errors, reference_units=len(reference),
                error_rate=errors/len(reference), accuracy=1-errors/len(reference),
                sentence_match=reference == units(hypothesis, language),
                note=ownership.get("basis") or ("拾音失败，按全删除计" if empty else meta.get("wer_note") or ""))


def caption_key(e):
    return tuple(e.get(k) for k in ("run","request_id","generation","session_id","utterance","turn"))


def caption_index(timelines, directories=()):
    index = defaultdict(lambda: defaultdict(list))
    def add(e):
        if e and e.get("event") == "TTS_TEXT" and e.get("complete") is True and not any(e.get(k) for k in ("suppressed","interrupted","gap")):
            index[caption_key(e)][(str(e.get("revision") or 0), e.get("text_id"))].append(e)
    for events in timelines:
        for event in events:
            add(event)
    for directory in directories:
        path = directory/"aisf-timing.log"
        if path.is_file():
            with path.open(encoding="utf-8-sig", errors="replace") as stream:
                for line in stream:
                    if "TTS_TEXT" in line:
                        add(timing_event(line))
    return index


def final_reply(meta, events, index):
    if not meta.get("tts_first_output"):
        return ""
    review = meta.get("attribution") or {}
    outputs = review.get("outputs") or []
    if outputs:
        from echo_eval.judge.dialogue_links import device_hash
        wake = meta.get("wake_event") or {}
        proof = meta.get("tts_output_association") or {}
        keys = []
        for output in outputs:
            h = output.get("response_hash")
            if not h and output.get("record_seq") is not None and output["record_seq"]==proof.get("output_record_seq"):
                h = proof.get("response_hash")
            found = [key for key in index if h and key[5] and key[:4] == (
                wake.get("run"),wake.get("request_id"),wake.get("generation"),output.get("session_id"))
                and device_hash(key[5])==h]
            if len(found)!=1:
                break
            if found[0] not in keys:
                keys.append(found[0])
        else:
            segments = []
            for key in keys:
                latest = max(index[key].values(),key=lambda rows:max(e.get("record_seq",-1) for e in rows))
                segments.append(joined_parts(latest))
            if all(segments):
                return "".join(segments)
    if review.get("reply_reassigned") or review.get("reply_source_turns"):
        return meta.get("reply_text") or ""
    start = meta.get("question_event_index")
    if type(start) is not int or not 0 <= start < len(events):
        return meta.get("reply_text") or ""
    question_events = events[start:]
    owners = [e for e in question_events if e.get("event") == "ASR_FINAL" and e.get("turn")
              and e["turn"] == meta.get("asr_turn") and e.get("session_id") and e.get("text")]
    # Late finals must match a bot caption identity seen for this turn.
    keys = dict.fromkeys(caption_key(e) for e in question_events if e.get("event") == "TTS_TEXT"
                         and e.get("session_id") and e.get("turn") and any(same_reply(o, e) for o in owners))
    parts = []
    for key in keys:
        revisions = index.get(key, {})
        if not revisions:
            return ""
        latest = max(revisions, key=lambda rev: max(e.get("record_seq", -1) for e in revisions[rev]))
        text = joined_parts(revisions[latest])
        if not text:
            return ""
        parts.append(text)
    return "".join(parts) if keys else meta.get("reply_text") or ""


def reply_clip(directory: Path, meta):
    estimated = False
    if meta.get("match_status")=="matched" and not meta.get("playback_end_confirmed"):
        outputs=(meta.get("attribution") or {}).get("outputs") or []
        state=meta.get("followup_device_state") or {}
        idx=meta.get("question_event_index")
        if outputs and type(idx) is int and (directory/"timeline.json").is_file():
            events=read_json(directory/"timeline.json")[idx:]
            tokens={(o.get("session_id"),o.get("record_seq"),o.get("output_epoch")) for o in outputs
                    if o.get("source_turn")==meta.get("turn")}
            observed={(e.get("session_id"),e.get("record_seq"),e.get("output_epoch")) for e in events
                      if e.get("event")=="TTS_FIRST_OUTPUT"}
            estimated=(bool(observed) and observed==tokens and len(tokens)==len(outputs)
                       and state.get("playback_estimated") and state.get("playback")=="IDLE"
                       and state.get("epoch")==str(outputs[-1].get("output_epoch"))
                       and state.get("reply_quiet_seconds",0)>=5)
    if any(o.get("source_turn", meta.get("turn")) != meta.get("turn")
           for o in (meta.get("attribution") or {}).get("outputs", [])):
        raise ValueError("正文输出跨采集窗口，当前录音无法独立评判")
    if (meta.get("tts_first_output") and meta.get("match_status") == "matched"
            and not (meta.get("playback_end_confirmed") or estimated)):
        from echo_eval.judge.dialogue_reply_tail import acoustic_reply_clip
        return acoustic_reply_clip(directory, meta)
    if not (meta.get("tts_first_output") and (meta.get("playback_end_confirmed") or estimated)):
        raise ValueError("本轮正文播报或播放结束未确认")
    media = directory/"steps" if (directory/"steps"/"microphone.wav").is_file() else directory
    mic_path = media/"microphone.wav"
    mic, _ = read_levels(mic_path)
    question, duration = read_levels(media/"question.wav")
    origin, _ = align_question(question, mic, *speech_bounds(question))
    # A quiet gap separates independent questions and replies in this capture mode.
    question_end = int((origin + duration + 9) // 10)
    actions = meta.get("actions", [])
    begin = next((a for a in actions if a["action"] in ("已确认唤醒，播放问句","同一会话播放追问")), None)
    guide = next((a for a in actions if a["action"].startswith(("已匹配正文首个播报输出","原会话已收到音频"))), None)
    if not begin or not guide:
        raise ValueError("缺少本轮播报定位事件")
    key = "pc_monotonic_ms" if "pc_monotonic_ms" in begin and "pc_monotonic_ms" in guide else "pc_wall_ms"
    hint = origin + guide[key] - begin[key]
    gate = max(18., quantile(mic, .15) * 4)
    if len(mic) <= question_end or max(mic[question_end:question_end+15], default=gate) >= gate:
        raise ValueError("问句与后续声音无法分离")
    upper = len(mic)
    if isinstance(meta.get("reply_wait_seconds"), (int, float)):
        upper = min(upper, question_end + round(100*meta["reply_wait_seconds"]) + 50)
    # Require a sustained phrase, rejecting isolated clicks. Keep pauses inside the clip.
    active = [i for i in range(question_end, upper) if mic[i] >= gate]
    groups = []
    for i in active:
        if not groups or i-groups[-1][-1] > 8:
            groups.append([])
        groups[-1].append(i)
    speech = [g for g in groups if len(g) >= 12]
    if not speech or abs(speech[0][0]*10-hint) > 5000:
        raise ValueError("无法将麦克风中的首段持续语音与本轮播报匹配")
    start = speech[0][0]
    end = speech[-1][-1]+1
    if upper-end < 10:
        raise ValueError("录音末尾缺少可辨认的回复尾界")
    with wave.open(str(mic_path), "rb") as source:
        if source.getnchannels()!=1 or source.getsampwidth()!=2:
            raise ValueError("需要单声道 PCM16 录音")
        rate = source.getframerate()
        source.setpos(start*rate//100)
        raw = source.readframes((end-start)*rate//100)
    buf = io.BytesIO()
    with wave.open(buf,"wb") as dest:
        dest.setparams((1,2,rate,0,"NONE",""))
        dest.writeframes(raw)
    return buf.getvalue(), dict(start_ms=start*10, end_ms=end*10, source="microphone.wav",
                                end_basis="本轮排空与录音静音" if estimated else "端侧播放结束")


def scored_clip(directory, meta, timing):
    """Use the legacy path for linked outputs, otherwise require isolated local speech."""
    start = timing.get("acoustic_onset_ms")
    basis = "推定·录音独立切分"
    if meta.get("match_status")=="matched" and meta.get("tts_first_output"):
        try:
            return reply_clip(directory,meta)
        except ValueError:
            end = timing.get("linked_clip_end_ms")
            if start is None or end is None:
                raise
            basis = "推定·同轮首播与录音静音切分"
    else:
        end = timing.get("acoustic_end_ms") if meta.get("independent_reply") else None
    if start is None or end is None or end<=start:
        raise ValueError("缺少可独立分离的本轮播报音频")
    media = directory/"steps" if (directory/"steps").is_dir() else directory
    buf = io.BytesIO()
    with wave.open(str(media/"microphone.wav"),"rb") as src:
        if src.getnchannels()!=1 or src.getsampwidth()!=2:
            raise ValueError("需要单声道 PCM16 录音")
        rate = src.getframerate()
        src.setpos(start*rate//1000)
        raw = src.readframes(end*rate//1000-start*rate//1000)
    with wave.open(buf,"wb") as dst:
        dst.setparams((1,2,rate,0,"NONE",""))
        dst.writeframes(raw)
    return buf.getvalue(),dict(start_ms=start,end_ms=end,source="microphone.wav",end_basis=basis)


def late_captions(directory, events, *, bot_key=None):
    """Read v2 captions emitted after the per-turn marker without extending the ASR window."""
    from echo_eval.judge.dialogue_links import scope
    outputs = {(scope(e), e.get("utterance")) for e in events if e.get("event") == "TTS_FIRST_OUTPUT"
               and e.get("utterance") is not None and None not in scope(e)}
    if not outputs:
        return []
    seen = {(e.get("run"), e.get("record_seq")) for e in events}
    extra = []
    for name in ("s50-timing.log", "aisf-timing.log"):
        path = directory / name
        if not path.is_file():
            continue
        with path.open(encoding="utf-8-sig", errors="replace") as stream:
            for line in stream:
                if "TTS_TEXT" not in line:
                    continue
                event = timing_event(line)
                if not event or event.get("event") != "TTS_TEXT":
                    continue
                # A continuation can advance the player utterance counter. Only
                # extend a bot identity already verified by the playback hash.
                if (scope(event), event.get("utterance")) not in outputs and caption_key(event) != bot_key:
                    continue
                key = event.get("run"), event.get("record_seq")
                if key not in seen and type(key[1]) is int:
                    seen.add(key)
                    extra.append(event)
    return extra


def drained_caption(meta, events, timing=None):
    """A settled, punctuated v2 revision is inferred evidence, never a protocol final."""
    from echo_eval.judge.dialogue_links import device_hash, scope
    owner = meta.get("attribution") or {}
    links = owner.get("outputs") or []
    followup = (meta.get("recording_end_reason") == "follow_up_ready"
                and (timing or {}).get("local_drain_quiet_ms", 0) >= 2000)
    local = meta.get("playback_end_confirmed") and meta.get("recording_end_reason") == "local_playback_drained"
    if (meta.get("match_status") != "matched" or not meta.get("question_playback_completed")
            or not (local or followup)
            or len(links) != 1 or owner.get("reply_reassigned") or owner.get("reply_source_turns")
            or owner.get("status") == "uncertain" or (meta.get("asr_ownership") or {}).get("inferred")):
        return ""
    link = links[0]
    epoch = meta.get("local_output_epoch")
    if followup:
        state = meta.get("followup_device_state") or {}
        epoch = link.get("output_epoch")
        if (not link.get("response_hash") or state.get("responseHash") != link["response_hash"]
                or state.get("epoch") != str(epoch)):
            return ""
    outputs = [e for e in events if e.get("event") == "TTS_FIRST_OUTPUT"
               and e.get("record_seq") == link.get("record_seq") and e.get("request_turn") == meta.get("asr_turn")
               and e.get("session_id") == link.get("session_id") and e.get("output_epoch") == epoch]
    if len(outputs) != 1 or link.get("source_turn") != meta.get("turn"):
        return ""
    output = outputs[0]
    if (output.get("version") != 2 or None in scope(output) or output.get("utterance") is None
            or output.get("output_epoch") is None or not output.get("request_turn")
            or type(output.get("record_seq")) is not int):
        return ""
    rows = [e for e in events if e.get("event") == "TTS_TEXT" and scope(e) == scope(output)
            and e.get("utterance") == output["utterance"]]
    if (not rows or len({e.get("turn") for e in rows}) != 1 or not rows[0].get("turn")
            or any(e.get("version") != 2 or e.get("request_turn") not in (None, "", output["request_turn"]) for e in rows)
            or any(e.get("complete") is not False or e.get("suppressed") or e.get("interrupted") or e.get("gap")
                   or type(e.get("record_seq")) is not int for e in rows)):
        return ""
    if link.get("response_hash") and device_hash(rows[0]["turn"]) != link["response_hash"]:
        return ""
    last = max(rows, key=lambda e:e["record_seq"])
    if not last.get("text_id") or last.get("revision") is None or last["record_seq"] < output["record_seq"]:
        return ""
    parts = [e for e in rows if (e.get("revision"),e.get("text_id")) == (last["revision"],last["text_id"])]
    text = (joined_parts(parts) or "").strip()
    return text if text.endswith(("。","！","？",".","!","?")) else ""


def interrupted_caption(meta, captions):
    """Expose terminal interrupts for review without treating them as a delivered answer."""
    from echo_eval.judge.dialogue_links import device_hash
    outputs = (meta.get("attribution") or {}).get("outputs") or []
    if len(outputs) != 1 or not outputs[0].get("response_hash"):
        return ""
    wake = meta.get("wake_event") or {}
    output = outputs[0]
    key = (wake.get("run"),wake.get("request_id"),wake.get("generation"),output.get("session_id"))
    if None in key:
        return ""
    parts = [e for e in captions if e.get("complete") and e.get("interrupted") and not e.get("suppressed")
             and e.get("turn") and caption_key(e)[:4] == key and device_hash(e["turn"]) == output["response_hash"]]
    return (joined_parts(parts) or "") if parts else ""


def _caption_revision(rows):
    """Join only the latest revision, never an older complete-looking prefix."""
    if not rows or any(type(e.get("record_seq")) is not int or not e.get("text_id")
                       or e.get("revision") is None or e.get("version") != 2
                       or e.get("gap") or e.get("suppressed") for e in rows):
        return ""
    last = max(rows, key=lambda e: e["record_seq"])
    parts = [e for e in rows if (e["revision"], e["text_id"]) == (last["revision"], last["text_id"])]
    text = (joined_parts(parts) or "").strip()
    return text if text.endswith(("。", "！", "？", ".", "!", "?")) else ""


def recovered_reply(meta, events, following=None, next_events=(), *, directory=None, delayed_only=False):
    """Return an attributed candidate. Only the caller can admit it to text scoring."""
    from echo_eval.judge.dialogue_links import device_hash, device_ms, scope, verified_response

    start = meta.get("question_event_index")
    if (type(start) is not int or not 0 <= start < len(events)
            or (meta.get("asr_ownership") or {}).get("inferred")):
        return "", ""
    window = events[start:]
    outputs = verified_response(meta, window)
    if not outputs:
        return "", ""
    output = outputs[0]
    link = meta["attribution"]["outputs"][0]
    owner = scope(output)

    def belongs(e):
        return (e.get("event") == "TTS_TEXT" and scope(e) == owner
                and isinstance(e.get("turn"), str) and device_hash(e["turn"]) == link["response_hash"])

    rows = [e for e in window if belongs(e)]
    if not rows or any(e.get("utterance") is None or e.get("request_turn") not in (None, "", link["asr_turn"])
                       or e.get("complete") is not False or e.get("interrupted") for e in rows):
        return "", ""
    key = caption_key(rows[0])
    if any(caption_key(e) != key or e.get("gap") or e.get("suppressed") for e in rows):
        return "", ""
    # An actual interruption during this answer is never a delayed follow-up.
    if any(scope(e) == owner and e.get("event") in ("INTERRUPT_REQUESTED", "INTERRUPT_STOPPED", "ASR_FINAL")
           and (type(e.get("record_seq")) is not int or e["record_seq"] > output["record_seq"]) for e in window):
        return "", ""
    later = [e for e in next_events if belongs(e)]
    if later:
        # v84 flushes a buffered snapshot, then emits the same text as an
        # interrupted final when the next question triggers a playback stop.
        boundary = (following or {}).get("question_device_start_ms")
        if (type(boundary) is not int or not following.get("inherited_session")
                or not following.get("question_playback_started") or following.get("case_id") != meta.get("case_id")
                or following.get("turn") != meta["turn"] + 1 or boundary <= device_ms(outputs[-1])
                or any(caption_key(e) != key or e.get("request_turn") not in (None, "", link["asr_turn"])
                       for e in later)):
            return "", ""
        finals = [e for e in later if e.get("complete") is True and e.get("interrupted") is True]
        snapshots = [e for e in later if e.get("complete") is False and not e.get("interrupted")
                     and e.get("snapshot_reason") == "INTERRUPTED"]
        text = _caption_revision(finals)
        if (not text or text != _caption_revision(snapshots) or len(finals)+len(snapshots) != len(later)
                or any((device_ms(e) or 0) < boundary for e in finals)):
            return "", ""
        first = min(e["record_seq"] for e in finals)
        if min(e["record_seq"] for e in snapshots) <= outputs[-1]["record_seq"]:
            return "", ""
        stops = [e for e in next_events if scope(e) == owner and e.get("event") == "INTERRUPT_REQUESTED"
                 and e.get("origin") == "cloud_playback_stop" and type(e.get("record_seq")) is int
                 and max(s["record_seq"] for s in snapshots) < e["record_seq"] < first
                 and (device_ms(e) or 0) >= boundary]
        if len(stops) != 1 or any(scope(e) == owner and e.get("event") in ("ASR_FINAL", "TTS_FIRST_OUTPUT")
                                  and e.get("record_seq", first) < first for e in next_events):
            return "", ""
        return text, "追问开始后收到上一轮带打断标记的终稿，与缓存的字幕快照一致"

    if delayed_only:
        return "", ""
    if directory is not None and key[4] not in {e.get("utterance") for e in outputs}:
        extra = late_captions(directory, events, bot_key=key)
        rows += [e for e in extra if caption_key(e) == key]
        if any(e.get("complete") is not False or e.get("interrupted")
               or e.get("request_turn") not in (None, "", link["asr_turn"]) for e in rows):
            return "", ""
    # A short answer may finish generating before the first playback callback.
    # Do not promote a stale fragment if the SDK reported a newer revision.
    text = _caption_revision(rows)
    if not text:
        return "", ""
    last = max(e["record_seq"] for e in rows)
    if any(e.get("event") == "TTS_TEXT_PROGRESS" and scope(e) == owner and e.get("turn") == key[-1]
           and e.get("record_seq", last+1) > last for e in window):
        return "", ""
    return text, "未见正常字幕终稿，采用已播完回复的末次非终稿字幕"
