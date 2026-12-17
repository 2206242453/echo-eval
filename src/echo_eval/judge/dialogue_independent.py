"""Additional scoring evidence only. Never changes the live conversation state."""
from collections import defaultdict
from difflib import SequenceMatcher

from echo_eval.judge.dialogue_asr_ownership import _window, _units, SCOPE
from echo_eval.judge.dialogue_attribution import segment_origin
from echo_eval.runner.dialogue_voice import (
    WAKE_FORMS, CONFIRMED_WAKE_TRANSCRIPTS, joined_parts, request_scope,
)

WAKE = set(WAKE_FORMS + CONFIRMED_WAKE_TRANSCRIPTS)


def window(meta, events):
    start = meta.get("question_event_index")
    if not meta.get("question_playback_completed") or type(start) is not int or start < 0:
        return []
    return [e for e in events[start:] if request_scope(e, meta.get("wake_event")) == "本次请求"
            and not any(e.get(k) for k in ("gap", "suppressed", "interrupted", "afterAudioClosed"))]


def blocked(meta):
    return (not meta.get("question_playback_completed")
            or meta.get("outcome") in ("capture_error", "interrupted", "boundary_unconfirmed", "wake_unconfirmed")
            or meta.get("missing_asr_kind") in ("empty_final", "backchannel_rejected")
            or meta.get("match_status") == "empty_asr"
            or (meta.get("attribution") or {}).get("status") == "empty_in_window")


def split_final(text, refs):
    """Locate ordered, distinctive question starts. Slice the original string, never the references."""
    raw = "".join(_units(c) for c in text)
    positions = [i for i,c in enumerate(text) for _ in _units(c)]
    starts = []
    for i, ref in enumerate(refs):
        if not ref:
            continue
        other = [r for j,r in enumerate(refs) if i != j]
        blocks = SequenceMatcher(None, raw, ref, autojunk=False).get_matching_blocks()
        anchors = [b for b in blocks if b.size >= 4 and b.b <= 3
                   and raw.count(raw[b.a:b.a+b.size]) == 1
                   and not any(raw[b.a:b.a+b.size] in s for s in other)]
        if starts and not anchors:
            # A missing prefix must not pull words back from the previous
            # question. Require punctuation and a second distinctive phrase.
            late = [b for b in blocks if 3 < b.b <= 14 and b.size >= 4 and b.a>starts[-1][1]
                    and positions[b.a]>0 and text[positions[b.a]-1] in "。！？!?，,"
                    and not any(raw[b.a:b.a+b.size] in s for s in other)
                    and any(c.a>b.a and c.size>=3 and raw[c.a:c.a+c.size] not in "".join(other)
                            for c in blocks)]
            if len(late)==1 and i==starts[-1][0]+1:
                starts.append((i,late[0].a))
                continue
        if not starts and not anchors and i == 0 and any(
                b.size >= 6 and b.a <= 24 and b.b <= 24 and not any(raw[b.a:b.a+b.size] in s for s in other)
                for b in blocks):
            starts.append((i,0))
        elif anchors:
            b = anchors[0]
            pos = b.a - b.b
            if not starts and -3 <= pos < 0:
                pos = 0
            if pos < 0 or (starts and (pos <= starts[-1][1] or i != starts[-1][0]+1)):
                return {}
            starts.append((i, pos))
    if len(starts) < 2 or starts[0][1] > 5:
        return {}
    # A late revision may end with another question whose beginning was
    # badly recognized. Do not append that unassigned tail to the last match.
    last, pos = starts[-1]
    for ref in refs[last+1:]:
        if any(b.size >= 5 and raw[pos+b.a:pos+b.a+b.size] not in refs[last]
               for b in SequenceMatcher(None,raw[pos:],ref,autojunk=False).get_matching_blocks()):
            return {}
    cuts = [0]
    for _,pos in starts[1:]:
        raw_cut = positions[pos]
        # Prefer a nearby punctuation boundary to cutting inside a word.
        choices = [k for k in range(max(cuts[-1]+1,raw_cut-2),min(len(text),raw_cut+3))
                   if text[k-1] in "。！？!?，,"]
        cuts.append(min(choices,key=lambda k:abs(k-raw_cut)) if choices else raw_cut)
    cuts.append(len(text))
    if any(b<=a for a,b in zip(cuts,cuts[1:])):
        return {}
    return {i:text[cuts[j]:cuts[j+1]] for j,(i,_) in enumerate(starts)}


def supplement(rounds, timelines, reviews):
    """Resolve each device turn once across this case, including delayed cumulative revisions."""
    decisions = dict(reviews)
    if not rounds or len({r.get("case_id") for r in rounds}) != 1:
        return decisions
    refs = [_units(r.get("expected_text") or "") for r in rounds]
    observations = defaultdict(list)
    invalid = set()
    claimed = defaultdict(set)
    for i, (m, events) in enumerate(zip(rounds, timelines)):
        for turn in (m.get("attribution") or {}).get("asr_turns", []):
            claimed[turn].add(i)
        end = rounds[i+1].get("question_device_start_ms") if i+1 < len(rounds) else None
        finals, seen = _window(m, events, end)
        invalid.update(seen - finals.keys())
        for key, point in finals.items():
            observations[key].append((i, point))
    proposals = defaultdict(list)
    for key, points in observations.items():
        if key in invalid:
            continue
        i,(seq,rev,text,_) = points[-1]
        if any(a[1][0] >= b[1][0] or a[1][1] >= b[1][1] or not b[1][2].startswith(a[1][2])
               for a,b in zip(points,points[1:])):
            continue
        if _units(text) in WAKE or "backchannel拒识" in text or blocked(rounds[i]):
            continue
        proof = dict(zip(SCOPE,key),record_seq=seq,revision=rev,observed_pc_turn=rounds[i].get("turn"))
        # A single final can span multiple PC questions. Include the previous
        # window even if the first observation was already delayed.
        lo = max(0,points[0][0]-1)
        scope = range(lo,i+1)
        if any(blocked(rounds[j]) or rounds[j].get("turn") != rounds[i].get("turn",0)-(i-j)
               or request_scope(proof, rounds[j].get("wake_event")) != "本次请求"
               or any(e.get("session_id") not in (None,key[3]) for e in window(rounds[j],timelines[j]))
               for j in scope):
            continue
        pieces = split_final(text,refs[lo:i+1]) if i>lo else {}
        if not pieces and len(points)>1:
            # Fall back to an earlier, fully separable revision. Do not revive
            # a late mixed final as the transcript of its original owner.
            for source, (seq0,rev0,earlier,_) in reversed(points[:-1]):
                pieces = split_final(earlier,refs[lo:source+1])
                if pieces:
                    proof.update(record_seq=seq0,revision=rev0,observed_pc_turn=rounds[source]["turn"])
                    break
            if not pieces:
                for j in claimed[key[-1]]:
                    original = rounds[j].get("asr_text") or ""
                    if text in original and i>j and i-j>=2 and rounds[j]["turn"] not in decisions:
                        decisions[rounds[j]["turn"]] = dict(status="review",original_text=original,
                            evidence=proof,basis="跨多轮累计终稿无法可靠拆分")
        if pieces:
            targets = {lo+j:part for j,part in pieces.items()}
            if claimed[key[-1]] - targets.keys():
                continue
            prefix = ""
            for j,part in targets.items():
                proposals[j].append((part,"累计终稿按问句顺序拆分",dict(proof,prefix_chars=len(_units(prefix)))))
                prefix += part
            continue
        if len(points)>1 or claimed[key[-1]]:
            continue
        m = rounds[i]
        if m.get("match_exclusion") in ("mixed_final","previous_turn_only") or m.get("match_status")=="ambiguous":
            continue
        origin = segment_origin(text,refs[i-1],refs[i],"zh",_units) if i else "current"
        if origin=="uncertain":
            continue
        j = i-1 if origin=="previous" else i
        if rounds[j].get("asr_text") or rounds[j].get("turn") in reviews:
            continue
        proposals[j].append((text,"迟到终稿归还" if j!=i else "窗口唯一正文终稿",proof))
    # Older logs sometimes omit turn or revision. A single, complete final
    # inside this request can still be used if it is not claimed elsewhere.
    for i,(m,events) in enumerate(zip(rounds,timelines)):
        if (blocked(m) or m.get("asr_text") or m.get("match_exclusion") or m.get("match_status")=="ambiguous"
                or m.get("turn") in decisions or i in proposals):
            continue
        finals = [e for e in window(m,events) if e.get("event")=="ASR_FINAL"]
        if len(finals)!=1:
            continue
        e = finals[0]
        text = e.get("text") or ""
        if (not e.get("complete") or not e.get("session_id") or e.get("parts",1)!=1
                or _units(text) in WAKE | {""} or "backchannel拒识" in text
                or e.get("capture_source")=="s50_asr_dump" or claimed.get(e.get("turn"))
                or (e.get("turn") and e.get("revision") is not None and e.get("record_seq") is not None)):
            continue
        if i and segment_origin(text,refs[i-1],refs[i],"zh",_units)!="current":
            continue
        if any(j!=i and (other.get("asr_text")==text or any(
                f.get("event")=="ASR_FINAL" and f.get("session_id")==e["session_id"]
                and (f.get("text")==text or (e.get("turn") and e.get("turn")==f.get("turn")))
                for f in timelines[j])) for j,other in enumerate(rounds)):
            continue
        proof = {k:e.get(k) for k in (*SCOPE,"record_seq","revision")}
        proposals[i].append((text,"窗口唯一正文终稿",proof))
    for j,items in proposals.items():
        m = rounds[j]
        if len(items)!=1 or not m.get("turn"):
            continue
        text,basis,proof = items[0]
        existing = reviews.get(m["turn"],{})
        if existing.get("status")=="corrected":
            continue
        decisions[m["turn"]] = dict(status="corrected",text=text,basis=basis,evidence=proof,
                                     original_text=m.get("asr_text"),rule="window-v2",inferred=True)
    return decisions


def owned_text_events(meta,events):
    """Only time an event in this window that actually shows this slice."""
    ownership = meta.get("asr_ownership") or {}
    if not ownership.get("inferred"):
        return events
    proof = ownership["evidence"]
    offset = proof.get("prefix_chars",0)
    body = _units(ownership["text"])
    result = []
    for e in events:
        if e.get("event") not in ("ASR_FIRST_TEXT","ASR_TEXT","ASR_FINAL"):
            result.append(e)
            continue
        fragment = _units(e.get("text") or "")[offset:]
        if (all(e.get(k)==proof[k] for k in SCOPE) and fragment and
                (fragment.startswith(body) or body.startswith(fragment))):
            result.append(e)
        else:
            result.append(dict(e,suppressed=True))
    return result


def partial_text(meta, events):
    if blocked(meta) or meta.get("match_status")=="ambiguous" or meta.get("match_exclusion"):
        return ""
    rows = window(meta,events)
    if any(e.get("event")=="ASR_FINAL" for e in rows):
        return ""
    candidates = [e for e in rows if e.get("event") in ("ASR_FIRST_TEXT","ASR_TEXT")
                  and _units(e.get("text") or "") not in WAKE | {""}]
    if len({(e.get("session_id"),e.get("turn")) for e in candidates}) != 1:
        return ""
    return candidates[-1]["text"]


def mos_caption(meta, events, prior, case_captions=()):
    """A non-final caption is a pronunciation aid only, never a text answer."""
    review = meta.get("attribution") or {}
    linked = review.get("outputs") or []
    if (meta.get("match_status") != "matched" or not meta.get("tts_first_output")
            or meta.get("match_exclusion") in ("mixed_final", "previous_turn_only")
            or review.get("reply_reassigned") or review.get("reply_source_turns")
            or not linked or any(o.get("source_turn") != meta.get("turn") for o in linked)):
        return ""
    rows = window(meta, events)
    bot = [e for e in rows if e.get("event") == "TTS_TEXT"]
    # A v84 player can flush the previous subtitle at the next question.
    # Match only a bot already observed in this window and verified by the
    # same request, session, process and playback hash. This is an audio aid.
    from echo_eval.judge.dialogue_links import device_hash, scope, verified_response
    verified = verified_response(meta, events[meta["question_event_index"]:] if rows else [])
    if verified:
        owner = scope(verified[0])
        def ours(e):
            return (scope(e) == owner and isinstance(e.get("turn"),str)
                    and device_hash(e["turn"]) == linked[0]["response_hash"])
        bot = [e for e in bot if ours(e)]
        if bot:
            seen = {e.get("record_seq") for e in bot}
            for e in case_captions:
                seq = e.get("record_seq")
                if (type(seq) is int and seq not in seen and e.get("event") == "TTS_TEXT"
                        and ours(e) and e.get("complete") is False
                        and not any(e.get(k) for k in ("gap","suppressed","interrupted","afterAudioClosed"))):
                    bot.append(e)
                    seen.add(seq)
            bot.sort(key=lambda e:e.get("record_seq") or 0)
    if not bot or any(e.get("complete") for e in bot):
        return ""
    last = bot[-1]
    sid, turn = last.get("session_id"), last.get("turn")
    if (not sid or not turn or (sid, turn) in prior
            or any((e.get("session_id"),e.get("turn")) != (sid,turn) for e in bot)
            or any(e.get("event")=="ASR_FINAL" and _units(e.get("text") or "") in WAKE for e in rows)):
        return ""
    owners = set(review.get("asr_turns") or [])
    if meta.get("asr_turn"):
        owners.add(meta["asr_turn"])
    outputs = [e for e in rows if e.get("event") == "TTS_FIRST_OUTPUT"]
    def token(e):
        return (e.get("session_id"), e.get("record_seq"), e.get("output_epoch"))
    if (not owners or not outputs or {token(e) for e in outputs} != {token(o) for o in linked}
            or any(o.get("session_id") != sid or o.get("record_seq") is None for o in linked)
            or any(e.get("request_turn") and e["request_turn"] not in owners for e in bot + outputs)):
        return ""
    parts = [e for e in bot if all(e.get(k)==last.get(k) for k in ("revision","text_id","utterance"))]
    text = joined_parts(parts) or ""
    if not text.strip() or any(w in _units(text)[:9] for w in WAKE):
        return ""
    return text


def window_reply(meta, events, prior):
    """Keep only a unique complete, non-wake bot response in this PC window."""
    rows = window(meta,events)
    if not rows or meta.get("match_exclusion") in ("mixed_final","previous_turn_only"):
        return "", ""
    owners = set((meta.get("attribution") or {}).get("asr_turns",[]))
    if meta.get("asr_turn"):
        owners.add(meta["asr_turn"])
    wake_turns = {e.get("turn") for e in rows if e.get("event")=="ASR_FINAL"
                  and _units(e.get("text") or "") in WAKE}
    bot = [e for e in rows if e.get("event")=="TTS_TEXT"]
    if not bot or len({(e.get("session_id"),e.get("turn")) for e in bot})!=1:
        return "", ""
    last = bot[-1]
    if not last.get("complete") or not last.get("turn") or not last.get("session_id"):
        return "", ""
    if (last["session_id"],last["turn"]) in prior:
        return "", ""
    requests = {e["request_turn"] for e in bot if e.get("request_turn")}
    if requests & wake_turns or (requests and (len(requests)!=1 or not requests <= owners)):
        return "", ""
    if not requests and (wake_turns or meta.get("match_status")=="ambiguous"
                         or any(e.get("event")=="TTS_FIRST_OUTPUT" and e.get("request_turn")
                                and e["request_turn"] not in owners for e in rows)):
        return "", ""
    if any(e.get("event")=="ASR_FINAL" and e.get("text") and e.get("turn") not in wake_turns
           for e in rows[rows.index(bot[0])+1:]) and not requests:
        return "", ""
    parts = [e for e in bot if e.get("complete") and all(e.get(k)==last.get(k)
             for k in ("revision","text_id","utterance"))]
    text = joined_parts(parts) or ""
    if not text.strip() or any(w in _units(text)[:9] for w in WAKE):
        return "", ""
    return text, "请求标识关联字幕" if requests else "推定·窗口唯一最终字幕"
