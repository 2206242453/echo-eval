"""Resolve adjacent PC questions after capture, retaining the original window scores."""
from collections import defaultdict
from difflib import SequenceMatcher
import subprocess

from echo_eval.judge.dialogue_wer import word_error
from echo_eval.judge.dialogue_links import OutputLinks, corroborate_dump, verified_response


def segment_origin(text, previous, current, language, normalize):
    """Only move a separate final when it predominantly reproduces a distinctive previous phrase."""
    def tokens(value):
        value = normalize(value)
        return value if language.lower().startswith(("zh", "ja")) else value.split()

    phrase, left, right = map(tokens, (text, previous, current))
    minimum = 4 if isinstance(phrase, str) else 3
    if not phrase:
        return "current"
    if phrase == left == right:
        return "uncertain"
    def support(ref, other):
        blocks = SequenceMatcher(None, phrase, ref, autojunk=False).get_matching_blocks()
        distinct = max((b.size for b in blocks if b.size and not any(
            other[j:j+b.size] == phrase[b.a:b.a+b.size] for j in range(len(other)-b.size+1))), default=0)
        coverage = sum(b.size for b in blocks if b.size >= 2) / len(phrase)
        return distinct, coverage
    prev, coverage = support(left, right)
    curr, _ = support(right, left)
    if prev >= minimum:
        return "previous" if coverage >= 0.72 and curr < minimum else "uncertain"
    if not curr and len(phrase) >= minimum and coverage >= 0.72:
        return "uncertain"
    return "current"


def identity(e):
    return e.get("request_id"), e.get("generation"), e.get("session_id"), e.get("turn")


def reconcile_rounds(rounds, windows, dump_segments, normalize, score=word_error, playback_states=()):
    """Mutate final score fields only. windows contain the captured, post-question events."""
    if all(r.get("attribution") for r in rounds if r.get("question_playback_completed")):
        return
    owners = {}
    phrases = {}
    order = {}
    sessions = []
    affected = set()
    uncertain = set()
    changes = defaultdict(list)
    mixed = defaultdict(list)
    late_segments = defaultdict(list)
    raw = [dict(r) for r in rounds]
    protected = {"capture_error", "interrupted", "boundary_unconfirmed", "wake_unconfirmed"}
    for i, (r, events, extra) in enumerate(zip(raw, windows, dump_segments)):
        wake = r.get("wake_event") or {}
        req, gen = wake.get("request_id"), wake.get("generation")
        segments = [s for s in r.get("asr_segments", ()) if s.get("scope") == "本次请求" and not s.get("before_question")]
        current_sessions = {(req, gen, e["session_id"]) for e in [*events, *segments, *extra]
                            if req and gen is not None and e.get("session_id") and e.get("request_id") == req
                            and e.get("generation") == gen}
        sessions.append(current_sessions)
        if not r.get("question_playback_completed") or r["outcome"] in protected:
            continue
        for s in [*segments, *extra]:
            key = identity(s)
            text = s.get("text")
            if not text or not all(k is not None for k in key) or key[:3] not in current_sessions:
                continue
            if (normalize(text) in ("小翼管家","小艺管家","小管家","小鸡我到家")
                    and normalize(text) != normalize(r["expected_text"])):
                continue
            rev = str(s.get("revision", ""))
            rank = int(rev) if rev.isdigit() else -1
            if key in phrases and rank <= phrases[key][0]:
                if rank == phrases[key][0] and text != phrases[key][1]:
                    uncertain.update(j for j in (i,owners[key]) if j is not None)
                    owners[key] = None
                continue
            if key in phrases and owners[key] != i:
                # A later revision belongs with its first observation.
                phrases[key] = (rank, text)
                if owners[key] is not None:
                    affected.add(owners[key])
                continue
            prev = raw[i-1] if i else {}
            adjacent = (i and prev.get("question_playback_completed") and r["turn"] == prev["turn"] + 1
                        and r.get("case_id") == prev.get("case_id") and sessions[i-1] == current_sessions == {key[:3]})
            origin = segment_origin(text, prev["expected_text"], r["expected_text"], r.get("language") or "zh", normalize) if adjacent else "current"
            owner = i
            if origin != "current":
                affected.update((i-1,i))
                if origin == "previous":
                    owner = i-1
                    late_segments[i].append(key[-1])
                    changes[i-1].append(f"收回第 {r['turn']} 轮记录的终稿 {key[-1]}")
                    changes[i].append(f"终稿 {key[-1]} 归第 {prev['turn']} 轮")
                else:
                    owner = None
                    uncertain.update((i-1,i))
                    # A shared expression alone is not evidence of a mixed capture.
                    def distinctive(reference, other):
                        value, ref, rival = map(normalize, (text, reference, other))
                        return any(b.size >= 4 and value[b.a:b.a+b.size] not in rival
                                   for b in SequenceMatcher(None,value,ref,autojunk=False).get_matching_blocks())
                    if (distinctive(prev["expected_text"], r["expected_text"])
                            and distinctive(r["expected_text"], prev["expected_text"])):
                        for j in (i-1,i):
                            mixed[j].append(dict(asr_turn=key[-1], source_turn=r["turn"], text=text))
                    changes[i].append(f"终稿 {key[-1]} 的相邻问句归属待确认")
            if s.get("offline_dump") or s.get("case_review_recovered"):
                affected.add(i)
            phrases[key] = (rank,text)
            owners[key] = owner
            order.setdefault(key,(i,s.get("order_ms",0),len(order)))

    # Score each observed output once. A transferred success also needs the source
    # window's completed-playback verdict for that specific answer.
    transfers = []
    output_owners = {}
    confirmed = []
    for events, extra in zip(windows,dump_segments):
        confirmed.extend(item for final in extra if (item:=corroborate_dump(final,events)))
    links = OutputLinks([*windows,confirmed], playback_states)
    for i, (r, events) in enumerate(zip(raw, windows)):
        if r["outcome"] in protected:
            continue
        proof = r.get("tts_output_association") or {}
        linked_turn = proof.get("asr_turn") or r.get("asr_turn")
        output_keys = set()
        for e in events:
            if e.get("event") != "TTS_FIRST_OUTPUT":
                continue
            resolved = links.resolve(e, proof)
            turn = resolved["asr_turn"] if resolved else None
            key = (*identity(e)[:3],turn)
            if key in owners and owners[key] is not None:
                token = (*key[:3],e.get("run"),e.get("record_seq"),e.get("output_epoch"))
                if token[-2:] != (None,None):
                    output_owners.setdefault(token,(owners[key],i,resolved))
            if turn == linked_turn and key in owners:
                output_keys.add(key)
        # An unlabelled or ambiguous old output must not stay successful solely
        # because its ASR used to be in this window.
        candidates = {k for k in owners if k[:3] in sessions[i] and k[-1] == linked_turn}
        if not r.get("tts_first_output") or not candidates or all(owners[k] == i for k in candidates):
            continue
        affected.add(i)
        target = owners[next(iter(output_keys))] if len(output_keys)==1 else None
        transfers.append((i,target,r))

    metric_fields = ("word_errors","reference_words","reference_tokens","recognized_tokens","wer","sentence_match")
    for i,r in enumerate(rounds):
        if not r.get("question_playback_completed"):
            continue
        r["window_result"] = {k:v for k,v in raw[i].items() if k in (
            "asr_text","asr_turn","wer","sentence_match","note","outcome","missing_asr_kind","tts_first_output",
            "reply_text","reply_asr_text","asr_log_latency_ms","tts_log_latency_ms","tts_output_association")}
        review = r["attribution"] = {"status":"window", "notes":changes[i]}
        if i not in affected and i not in uncertain:
            if r.get("missing_asr_kind") == "empty_final":
                review["status"] = "empty_in_window"
                r["note"] = "同一用例复核后仅有空 ASR 终稿，本轮失败"
            continue
        assigned = sorted((k for k,v in owners.items() if v==i),key=order.__getitem__)
        review["asr_turns"] = [k[-1] for k in assigned]
        review["status"] = "uncertain" if i in uncertain or not assigned else "reconciled"
        for field in metric_fields:
            r.pop(field,None)
        r.pop("missing_asr_kind",None)
        r.pop("empty_final_session_id",None)
        r.pop("asr_log_latency_ms",None)
        r["asr_text"] = None
        if assigned:
            sep = "" if (r.get("language") or "zh").lower().startswith(("zh","ja")) else " "
            text = sep.join(phrases[k][1] for k in assigned)
            r["asr_text"] = text
        if review["status"] == "reconciled":
            r["sentence_match"] = normalize(text) == normalize(r["expected_text"])
            try:
                r.update(score(normalize(r["expected_text"]), normalize(text), r.get("language") or "zh"))
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                changes[i].append(f"WER 未计算：{exc}")
            if len(assigned)>1:
                changes[i].append(f"按顺序拼接 {len(assigned)} 段 ASR 终稿")
        else:
            if assigned:
                review["partial_asr"] = True
                changes[i].append("仅展示具有唯一归属的 ASR 片段；另有终稿归属不清，整句 WER 留空")
            else:
                changes[i].append("本轮 ASR 归属待确认，WER 留空")
        r["wer_note"] = "；".join(changes[i]) or "按同一会话的终稿复核"
        if r["outcome"] == "asr_body_missing":
            r.update(outcome="reply_unconfirmed",note="ASR 已跨轮复核，尚未确认本问回复")

    for i,target,source in transfers:
        r = rounds[i]
        r.update(tts_first_output=False, reply_text=None, reply_asr_text=None, playback_end_confirmed=False)
        for k in ("asr_turn","asr_utterance","tts_output_association","tts_log_latency_ms"):
            r.pop(k,None)
        if r["outcome"]=="reply_output_logged":
            r.update(outcome="reply_unconfirmed",note="窗口内播报属于其他问句或归属待确认")
        r["attribution"]["reply_reassigned"] = True
    for token,(owner,source,resolved) in output_owners.items():
        r = rounds[owner]
        if not r.get("attribution"):
            continue
        r["attribution"].setdefault("outputs",[]).append(dict(resolved,source_turn=rounds[source]["turn"],
            session_id=token[2],record_seq=token[-2],output_epoch=token[-1]))
        if not r.get("tts_first_output"):
            r["tts_first_output"] = True
            if r["outcome"] == "asr_body_missing" and r.get("asr_text"):
                r.update(outcome="reply_unconfirmed",note="已关联正文首输出，尚未确认播完")
    for i,target,source in transfers:
        if target is None or target==i or rounds[target]["outcome"] in protected:
            continue
        r = rounds[target]
        r["tts_first_output"] = True
        r["attribution"].setdefault("reply_source_turns",[]).append(source["turn"])
        if (source["outcome"]=="reply_output_logged" and r["outcome"] in ("reply_unconfirmed","asr_body_missing")
                and r.get("recording_end_reason") not in ("interrupted_reply_ready","session_finished")):
            r.update(outcome="reply_output_logged",note=f"第 {source['turn']} 轮窗口确认了本问回复",
                     reply_text=source.get("reply_text"),reply_asr_text=source.get("reply_asr_text"),
                     playback_end_confirmed=False)

    for i,r in enumerate(rounds):
        review = r.get("attribution")
        if not review:
            continue
        keys = sorted((k for k,owner in owners.items() if owner == i), key=order.__getitem__)
        review["asr_turns"] = [k[-1] for k in keys]
        outputs = sorted(review.get("outputs", []), key=lambda item: item.get("output_ms", float("inf")))
        # These are originally scored against the capture window. Rebuild them
        # from the final owner even when only a different segment was reassigned.
        r.pop("tts_log_latency_ms",None)
        r.pop("asr_log_latency_ms",None)
        if outputs:
            review["outputs"] = outputs
        if r.get("asr_text") and outputs:
            r["match_status"] = "matched"
            first = outputs[0]
            if first.get("latency_ms") is not None:
                r["tts_log_latency_ms"] = first["latency_ms"]
                review["tts_latency_basis"] = first["latency_basis"]
        elif review["status"] == "empty_in_window":
            r["match_status"] = "empty_asr"
            r["outcome"] = "asr_body_missing"
            for field in (*metric_fields, "asr_log_latency_ms", "tts_log_latency_ms"):
                r.pop(field, None)
        elif review["status"] == "uncertain":
            r["match_status"] = "ambiguous"
        else:
            r["match_status"] = "no_linked_output" if r.get("asr_text") else "no_asr"
        if mixed[i]:
            review["mixed_finals"] = mixed[i]
        if late_segments[i]:
            review["previous_turn_finals"] = late_segments[i]
        if r["match_status"] != "matched":
            stop = r.get("device_session_stop") or {}
            if stop.get("reason") == "ERROR" and stop.get("failureLayerHash") == "sha256_613aa7bb72d3d082a45f9b505378eb45":
                r["match_exclusion"] = "websocket_error"
            elif (stop.get("reason")=="ERROR" and stop.get("lifecycle")=="PREPARING"
                    and stop.get("bound")=="NOT_READY" and not r.get("asr_text") and not outputs):
                r["match_exclusion"] = "device_prepare_error"
            elif r["match_status"] == "empty_asr" or r.get("missing_asr_kind") == "backchannel_rejected":
                r["match_exclusion"] = r.get("missing_asr_kind") or "empty_final"
            elif mixed[i] and r["match_status"] == "ambiguous":
                r["match_exclusion"] = "mixed_final"
            elif not keys and late_segments[i] and r["match_status"] == "ambiguous":
                r["match_exclusion"] = "previous_turn_only"
        if keys and r.get("asr_text"):
            first_values = set(links.first_text.get((keys[0][:3], keys[0][-1]), []))
            if len(first_values) == 1:
                r["asr_log_latency_ms"] = first_values.pop()
            seen = [item for key in keys for item in links.text_observations.get((key[:3], key[-1]), ())]
            if seen:
                priority = {"ASR_FIRST_TEXT":0, "ASR_TEXT":1, "ASR_FINAL":2}
                ms, kind = min(seen, key=lambda item: (item[0], priority[item[1]]))
                review["first_asr_observed"] = {"device_ms":ms, "event":kind}
        if (r.get("recording_end_reason") == "unlinked_playback_drained" and r["outcome"] == "reply_unconfirmed"
                and r.get("local_playback_drained_positions") and type(r.get("local_drain_record_seq")) is int):
            confirmed = verified_response(r, windows[i])
            if not confirmed:
                continue
            first_seq = confirmed[0]["record_seq"]
            if (confirmed[-1]["record_seq"] > r["local_drain_record_seq"]
                    or any(e.get("event") in ("INTERRUPT_REQUESTED", "INTERRUPT_STOPPED", "ASR_FINAL")
                           and (type(e.get("record_seq")) is not int or e["record_seq"] > first_seq)
                           for e in windows[i])):
                continue
            # Retain the original end reason and window verdict for audit.
            review["drain_confirmed_by"] = "playback_epoch_caption_hash"
            r.update(asr_turn=review["asr_turns"][0], playback_end_confirmed=True,
                     outcome="reply_output_logged", note="播放器已停止推进且录音静音，同一回复的播放周期与字幕匹配")
