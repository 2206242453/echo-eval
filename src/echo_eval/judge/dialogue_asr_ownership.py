"""Attribute cumulative ASR_FINAL revisions to adjacent, actually played PC questions."""
from difflib import SequenceMatcher
import subprocess
import unicodedata

from echo_eval.runner.voice_clock import device_event_ms

SCOPE = ("run", "request_id", "generation", "session_id", "turn")


def _units(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _window(meta, events, end):
    from echo_eval.runner.dialogue_voice import joined_parts
    start = meta.get("question_device_start_ms")
    wake = meta.get("wake_event") or {}
    if (not meta.get("question_playback_completed") or type(start) is not int
            or end is not None and (type(end) is not int or end<=start)
            or not (wake.get("run") or wake.get("request_id"))):
        return {}, set()
    fragments, blocked = {}, set()
    for event in events:
        if event.get("event") != "ASR_FINAL" or event.get("capture_source") == "s50_asr_dump":
            continue
        key = tuple(event.get(k) for k in SCOPE)
        if None in key or any(wake.get(k) is not None and wake[k] != event[k] for k in SCOPE[:-1]):
            continue
        when = device_event_ms(event)
        if when is None:
            continue
        if when < start or (end is not None and when >= end):
            continue
        seq, rev, text = event.get("record_seq"), str(event.get("revision","")), event.get("text")
        if (type(seq) is not int or not rev.isdecimal() or event.get("complete") is not True
                or any(event.get(k) for k in ("gap","suppressed","interrupted","afterAudioClosed"))
                or not isinstance(text,str)):
            blocked.add(key)
            continue
        revision = (int(rev), event.get("text_id"), event.get("utterance"))
        rows = fragments.setdefault(key,{}).setdefault(revision,{})
        if seq in rows and any(rows[seq][0].get(k)!=event.get(k) for k in ("text","part","parts","time")):
            blocked.add(key)
        rows[seq] = (event,when)
    result = {}
    for key, revisions in fragments.items():
        ordered = []
        for (rev,_,_), rows in revisions.items():
            text = joined_parts([r[0] for _,r in sorted(rows.items())])
            if not text or not _units(text):
                blocked.add(key)
                continue
            seq = max(rows)
            ordered.append((seq, (rev,text,rows[seq][1])))
        ordered.sort()
        if any(b[0] < a[0] or (b[0] == a[0] and b[1] != a[1]) or b[2] < a[2]
               for (_,a),(_,b) in zip(ordered,ordered[1:])):
            blocked.add(key)
        if key not in blocked:
            seq, (rev,text,when) = ordered[-1]
            result[key] = (seq,rev,text,when)
    return result, set(fragments) | blocked


def _distinct_question(suffix, previous, current):
    # A delayed completion of the previous question can also have a strict
    # prefix. Use the references only to check ownership, never to edit ASR text.
    delta, left, right = map(_units,(suffix,previous,current))
    if not right or left == right:
        return False
    matches = SequenceMatcher(None,delta,right,autojunk=False).get_matching_blocks()
    return any(b.size >= min(3,len(right)) and delta[b.a:b.a+b.size] not in left for b in matches)


def case_reviews(rounds, timelines):
    """Return decisions by PC turn. No reuse of native identity across cases or missing windows."""
    if (len(rounds) < 2 or len(timelines) != len(rounds)
            or not rounds[0].get("case_id") or any(r.get("case_id")!=rounds[0]["case_id"] for r in rounds)):
        return {}
    decisions, seen, windows = {}, set(), []
    prior = None
    for i, meta in enumerate(rounds):
        end = rounds[i+1].get("question_device_start_ms") if i+1 < len(rounds) else None
        observations, keys = _window(meta, timelines[i], end)
        windows.append((observations,keys))
        current = None
        if len(keys)==1 and len(observations)==1:
            key, point = next(iter(observations.items()))
            current = (meta, key, point, key not in seen)
        if prior and current:
            before, old_key, old, first_seen = prior
            after, key, new, _ = current
            left, right = before.get("turn"), after.get("turn")
            adjacent = (type(left) is int and right==left+1 and before.get("case_id") is not None
                        and before["case_id"]==after.get("case_id") and old_key==key
                        and new[0]>old[0] and new[3]>old[3])
            if adjacent and new[2]!=old[2]:
                delta = new[2][len(old[2]):] if new[2].startswith(old[2]) else ""
                proof = dict(zip(SCOPE, key))
                proof.update(previous_seq=old[0], record_seq=new[0], previous_revision=old[1], revision=new[1])
                previous_ref, current_ref = before.get("expected_text",""), after.get("expected_text","")
                safe = (new[1]>old[1] and _distinct_question(delta,previous_ref,current_ref)
                        and not _distinct_question(delta,current_ref,previous_ref))
                if (not safe and delta and _units(new[2]) == _units(previous_ref)
                        and _units(previous_ref) != _units(current_ref)):
                    prior = current
                    seen.update(keys)
                    continue
                if safe:
                    if left not in decisions:
                        anchor = first_seen and (i==1 or bool(rounds[i-2].get("question_playback_completed"))
                            and not _distinct_question(old[2],previous_ref,rounds[i-2].get("expected_text","")))
                        decisions[left] = dict(status="corrected" if anchor else "review",
                            text=old[2] if anchor else None, basis="本轮窗口末条终稿" if anchor else "累计起点归属不清",
                            evidence=dict(proof,record_seq=old[0],revision=old[1],next_seq=new[0]))
                    decisions[right] = dict(status="corrected",text=delta,basis="相邻窗口累计终稿的新增原文",evidence=proof)
                else:
                    # Keep an already established earlier boundary. Suppress a
                    # carried-back final if this transition cannot be separated.
                    if left not in decisions and before.get("asr_text") not in (None,old[2]):
                        decisions[left] = dict(status="review",text=None,basis="跨窗口修订无法确认前轮尾界",evidence=proof)
                    decisions[right] = dict(status="review",text=None,basis="跨窗口终稿改写或新增内容归属不唯一",evidence=proof)
        prior = current
        seen.update(keys)
    # A mixed window can defeat exact prefix splitting. If the original scorer
    # assigned a later native final containing both questions to the earlier
    # one, keep an audit entry instead of scoring the contaminated transcript.
    for i, meta in enumerate(rounds):
        text = meta.get("asr_text")
        if not text or meta.get("turn") in decisions:
            continue
        for j in range(i+1,len(rounds)):
            later = rounds[j]
            for key, (seq,rev,observed,_) in windows[j][0].items():
                if (key in windows[i][1] and observed==text
                        and _distinct_question(text,meta.get("expected_text",""),later.get("expected_text",""))
                        and _distinct_question(text,later.get("expected_text",""),meta.get("expected_text",""))):
                    proof = dict(zip(SCOPE,key),record_seq=seq,revision=rev,observed_pc_turn=later["turn"])
                    decisions[meta["turn"]] = dict(status="review",text=None,basis="后续窗口终稿混有两轮问句，无法唯一拆分",evidence=proof)
                    if later["turn"] not in decisions and not later.get("asr_text"):
                        decisions[later["turn"]] = dict(status="review",text=None,basis="混合终稿无法唯一拆分",evidence=proof)
    for meta in rounds:
        item = decisions.get(meta.get("turn"))
        if not item: continue
        existing = meta.get("attribution") or {}
        ids = existing.get("asr_turns") or []
        if (existing.get("status") in ("uncertain","empty_in_window") or meta.get("missing_asr_kind")=="empty_final"
                or meta.get("outcome") in ("interrupted","capture_error","boundary_unconfirmed","wake_unconfirmed")
                or any(native!=item["evidence"]["turn"] for native in ids)):
            item.update(status="review", text=None, basis="窗口存在冲突、空终稿或不完整的采集证据")
        item.update(rule="cumulative-final-v1", original_text=meta.get("asr_text"))
    return decisions


def attach_word_scores(rounds, decisions):
    from echo_eval.judge.dialogue_wer import normalized, word_errors
    groups = {}
    for meta in rounds:
        decision = decisions.get(meta.get("turn"))
        if decision and decision["status"]=="corrected" and meta.get("transcript_reliable",True):
            group = groups.setdefault(meta.get("language") or "zh",[])
            ref, text = normalized(meta["expected_text"]), normalized(decision["text"])
            group.append((decision,ref,text))
            decision["sentence_match"] = ref==text
    for language, group in groups.items():
        try:
            results=word_errors([(ref,text) for _,ref,text in group],language)
        except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
            for decision,_,_ in group:
                decision["wer_error"]=str(exc)
            continue
        for (decision,_,_), result in zip(group,results):
            decision.update({k:result[k] for k in ("word_errors","reference_words","wer")})
