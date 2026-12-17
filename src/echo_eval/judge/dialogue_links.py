"""Link actual S50 outputs to ASR finals across recorded PC question windows."""
from collections import Counter, defaultdict
from hashlib import sha256

from echo_eval.runner.voice_clock import device_event_ms


def device_ms(event):
    if event.get("capture_source") == "s50_asr_dump" and type(event.get("observed_at_ms")) is int:
        return event["observed_at_ms"]
    return device_event_ms(event)


def scope(event):
    return tuple(event.get(k) for k in ("request_id", "generation", "session_id", "run"))


def device_hash(value):
    return "sha256_" + sha256(value.encode()).hexdigest()[:32]


def corroborate_dump(final, events, since_ms=0):
    """The dump has a user turn but omits run/utterance. Require the exact live transcript."""
    at = final.get("observed_at_ms")
    if not final.get("text") or type(at) is not int:
        return None
    identity = tuple(final.get(k) for k in ("request_id","generation","session_id","turn"))
    if any(x is None for x in identity):
        return None
    matches = {(e["run"],e["utterance"]) for e in events
               if e.get("event") in ("ASR_TEXT","ASR_FIRST_TEXT") and not any(e.get(k) for k in ("gap","suppressed","interrupted"))
               and e.get("run") and e.get("utterance") is not None and e.get("text")==final["text"]
               and tuple(e.get(k) for k in ("request_id","generation","session_id","turn"))==identity
               and (ms:=device_ms(e)) is not None and since_ms <= ms <= at}
    if len(matches)==1:
        run, utterance=matches.pop()
        return dict(final,run=run,utterance=utterance,corroboration="live_text_and_final_dump")
    return None


METRIC_COLUMNS = ("归属排除原因", "问句首字至首个可见ASR文本(ms)", "ASR文本事件",
                  "问句首字至TTS首输出估算(ms)", "问句尾字至TTS首输出估算(ms)",
                  "端到端声学首音估算(ms)", "录音零点设备时钟区间宽度(ms)")


def metric_values(row):
    metrics = row.get("voice_metrics") or {}
    return [row.get("match_exclusion"), *(metrics.get(key) for key in
            ("asr_observed_ms", "asr_event", "tts_from_question_ms", "first_output_from_tail_ms",
             "first_audio_ms", "device_clock_interval_ms"))]


def match_summary(cases, records, stopped=False):
    totals = Counter(matched=0, eligible=0, played=0, planned=0, pending=0, unplayed_unexplained=0)
    excluded = Counter()
    coverage = Counter()
    for i, case in enumerate(cases):
        record = records[i] if i < len(records) else {}
        turns = record.get("rounds", [record] if record else [])
        pending = (not record or record.get("outcome") == "in_progress") and not stopped
        last = turns[-1] if turns else {}
        stop = record.get("device_session_stop") or last.get("device_session_stop") or {}
        skipped = None
        if stop.get("reason") == "ERROR" and stop.get("failureLayerHash") == "sha256_613aa7bb72d3d082a45f9b505378eb45":
            skipped = "websocket_error"
        elif stop.get("reason")=="ERROR" and stop.get("lifecycle")=="PREPARING" and stop.get("bound")=="NOT_READY":
            skipped = "device_prepare_error"
        elif stop.get("reason") == "IDLE_TIMEOUT" and last.get("missing_asr_kind") == "empty_final":
            skipped = "empty_final"
        for j in range(len(case.rounds)):
            totals["planned"] += 1
            row = turns[j] if j < len(turns) else {}
            played = bool(row.get("question_playback_completed"))
            totals["played"] += played
            if pending and not row.get("attribution"):
                totals["pending"] += 1
                continue
            metrics = {**row, **(row.get("voice_metrics") or {})}
            for name in ("wer","sentence_match","asr_log_latency_ms","tts_log_latency_ms","asr_observed_ms",
                         "tts_from_question_ms","first_output_from_tail_ms","first_audio_ms"):
                coverage[name] += metrics.get(name) is not None
            if row.get("match_status")=="matched" and row.get("asr_text") and (row.get("attribution") or {}).get("outputs"):
                totals["matched"] += 1
            elif reason := (row.get("match_exclusion") if played else skipped):
                excluded[reason] += 1
                continue
            totals["eligible"] += 1
            totals["unplayed_unexplained"] += not played
    return dict(totals, excluded=dict(excluded), coverage=dict(coverage),
                eligible_rate=totals["matched"]/totals["eligible"] if totals["eligible"] else None,
                played_rate=totals["matched"]/totals["played"] if totals["played"] else None)


class OutputLinks:
    """Prefer a wire request_turn; otherwise require a scoped player and subtitle identity."""

    def __init__(self, windows, states):
        self.finals = defaultdict(list)
        self.utterances = defaultdict(set)
        self.captions = defaultdict(dict)
        self.players = defaultdict(list)
        self.first_text = defaultdict(list)
        self.text_observations = defaultdict(list)
        for row in windows:
            for e in row:
                if e.get("suppressed") or e.get("gap") or not e.get("turn"):
                    continue
                owner = scope(e)
                text = e.get("text")
                if not text:
                    continue
                if e.get("event") in ("ASR_FIRST_TEXT","ASR_TEXT","ASR_FINAL"):
                    ms = device_ms(e)
                    if ms is not None:
                        self.text_observations[owner[:3], e["turn"]].append((ms, e["event"]))
                if e.get("event") == "ASR_FINAL" and e.get("complete") is not False:
                    self.finals[owner, e["turn"]].append(e)
                    if e.get("utterance") is not None:
                        self.utterances[owner, e["utterance"]].add(e["turn"])
                elif e.get("event") == "ASR_FIRST_TEXT" and e.get("basis") == "first_audio_sent_to_first_asr_text":
                    if isinstance(e.get("latency_ms"), (float,int)) and e["latency_ms"] >= 0:
                        self.first_text[owner[:3], e["turn"]].append(e["latency_ms"])
                elif e.get("event") == "TTS_TEXT" and not e.get("interrupted"):
                    self.captions[owner, device_hash(e["turn"])][e.get("utterance"), e.get("request_turn")] = e["turn"]
        for ms, f in states:
            if (f.get("stage") == "interaction" and f.get("lifecycle") == "ACTIVE"
                    and f.get("playback") in ("PLAYING","DRAINING") and str(f.get("playedFrames","")).isdigit()
                    and int(f["playedFrames"]) > 0):
                key = f.get("generation"), f.get("epoch"), f.get("requestHash"), f.get("sessionHash")
                self.players[key].append((ms, f.get("responseHash")))

    def resolve(self, event, proof):
        owner = scope(event)
        stamp = device_ms(event)
        turn = event.get("request_turn")
        method = "request_turn"
        if not turn and (proof.get("output_record_seq") is not None
                and (proof["output_record_seq"],proof.get("session_id")) ==
                    (event.get("record_seq"),event.get("session_id"))):
            turn = proof.get("asr_turn")
            method = "live_" + str(proof.get("basis") or "association")
        response = None
        if stamp is not None and all(k is not None for k in owner):
            key = str(owner[1]), str(event.get("output_epoch")), device_hash(owner[0]), device_hash(owner[2])
            # The first playing snapshot belongs to this output. A later response can
            # take over the same epoch while the old AudioTrack still has queued frames.
            near = sorted((ms,h) for ms,h in self.players[key] if stamp-120 <= ms <= stamp+1200 and h)
            if near:
                ms, response = min(near, key=lambda item: (abs(item[0]-stamp), item[0]))
                if any(h != response for t,h in near if abs(t-stamp) <= abs(ms-stamp)):
                    response = None
            if response:
                candidates = set()
                for utt, request_turn in self.captions.get((owner,response), {}):
                    if request_turn:
                        candidates.add(request_turn)
                    else:
                        candidates.update(self.utterances.get((owner,utt), ()))
                valid = {u for u in candidates if any((t := device_ms(f)) is not None and t <= stamp
                         for f in self.finals[owner,u])}
                if len(valid) != 1 or (turn and turn not in valid):
                    response = None
                elif not turn:
                    turn = valid.pop()
                    method = "playback_epoch_caption_hash"
        if not turn:
            return None
        result = dict(asr_turn=turn, basis=method)
        if response and self.captions.get((owner,response)):
            result["response_hash"] = response
        if stamp is None:
            return result
        result["output_ms"] = stamp
        finals = [(t,f) for f in self.finals[owner,turn] if (t := device_ms(f)) is not None and t <= stamp]
        if finals:
            # SDK starts its clock at the first final for this user turn.
            t, final = min(finals, key=lambda pair: pair[0])
            result.update(asr_final_ms=t, asr_record_seq=final.get("record_seq"),
                          latency_ms=stamp-t, latency_basis=("dump_final_observed_to_device_output"
                          if final.get("capture_source")=="s50_asr_dump" else "device_event_times"))
        if (method == "request_turn" and event.get("basis") == "asr_final_to_first_output"
                and isinstance(event.get("latency_ms"), (float,int)) and event["latency_ms"] >= 0):
            result.update(latency_ms=event["latency_ms"], latency_basis="s50_measured")
        return result


def verified_response(meta, events):
    """Require all playback epochs to agree on one ASR owner and one player/subtitle hash."""
    review = meta.get("attribution") or {}
    links = review.get("outputs") or []
    owners = review.get("asr_turns")
    if (not links or review.get("status") != "window" or not owners or len(owners) != 1
            or not owners[0] or meta.get("asr_turn") not in (None, owners[0])
            or review.get("mixed_finals") or review.get("reply_reassigned") or review.get("reply_source_turns")
            or meta.get("match_status") != "matched" or not links[0].get("response_hash")):
        return []
    rows = [e for e in events if e.get("event") == "TTS_FIRST_OUTPUT"]
    if (len(rows) != len(links) or None in scope(rows[0])
            or any(type(e.get("record_seq")) is not int for e in rows)):
        return []
    rows.sort(key=lambda e:e["record_seq"])
    for e, link in zip(rows, links):
        if (scope(e) != scope(rows[0]) or link.get("source_turn") != meta.get("turn")
                or link.get("response_hash") != links[0]["response_hash"] or link.get("asr_turn") != owners[0]
                or e.get("request_turn") not in (None, "", owners[0]) or device_ms(e) is None
                or link.get("output_ms") != device_ms(e) or e.get("output_epoch") is None
                or any(e.get(k) != link.get(k) for k in ("record_seq","session_id","output_epoch"))):
            return []
    return rows
