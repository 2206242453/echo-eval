"""Collect independent S50 main-dialogue voice cases in dataset order."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack, nullcontext
from datetime import datetime
from pathlib import Path
from tempfile import mkdtemp

from echo_eval.runner.voice_clock import device_event_ms

from echo_eval.cases.dialogue_cases import load_dialogue_cases
from echo_eval.cases.voice_assets import audio_file, validate_assets
from echo_eval.config import load_config, REPO_ROOT
from echo_eval.runner import progress
from echo_eval.runner.microphone_effects import AudioEnhancementsEnabled, check_input_effects
from echo_eval.stimulus.wake_audio import available_wake_audio, select_wake_audio
from echo_eval.device.adb import AdbClient, AdbError, AdbTimeoutError
from echo_eval.device.logs import COMPONENT, changed_log_lines, log_cursor, receipt_fields, shell_bytes, write_json
from echo_eval.judge.dialogue_wer import normalized, word_error
from echo_eval.judge.voice_first_sound import analyze as analyze_first_sound
from echo_eval.runner.voice_capture import WindowsMicrophone, assistant_players, timing_event, wake_identity
from echo_eval.runner.voice_state import CaseTimingStream, WakeMonitor, readiness
from echo_eval.runner.voice_followup import DialogueMonitor, drained_tracks, output_tracks, follow_status, logcat_wall_ms, playback_signal, wait_followup, utterance_key, write_turns


ASSISTANT_PACKAGE = "com.huawei.aisf.voiceassistant"
WAKE_SERVICE = ASSISTANT_PACKAGE + "/.wake.BackgroundWakeService"
WAKE_FORMS = ("小翼管家", "小艺管家", "小管家")
CONFIRMED_WAKE_TRANSCRIPTS = ("小鸡我到家", "小玉管家")


class PidQueryTimeout(RuntimeError):
    pass


class AssistantPidChanged(RuntimeError):
    pass


def assistant_pids(adb):
    for attempt in range(1, 4):
        try:
            current = adb.shell("pidof " + ASSISTANT_PACKAGE, check=False, timeout=5)
            break
        except (AdbTimeoutError, subprocess.TimeoutExpired) as exc:
            if attempt == 3:
                raise PidQueryTimeout("查询语音助手进程 pidof 连续 3 次超时，每次 5 秒") from exc
            print(f"pidof 查询超时，开始第 {attempt}/2 次重试", flush=True)
    pids = (current.stdout or "").split()
    if current.returncode == 1 and not pids and not (current.stderr or "").strip():
        return []
    if current.returncode or not pids or not all(p.isdigit() for p in pids):
        raise AdbError(f"pidof 查询失败：{current.stderr or current.stdout or current.returncode}")
    return pids


def wake_service_pid(adb):
    dump = shell_bytes(adb, "dumpsys activity services " + WAKE_SERVICE, timeout=5)
    for block in re.split(r"(?m)^[ \t]*\* (?=(?:\w+ )*ServiceRecord\{)", dump):
        if not re.match(r"ServiceRecord\{\S+\s+u0\s+" + re.escape(WAKE_SERVICE) + r"[}\s]", block):
            continue
        if not re.search(r"(?m)^\s*isForeground=true\b", block):
            continue
        process = re.search(r"(?m)^\s*app=ProcessRecord\{\S+\s+([1-9]\d*):" + re.escape(ASSISTANT_PACKAGE) + r"/", block)
        if process:
            if process[1] in assistant_pids(adb):
                return int(process[1])
    return None


def ensure_wake_service(adb, timeout=10):
    pid = wake_service_pid(adb)
    if pid is not None:
        return dict(component=WAKE_SERVICE, pid=pid, already_running=True)
    start = adb.shell("am start-foreground-service --user 0 -n " + WAKE_SERVICE, check=False, timeout=10)
    message = "\n".join((start.stdout or "", start.stderr or "")).strip()
    if start.returncode or re.search(r"(?im)^\s*(?:error\b|exception\b|securityexception\b|permission denial\b)", message):
        raise AdbError(f"启动后台唤醒服务失败：{message or start.returncode}")
    deadline = time.monotonic() + timeout
    while True:
        pid = wake_service_pid(adb)
        if pid is not None:
            return dict(component=WAKE_SERVICE, pid=pid, already_running=False)
        if time.monotonic() >= deadline:
            raise AdbError(f"后台唤醒服务未就绪：{WAKE_SERVICE} 未确认前台服务及存活进程")
        time.sleep(0.3)


def restart_proof(events, pid):
    """Require a fresh service lifecycle and invalidate it on intervening activity."""
    proof = dict(status="未确认重启就绪", device_pid=pid, recovery="restart_wake_service")
    for event in events:
        name = event["event"]
        if name in ("wake_attempt", "WAKE_DETECTED", "WAKE_REQUESTED", "WAKE_ACCEPTED"):
            return dict(proof, status="恢复期间设备或会话已变化")
        if name not in ("service_state", "listen_ready", "interaction"):
            continue
        if event.get("device_pid") != pid:
            return dict(proof, status="恢复期间设备或会话已变化")
        if name == "interaction":
            fields = event.get("fields") or {}
            if proof.get("started_at") and (fields.get("admitted") == "true"
                    or fields.get("lifecycle") in ("ACTIVE", "STOPPING", "CLOSE_PENDING", "FAULTED")):
                return dict(proof, status="恢复期间设备或会话已变化")
            continue
        if name == "listen_ready":
            if proof.get("started_at"):
                proof["listen_ready_at"] = event["log_time"]
            continue
        state = event["state"]
        if state == "LISTENING" and proof.get("listen_ready_at"):
            proof.update(status="已就绪", listening_at=event["log_time"])
            continue
        # A failed close may emit FAULTED in place of STOPPED. Only a fresh
        # STARTING -> LISTEN_READY -> LISTENING after the recovery marker counts.
        for key in ("started_at", "listen_ready_at", "listening_at"):
            proof.pop(key, None)
        proof["status"] = "未确认重启就绪"
        if state == "STOPPED":
            proof["stopped_at"] = event["log_time"]
        elif state == "STARTING":
            proof["started_at"] = event["log_time"]
        elif state in ("STOPPING", "FAULTED"):
            proof.pop("stopped_at", None)
        else:
            return dict(proof, status="恢复期间设备或会话已变化")
    return proof


def recover_handover(monitor, start, previous):
    index = monitor.mark()
    natural = readiness(monitor.items[start:index], previous.get("wake_event"))
    pid = natural.get("device_pid")
    if natural["status"] != "未见完整就绪信号" or not pid or not natural.get("attempt"):
        return natural
    wake = previous.get("wake_event") or {}
    if wake.get("event") == "WAKE_ACCEPTED" and admitted_tail(monitor.items[start:index], wake) is None:
        return dict(natural, status="恢复期间设备或会话已变化")
    if wake_service_pid(monitor.adb) != pid:
        return dict(natural, status="唤醒服务进程已变化")
    print("等待自然就绪超时，尝试一次正常重启唤醒服务", flush=True)
    proof = dict(natural, recovery="restart_wake_service", recovery_index=index)
    try:
        # Some Android builds return 255 together with "Service stopped".
        monitor.adb.shell("am stopservice --user 0 -n " + WAKE_SERVICE, check=False, timeout=10)
        deadline = time.monotonic() + 8
        with monitor.condition:
            while not any(e.get("device_pid") == pid and e.get("event") == "service_state"
                          and e.get("state") in ("STOPPED", "STARTING") for e in monitor.items[index:]):
                monitor.check_live()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    print("未收到 STOPPED，启动服务后复核完整就绪序列", flush=True)
                    break
                monitor.condition.wait(remaining)
        if ensure_wake_service(monitor.adb)["pid"] != pid:
            return dict(proof, status="唤醒服务进程已变化")
        deadline = time.monotonic() + 12
        with monitor.condition:
            while True:
                monitor.check_live()
                proof.update(restart_proof(monitor.items[index:], pid))
                remaining = deadline - time.monotonic()
                if proof["status"] != "未确认重启就绪" or remaining <= 0:
                    return proof
                monitor.condition.wait(remaining)
    except PidQueryTimeout:
        raise
    except (OSError, RuntimeError) as exc:
        return dict(proof, status="服务恢复失败", error=str(exc))


def wake_latency(events, wake):
    if not wake or wake.get("event") == "WAKE_DETECTED" or wake.get("wake_sequence") is None:
        return None
    matches = [e for e in events if e["event"] == "WAKE_DETECTED" and e.get("wake_sequence") == wake["wake_sequence"]
               and isinstance(e.get("time_ns"), int) and isinstance(wake.get("time_ns"), int)
               and e["time_ns"] <= wake["time_ns"]]
    timestamps = {e["time_ns"] for e in matches}
    if len(timestamps) == 1:
        return (wake["time_ns"] - timestamps.pop()) / 1_000_000
    return None


def joined_parts(rows):
    last = rows[-1]
    count = last.get("parts", 1)
    if type(count) is not int or not 1 <= count <= len(rows):
        return None
    parts = {}
    for e in rows:
        i, text = e.get("part", 1), e.get("text")
        if (type(i) is not int or not 1 <= i <= count or e.get("parts", 1) != count
                or not isinstance(text, str) or (i in parts and parts[i] != text)):
            return None
        parts[i] = text
    return "".join(parts[i] for i in range(1, count + 1)) if len(parts) == count else None


def same_reply(final, event):
    if final.get("session_id") and event.get("session_id") != final["session_id"]:
        return False
    for key in ("request_id", "generation", "run"):
        if final.get(key) is not None and event.get(key) is not None and event[key] != final[key]:
            return False
    if event.get("request_turn"):
        return bool(final.get("turn") and event["request_turn"] == final["turn"])
    return final.get("utterance") is not None and event.get("utterance") == final["utterance"]


def final_groups(events):
    groups = {}
    native = {asr_revision(e) for e in events if e["event"] == "ASR_FINAL"
              and e.get("capture_source") != "s50_asr_dump" and e.get("complete") is not False}
    for index, e in enumerate(events):
        if e["event"] != "ASR_FINAL" or e.get("complete") is False or e.get("suppressed"):
            continue
        if e.get("capture_source") == "s50_asr_dump" and asr_revision(e) in native:
            continue
        key = tuple(e.get(k) for k in ("run", "request_id", "generation", "session_id", "utterance", "turn", "text_id", "revision"))
        if all(e.get(k) is None for k in ("utterance", "turn", "text_id")) and e.get("parts", 1) == 1:
            key += (e.get("record_seq", index),)
        groups.setdefault(key, []).append(e)
    return groups.values()


def request_scope(event, wake):
    if not wake:
        return "归属未确认"
    for key in ("run", "request_id", "generation", "session_id"):
        if event.get(key) is not None and wake.get(key) is not None and event[key] != wake[key]:
            return "其他请求"
    if wake.get("request_hash") and event.get("request_id"):
        actual = "sha256_" + hashlib.sha256(event["request_id"].encode()).hexdigest()[:32]
        return "本次请求" if actual == wake["request_hash"] else "其他请求"
    if ((wake.get("request_id") and event.get("request_id") == wake["request_id"])
            or (wake.get("run") and event.get("run") == wake["run"] and wake.get("generation") is not None
                and event.get("generation") == wake["generation"])):
        return "本次请求"
    return "归属未确认"


def record_window_asr(result, events, question_index, expected, language="zh"):
    """Keep the ordered window transcript independently of the turn that got a reply."""
    segments = []
    candidates = []
    empty_sessions = set()
    uncertain = False
    boundary = len(events) if question_index is None else question_index
    for before, rows in ((True, events[:boundary]), (False, events[boundary:])):
        for parts in final_groups(rows):
            e = parts[-1]
            scope = request_scope(e, result.get("wake_event"))
            text = joined_parts(parts)
            if not before and scope != "其他请求" and text is None:
                uncertain = True
            if not text or not normalized(text):
                if not before and text is not None and scope == "本次请求":
                    empty_sessions.add(e.get("session_id"))
                continue
            segment = {k: e[k] for k in ("time", "record_seq", "run", "request_id", "generation", "session_id",
                                          "utterance", "turn", "text_id", "revision", "observed_at_ms", "capture_source") if e.get(k) is not None}
            segment.update(text=text, scope=scope, before_question=before)
            segments.append(segment)
            if before or scope == "其他请求":
                continue
            if normalized(text) in WAKE_FORMS + CONFIRMED_WAKE_TRANSCRIPTS and normalized(text) != normalized(expected):
                continue
            candidates.append(segment)
            if scope == "归属未确认":
                uncertain = True

    matched = result.get("asr_text")
    if "reply_asr_text" not in result:
        result["reply_asr_text"] = matched if result.get("tts_first_output") else None
    result["asr_segments"] = segments
    result.pop("empty_final_session_id", None)
    if (result.get("missing_asr_kind") == "empty_final" and not candidates and not uncertain
            and len(empty_sessions) == 1 and None not in empty_sessions):
        result["empty_final_session_id"] = next(iter(empty_sessions))
    sessions = {s["session_id"] for s in candidates if s.get("session_id")}
    if uncertain or len(sessions) > 1:
        result["asr_text"] = None
        result["sentence_match"] = None
        result["wer_note"] = "待复核：ASR 终稿不完整或归属不明"
        return
    if len(candidates) > 1:
        # File recovery can deliver older records after live ones.
        if all(isinstance(s.get("record_seq"), int) for s in candidates):
            candidates.sort(key=lambda s: s["record_seq"])
        elif all(s.get("time") for s in candidates):
            candidates.sort(key=lambda s: s["time"])
        phrases = {}
        for index, segment in enumerate(candidates):
            turn = segment.get("turn")
            utterance = segment.get("utterance")
            key = ("row", index)
            if turn:
                key = ("turn", turn)
            elif utterance is not None:
                key = ("utterance", utterance)
            revision = str(segment.get("revision", ""))
            rank = int(revision) if revision.isdigit() else -1
            if key not in phrases or rank >= phrases[key][0]:
                phrases[key] = (rank, segment["text"])
        separator = "" if language.lower().split("-")[0] in ("zh", "ja") else " "
        text = separator.join(value.strip() for _, value in phrases.values())
        result.update(asr_text=text, sentence_match=normalized(text) == normalized(expected))
        if len(phrases) > 1:
            result["wer_note"] = f"分段识别失败：已按顺序拼接 {len(phrases)} 段 ASR 终稿"
    elif not candidates or candidates[0]["text"] != matched:
        result["asr_text"] = None
        result["sentence_match"] = None


def only_backchannel_finals(events):
    finals = [e for e in events if e["event"] == "ASR_FINAL"]
    return bool(finals) and all(e.get("complete") is True and e.get("suppressed") == "backchannel" for e in finals)


def cumulative_finals(candidates, outputs):
    """Collapse only complete, increasing revisions of one explicitly answered utterance."""
    if len(candidates) < 2:
        return candidates
    first = candidates[0][0]
    keys = ("run", "request_id", "generation", "session_id", "turn", "utterance")
    if (not first.get("turn") or not first.get("session_id") or not first.get("request_id")
            or first.get("utterance") is None or not outputs):
        return candidates
    if any(not o.get("request_turn") or not same_reply(first, o) or type(o.get("record_seq")) is not int
           for o in outputs):
        return candidates
    limit = min(o["record_seq"] for o in outputs)
    revisions = []
    for event, text in candidates:
        if (any(event.get(k) != first.get(k) for k in keys) or event.get("complete") is not True
                or event.get("gap") or event.get("interrupted") or type(event.get("record_seq")) is not int
                or event["record_seq"] >= limit or not re.fullmatch(r"[0-9]{1,12}", str(event.get("revision")))):
            return candidates
        revisions.append((int(event["revision"]), event["record_seq"], normalized(text), event, text))
    revisions.sort(key=lambda item: item[0])
    for prev, curr in zip(revisions, revisions[1:]):
        if curr[0] <= prev[0] or curr[1] <= prev[1] or not curr[2].startswith(prev[2]):
            return candidates
    return [revisions[-1][3:]]


def evidence(events, expected, wake=None, require_identity=False, playback_owner=None):
    result = dict(asr_text=None, sentence_match=None, reply_text=None, tts_first_output=False,
                  suspected_wake_prefix=None, wake_only_output=False)
    window_audio = [e for e in events if e["event"] in ("TTS_FIRST_AUDIO", "TTS_FIRST_OUTPUT")]
    if wake:
        events = [e for e in events if all(e.get(k) is None or wake.get(k) is None or e[k] == wake[k]
                                           for k in ("run", "request_id", "generation"))]
    # Even unlinked audio can still be playing when the first-output timer expires.
    result["audio_in_window"] = any(e["event"] in ("TTS_FIRST_AUDIO", "TTS_FIRST_OUTPUT") for e in events)
    asr_events = ("ASR_FIRST_TEXT", "ASR_TEXT", "ASR_FINAL")
    received_asr = sum(e["event"] in asr_events for e in events)
    if require_identity or (wake and wake.get("event") == "WAKE_DETECTED"):
        events = [e for e in events if request_scope(e, wake) == "本次请求"]
    reference = normalized(expected)
    outputs = [e for e in events if e["event"] == "TTS_FIRST_OUTPUT"]
    candidates = []
    transcripts = []
    empty_final = False
    incomplete = False
    for rows in final_groups(events):
        text = joined_parts(rows)
        if text is None:
            incomplete = True
            continue
        clean = normalized(text)
        if not clean:
            empty_final = True
            continue
        final = rows[-1]
        transcripts.append((final, text))
        if clean in WAKE_FORMS + CONFIRMED_WAKE_TRANSCRIPTS and clean != reference:
            continue
        candidates.append((final, text))
    if not incomplete:
        candidates = cumulative_finals(candidates, outputs)
    # Prefer an explicit request_turn; a reused utterance alone cannot override it.
    linked = [(f, t) for f, t in candidates if any(same_reply(f, o) and o.get("request_turn") for o in outputs)]
    if not linked:
        linked = [(f, t) for f, t in candidates if any(same_reply(f, o) for o in outputs)]
    choices = linked or candidates
    if playback_owner:
        owned = [(f, text) for f, text in candidates if f.get("turn") == playback_owner.get("asr_turn")
                 and f.get("session_id") == playback_owner.get("session_id")]
        if len(owned) == 1:
            choices = owned
    if len(choices) != 1:
        # The session's first packet alone does not identify which utterance was answered.
        if not choices and not incomplete and len(transcripts) == 1 and outputs and wake:
            final, _ = transcripts[0]
            session = final.get("session_id")
            request = wake.get("request_id")
            result["wake_only_output"] = bool(request and session and final.get("request_id") == request
                and all(e.get("request_id") == request and e.get("session_id") == session for e in window_audio)
                and all(e.get("request_turn") and same_reply(final, e) for e in window_audio
                        if e["event"] == "TTS_FIRST_OUTPUT"))
        note = ("窗口内有多个正文 ASR 结果，无法唯一关联设备回复" if choices else
                "仅识别并回复了唤醒词，未识别正文" if result["wake_only_output"] else
                "ASR 文本分片不完整" if incomplete else "仅见独立唤醒词转写" if transcripts else
                "收到 ASR_FINAL，终稿文本为空" if empty_final else "窗口内未见可用的 ASR_FINAL")
        if not choices and not incomplete:
            if received_asr != sum(e["event"] in asr_events for e in events):
                note = "观察到无法关联到当前请求的 ASR 日志"
            elif only_backchannel_finals(events):
                result["missing_asr_kind"] = "backchannel_rejected"
                note = "设备拒识：本轮 ASR_FINAL 均为 suppressed=backchannel"
            elif any(e["event"] == "ASR_FINAL" and (e.get("complete") is False or e.get("suppressed"))
                     for e in events):
                note = "观察到未完成或被抑制的 ASR 终稿"
            elif any(e["event"] in ("ASR_TEXT", "ASR_FIRST_TEXT") and
                     normalized(e.get("text") or "") not in ("", *WAKE_FORMS, *CONFIRMED_WAKE_TRANSCRIPTS)
                     for e in events if isinstance(e.get("text"), str)):
                note = "已识别到正文片段，但没有可用正文终稿"
            else:
                result["missing_asr_kind"] = "wake_only" if transcripts else "empty_final" if empty_final else "no_final"
        return dict(result, note=note, other_asr_texts=list(dict.fromkeys(t for _, t in transcripts)))
    final, text = choices[0]
    clean = normalized(text)
    known_wake = any(clean.startswith(w) and not reference.startswith(w) for w in WAKE_FORMS)
    # A short leading phrase before a matching Chinese question opening is diagnostic only.
    # Keep it verbatim, and leave its origin open when it differs from the known wake forms.
    anchor = reference[:4]
    offset = text.find(anchor) if re.fullmatch(r"[\u3400-\u9fff]{4}", anchor) else -1
    prefix = text[:offset].strip() if 0 < offset <= 16 and normalized(text[:offset]) else ""
    confirmed_variant = normalized(prefix) in CONFIRMED_WAKE_TRANSCRIPTS
    result.update(asr_text=text, sentence_match=reference == clean,
                  suspected_wake_prefix=True if known_wake or confirmed_variant else None if prefix else False,
                  confirmed_wake_mistranscription=confirmed_variant,
                  asr_extra_prefix=prefix,
                  other_asr_texts=list(dict.fromkeys(t for f, t in transcripts if f is not final)),
                  asr_turn=final.get("turn"), asr_utterance=final.get("utterance"))
    result["tts_first_output"] = (final, text) in linked
    for name, basis, key in (
        ("ASR_FIRST_TEXT", "first_audio_sent_to_first_asr_text", "asr_log_latency_ms"),
        ("TTS_FIRST_OUTPUT", "asr_final_to_first_output", "tts_log_latency_ms"),
    ):
        matches = [e for e in events if e["event"] == name and e.get("basis") == basis
                   and isinstance(e.get("latency_ms"), (int, float))
                   and (same_reply(final, e) if name == "TTS_FIRST_OUTPUT" else
                        e.get("session_id") == final.get("session_id") and final.get("turn") and e.get("turn") == final["turn"])]
        if len(matches) == 1 and not (key == "tts_log_latency_ms" and len(linked) > 1):
            result[key] = matches[0]["latency_ms"]
    # TTS_TEXT may only carry the utterance. Only use that fallback if it is unique.
    siblings = [f for f, _ in candidates if f.get("session_id") == final.get("session_id")
                and f.get("utterance") == final.get("utterance")]
    texts = [e for e in events if e["event"] == "TTS_TEXT" and same_reply(final, e)
             and (e.get("request_turn") or len(siblings) == 1)]
    result["tts_text_events"] = len(texts)
    completed = [e for e in texts if e.get("complete") is True
                 and not any(e.get(k) for k in ("interrupted","gap","suppressed"))]
    if completed:
        last = completed[-1]
        result["reply_text"] = joined_parts([e for e in completed if
            (e.get("turn"), e.get("text_id"), e.get("revision")) ==
            (last.get("turn"), last.get("text_id"), last.get("revision"))])
    return result


def read_players(adb, pid):
    try:
        dump = shell_bytes(adb, "dumpsys audio", timeout=3)
    except (OSError, AdbError):
        return None
    return assistant_players(dump, pid)


MIC_SILENCE_LIMIT_SECONDS = 8
TURN_WAIT_SECONDS = 20
NO_AUDIBLE_REPLY_SECONDS = 20
SILENCE_TIMEOUTS = ("reply_silence_timeout", "no_audible_reply_timeout")


def audio_track_dump(adb, pid):
    if adb is None:
        return ""
    try:
        command = ("dumpsys -t 2 media.audio_flinger | awk -v pid=" + str(int(pid))
                   + """ '($2=="yes" || $2=="no") && $3==pid {print} $1~/^F[0-9]+$/ && $5==pid {print} $1=="yes" && $3==pid {print}'""")
        dump = shell_bytes(adb, command, timeout=3)
    except (OSError, AdbError, subprocess.TimeoutExpired):
        dump = ""
    return dump


def local_output_positions(adb, pid, require_capture=False, output_epoch=None, generation=None, device_only=False,
                           *, noisy=False):
    """Return the frame positions only when the assistant output queues are empty."""
    if adb is None:
        return None
    dump = audio_track_dump(adb, pid)
    capture = re.search(r"(?m)^\s*yes\s+\d+\s+" + str(pid) + r"\s+", dump)
    if noisy:
        # A pause in a queued reply must never be treated as the end of a case.
        tracks = drained_tracks(dump, pid)
        if not capture or not tracks or not any(int(frame, 16) > 0 for frame in tracks.values()):
            return None
    if capture and not device_only and not noisy:
        tracks = drained_tracks(dump, pid)
        if tracks and any(int(frame, 16) > 0 for frame in tracks.values()):
            return sorted([track, session, frame] for (track, session), frame in tracks.items() if int(frame, 16) > 0)
        # A nonempty output row can mean that frames are still queued.
        if tracks is None and re.search(r"(?m)^\s*(?:F\d+\s+[A-Za-z]\s+)?\d+\s+(?:yes|no)\s+", dump):
            return None
    if output_epoch is None or generation is None:
        return None
    try:
        lines = shell_bytes(adb, 'date +%s%3N; f=$(ls -t /data/log/aisf/voice_*.log | head -1); '
                            'tail -c 524288 "$f" | grep " AISF_INTERACTION: " | tail -1', timeout=2).splitlines()
    except (OSError, AdbError, subprocess.TimeoutExpired):
        return None
    if len(lines) != 2 or not lines[0].isdigit():
        return None
    head = lines[1].split(" ", 5)
    if (len(head) != 6 or not head[0].isdigit() or head[3].split("-")[0] != str(pid)
            or not 0 <= int(lines[0]) - int(head[0]) <= 10000):
        return None
    fields = dict(x.split("=", 1) for x in head[5].split() if "=" in x)
    expected = dict(stage="interaction", generation=str(generation), epoch=str(output_epoch),
                    lifecycle="ACTIVE", admitted="true", playback="IDLE")
    if noisy:
        expected.update(drained="true", responsePending="false", cloudBotVoice="false",
                        mic="READY", capture="CAPTURING")
    if require_capture:
        expected.update(capture="CAPTURING", mic="READY")
    if (any(fields.get(k) != v for k, v in expected.items()) or fields.get("device") == "HIDDEN"
            or fields.get("drained") == "false"
            or not fields.get("playedFrames", "").isdigit() or int(fields["playedFrames"]) <= 0):
        return None
    if device_only and fields.get("drained") != "true" and fields.get("mediaWait") != "NOT_WAITING":
        return None
    source = "AISF_INTERACTION.drained=true" if fields.get("drained") == "true" else "AISF_INTERACTION"
    positions = [[source, str(output_epoch), fields["playedFrames"]]]
    if noisy:
        positions.extend(sorted([track, session, frame] for (track, session), frame in tracks.items()))
    return positions


def asr_revision(e):
    return (e.get("request_id"), e.get("generation"), e.get("session_id"), e.get("turn"), str(e.get("revision", "")))


def observation_ms(e):
    if type(e.get("observed_at_ms")) is int:
        return e["observed_at_ms"]
    stamp = device_event_ms(e)
    return -1 if stamp is None else stamp


def dump_final_event(line, wake, since_ms):
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if (not isinstance(row, dict) or row.get("recordType") != "asr" or row.get("isFinal") is not True
            or not isinstance(row.get("text"), str) or row.get("afterAudioClosed") or row.get("suppressed") or row.get("gap")
            or row.get("interrupted") or not row.get("sessionId") or not row.get("turn")
            or not row.get("requestId") or not wake or row["requestId"] != wake.get("request_id")
            or row.get("generation") is None or row["generation"] != wake.get("generation")
            or type(row.get("observedAtMillis")) is not int or row["observedAtMillis"] < since_ms):
        return None
    if wake.get("session_id") and wake["session_id"] != row["sessionId"]:
        return None
    return dict(event="ASR_FINAL", complete=True, text=row["text"], turn=row["turn"], session_id=row["sessionId"],
                request_id=row["requestId"], generation=row["generation"], capture_source="s50_asr_dump",
                revision=str(row.get("revision", "")), observed_at_ms=row["observedAtMillis"])


def recover_monitor_records(stream, events, wake, since_ms, excluded):
    """Fill gaps in the per-turn reader from the continuous device log."""
    with stream.condition:
        known = {(e.get("run"), e.get("record_seq")) for e in stream.items}
        for event in events:
            key = event.get("run"), event.get("record_seq")
            if (not key[0] or type(key[1]) is not int or key in known
                    or event["event"] not in ("ASR_FIRST_TEXT", "ASR_FINAL", "TTS_TEXT", "TTS_FIRST_AUDIO", "TTS_FIRST_OUTPUT")
                    or request_scope(event, wake) != "本次请求" or utterance_key(event) in excluded):
                continue
            if observation_ms(event) >= since_ms:
                stream.items.append(dict(event, capture_source="continuous_monitor"))
                known.add(key)
                stream.file_keys.add(key)


def recover_reply_events(stream, adb, wake, since_ms, excluded, expected="", previous=""):
    """Recover scored endpoints omitted from logcat, inside this question and request."""
    from echo_eval.judge.dialogue_links import corroborate_dump
    command = ('f=$(ls -t /data/log/aisf/voice_*.log | head -1); '
               'tail -c 2097152 "$f" | grep -E "AISF_VOICE_(TIMING|TIMEING):.*(ASR_FINAL|ASR_FIRST_TEXT|TTS_FIRST_OUTPUT)"; '
               'a=$(ls -t /data/asr/*.asr.jsonl 2>/dev/null | head -1); if [ -n "$a" ]; then tail -n 16 "$a"; fi')
    try:
        lines = shell_bytes(adb, command, timeout=2).splitlines()
    except (OSError, AdbError, subprocess.TimeoutExpired):
        return
    candidates = []
    dump_finals = []
    for line in lines:
        if line.startswith("{"):
            event = dump_final_event(line, wake, since_ms)
            if event and utterance_key(event) not in excluded:
                dump_finals.append(event)
            continue
        stamp = line.partition(" ")[0]
        if not stamp.isdigit() or int(stamp) < since_ms:
            continue
        event = timing_event(line)
        if (not event or event.get("event") not in ("ASR_FINAL", "ASR_FIRST_TEXT", "TTS_FIRST_OUTPUT")
                or not event.get("run") or not isinstance(event.get("record_seq"), int)
                or request_scope(event, wake) != "本次请求" or utterance_key(event) in excluded):
            continue
        if observation_ms(event) >= since_ms:
            candidates.append(event)
    if candidates or dump_finals:
        with stream.condition:
            known = {(e.get("run"), e.get("record_seq")) for e in stream.items}
            for event in candidates:
                key = (event["run"], event["record_seq"])
                if key not in known:
                    stream.items.append(dict(event, capture_source="aisf_file"))
                    stream.file_keys.add(key)
                    known.add(key)
            observed = {asr_revision(e) for e in stream.items if e.get("event") == "ASR_FINAL"}
            linked = {(e.get("request_id"), e.get("generation"), e.get("session_id"), e.get("request_turn"))
                      for e in stream.items if e["event"] == "TTS_FIRST_OUTPUT" and e.get("request_turn")
                      and observation_ms(e) >= since_ms and utterance_key(e) not in excluded}
            for event in dump_finals:
                identity = asr_revision(event)
                if identity in observed:
                    continue
                phrase = normalized(event["text"])
                supported = corroborate_dump(event, stream.items, since_ms)
                if event["text"] and ((identity[:4] not in linked and not supported) or len(phrase) < 4
                                      or phrase not in normalized(expected) or phrase in normalized(previous)):
                    continue
                stream.items.append(supported or event)
                observed.add(identity)
            stream.condition.notify_all()


def mic_capture_active(adb, pid):
    try:
        capture = shell_bytes(adb, "dumpsys -t 1 media.audio_flinger | grep -E '^ *yes +[0-9]+ +" +
                              str(int(pid)) + " ' | head -1", timeout=2)
    except (OSError, AdbError, subprocess.TimeoutExpired):
        return False
    return bool(capture.strip())


def wait_for_reply(stream, index, expected, wake, adb, pid, baseline, first_wait, playback_limit, action,
                   levels=None, require_identity=False, excluded=(), next_phase=None, idle=None, close_at_end=False):
    first_deadline = time.monotonic() + first_wait
    # The cloud worker may extend the normal limit only on actual playback progress.
    playback_deadline = None
    hard_deadline = first_deadline + playback_limit
    max_wait = (idle or {}).get("playback_hard_limit", playback_limit)
    absolute_end = first_deadline + max_wait
    track_frames = {}
    next_track_check = 0
    tracked = set()
    last_count = -1
    meter_start = levels.mark() if levels is not None else None
    next_report = time.monotonic() + 15
    seen_progress = set()
    audio_started = False
    drain_positions = None
    drain_since = None
    next_noise_check = 0
    next_state_check = 0
    followup_state = None
    next_file_check = time.monotonic() + 1
    while True:
        stream.check_live()
        now = time.monotonic()
        if (playback_deadline is not None and now >= hard_deadline and now < absolute_end and idle
                and now - idle.get("frame_progress", float("-inf")) < TURN_WAIT_SECONDS):
            hard_deadline = min(now + 30, absolute_end)
            idle["playback_extensions"] = idle.get("playback_extensions", 0) + 1
            action("播放位置仍在前进，继续跟踪本轮播报")
        if now >= hard_deadline:
            reason = "playback_timeout" if playback_deadline is not None else "first_output_timeout"
            action("本轮播报等待达到上限，停止追问" if playback_deadline is not None else "本轮等待首播达到上限")
            return reason, sorted(tracked)
        end_index = len(stream.items)
        rows = stream.items[index:end_index]
        if excluded:
            rows = [e for e in rows if utterance_key(e) not in excluded]
        if len(rows) != last_count:
            if wake and wake.get("request_hash") and not wake.get("request_id"):
                matched = next((e for e in rows if e.get("request_id") and request_scope(e, wake) == "本次请求"), None)
                if matched:
                    wake["request_id"] = matched["request_id"]
            info = evidence(rows, expected, wake, require_identity)
            if idle is not None:
                for e in rows[max(0, last_count):]:
                    if request_scope(e, wake) != "本次请求":
                        continue
                    name = e.get("event", "")
                    if name not in ("ASR_TEXT", "ASR_FIRST_TEXT", "ASR_FINAL", "TTS_TEXT", "TTS_FIRST_AUDIO", "TTS_FIRST_OUTPUT"):
                        continue
                    key = (name, e.get("turn"), e.get("request_turn"), e.get("text"), e.get("complete"),
                           e.get("output_epoch") if name == "TTS_FIRST_OUTPUT" else None)
                    if key not in seen_progress:
                        seen_progress.add(key)
                        idle["last"] = time.monotonic()
                        idle["source"] = name
                    audio_started |= name in ("TTS_FIRST_AUDIO", "TTS_FIRST_OUTPUT")
            last_count = len(rows)
        now = time.monotonic()
        if idle and idle.get("question_ms") and not info["tts_first_output"] and now >= next_file_check:
            count = len(stream.items)
            recover_reply_events(stream, adb, wake, idle["question_ms"], excluded, expected, idle.get("previous_text", ""))
            next_file_check = time.monotonic() + 3
            if len(stream.items) != count:
                continue
        if idle is not None:
            if any(e["event"] == "round_finished" and e.get("device_pid") == pid for e in rows):
                return "session_finished", sorted(tracked)
        # Late nonempty revisions have appeared 10–17 s after question playback.
        # Keep the same microphone window open after a provisional empty final.
        waiting_late_final = (idle is not None and idle.get("question_ms") is not None
                              and info.get("missing_asr_kind") == "empty_final"
                              and now - (first_deadline - first_wait) < 12)
        empty_settled = (idle is not None and not waiting_late_final and info.get("missing_asr_kind") == "empty_final"
                         and not audio_started and now - max(idle["last"], first_deadline - first_wait) >= 2)
        if next_phase and empty_settled and not info["audio_in_window"] and now >= idle.get("empty_probe_after", 0):
            idle["empty_probe_after"] = now + 1
            if mic_capture_active(adb, pid) and not any(e["event"] in ("round_finished", "WAKE_DETECTED", "WAKE_ACCEPTED", "wake_attempt")
                                          for e in stream.items[index:]):
                idle["empty_ready_at"] = time.monotonic()
                idle["empty_record_seq"] = max((e.get("record_seq", -1) for e in rows), default=-1)
                return "follow_up_ready", sorted(tracked)
        if next_phase and now >= next_state_check and (info.get("asr_text") or info["audio_in_window"] or empty_settled
                or any(e["event"] == "INTERRUPT_STOPPED" and request_scope(e, wake) == "本次请求" for e in rows)):
            followup_state = next_phase() if empty_settled else next_phase(rows, idle)
            if (followup_state == "可追问" and waiting_late_final and not info.get("tts_first_output")
                    and not idle.get("reply_interrupted")):
                followup_state = "等待追问窗口"
            if followup_state == "可追问":
                if idle and idle.get("handoff_only"):
                    return "unattributed_tail_ready", sorted(tracked)
                if idle and idle.get("reply_interrupted"):
                    return "interrupted_reply_ready", sorted(tracked)
                return "follow_up_ready", sorted(tracked)
            if followup_state == "会话已结束或切换":
                return "session_finished", sorted(tracked)
            next_state_check = time.monotonic() + 1
        if (info["tts_first_output"] or audio_started) and playback_deadline is None:
            playback_deadline = now + playback_limit
            hard_deadline = min(hard_deadline, playback_deadline)
            absolute_end = min(absolute_end, now + max_wait)
            next_report = now + 15
            action("已匹配正文首个播报输出，跟踪播放结束" if info["tts_first_output"] else "原会话已收到音频，跟踪播放器并核对正文归属")
        if playback_deadline is None:
            if idle is None and now >= first_deadline:
                if baseline is not None:
                    current = read_players(adb, pid) or {}
                    active = [p for p, (state, stamp) in current.items() if state == "started" and
                              (baseline.get(p, (None, None))[0] != "started" or
                               (stamp and stamp != baseline[p][1]))]
                    if active:
                        return "unmatched_active_player", sorted(active)
                return "first_output_timeout", []
        else:
            players = read_players(adb, pid)
            if players is not None:
                for player, (state, started) in players.items():
                    prior = (baseline or {}).get(player, (None, None))
                    if ((state == "started" and prior[0] != "started") or
                            (baseline is not None and started and started != prior[1])):
                        tracked.add(player)
            device_busy = followup_state == "设备仍在思考或播报"
            final_playback = next_phase is None or close_at_end
            if final_playback and not device_busy and info["tts_first_output"] and players and tracked and all(
                    players.get(p, ("unknown", None))[0] in ("stopped", "released") for p in tracked):
                return "player_finished", sorted(tracked)
            heard, silence = levels.status(meter_start) if meter_start is not None else (False, 0.0)
            noisy = silence < 2
            check_noise = (noisy and idle is not None and info["tts_first_output"] and not device_busy
                           and wake and wake.get("generation") is not None and now - idle["last"] >= 5)
            if final_playback and idle is not None and (info["tts_first_output"] or audio_started) and (not noisy or check_noise):
                outputs = [e for e in rows if e["event"] == "TTS_FIRST_OUTPUT" and request_scope(e, wake) == "本次请求"]
                last = outputs[-1] if outputs else {}
                epoch = last.get("output_epoch") if last.get("request_turn") and last["request_turn"] == info.get("asr_turn") else None
                if noisy and now < next_noise_check:
                    pass  # Preserve the last device sample until the next poll.
                elif not device_busy and ((heard and not noisy) or epoch is not None):
                    positions = local_output_positions(adb, pid, require_capture=False,
                                                       output_epoch=epoch, generation=(wake or {}).get("generation"),
                                                       device_only=not heard, noisy=noisy)
                    sampled = time.monotonic()
                    if noisy:
                        next_noise_check = sampled + 1
                    signature = (epoch, noisy, positions)
                    if not positions or signature != drain_positions:
                        drain_positions, drain_since = signature, sampled
                    elif drain_since is not None and sampled - drain_since >= 2 and len(stream.items) == end_index:
                        idle["drained_positions"] = positions
                        idle["output_epoch"] = epoch
                        idle["confirmed_at"] = sampled
                        idle["record_seq"] = max((e.get("record_seq", -1) for e in rows), default=-1)
                        basis = "设备确认排空且无待播回复，麦克风未静音" if noisy else "连续两秒位置不变且麦克风静音"
                        action(f"本轮本地播放结束：{positions}，{basis}")
                        return ("local_playback_drained" if info["tts_first_output"] else "unlinked_playback_drained"), sorted(tracked)
                else:
                    drain_positions = drain_since = None
            else:
                drain_positions = drain_since = None
            # A started player plus room noise can persist long after playback.
            # Sample real positions only when the regular progress signals fall silent.
            if (idle is not None and players and now >= next_track_check and now - idle["last"] >= 4
                    and any(players.get(p, ("", None))[0] == "started" for p in tracked)):
                frames = output_tracks(audio_track_dump(adb, pid), pid) or {}
                next_track_check = time.monotonic() + 3
                for key, value in frames.items():
                    frame = int(value, 16)
                    if key in track_frames and frame > track_frames[key]:
                        idle.update(last=time.monotonic(), source="S50 音轨播放位置前进")
                        idle["frame_progress"] = idle["last"]
                    track_frames[key] = max(frame, track_frames.get(key, 0))
            if idle is None and heard and silence >= MIC_SILENCE_LIMIT_SECONDS:
                return "reply_silence_timeout", sorted(tracked)
            if idle is None and not heard and silence >= NO_AUDIBLE_REPLY_SECONDS:
                return "no_audible_reply_timeout", sorted(tracked)
            if now >= next_report:
                sound = f"已收音，连续静音 {silence:.1f} 秒" if heard else "尚未确认回复声音"
                if levels is None:
                    sound = "实时音量不可用"
                state = ", ".join(f"{p}={players.get(p, ('unknown',))[0]}" for p in sorted(tracked)) if players else ""
                action(f"仍在录音：{sound}；正文{'已定稿' if info.get('reply_text') else '未定稿'}；播放器 {state or '未知'}")
                next_report = now + 15
        if idle is not None and time.monotonic() - idle["last"] >= TURN_WAIT_SECONDS:
            if levels is not None:
                _, quiet_seconds = levels.status(meter_start)
                idle["mic_quiet_at_timeout_seconds"] = round(quiet_seconds, 3)
                idle["last_seq_at_timeout"] = max((e["record_seq"] for e in rows
                    if isinstance(e.get("record_seq"), int)), default=None)
            return "no_progress_timeout", sorted(tracked)
        time.sleep(0.5)


class WakeBoundaryError(RuntimeError):
    """The device was no longer ready immediately before the stimulus."""


def dialogue_component(adb):
    """Select only the shipped runner registered for the assistant on this device."""
    egypt = ASSISTANT_PACKAGE + ".test/com.huawei.aisf.voiceassistant.instrumentation.EgyptUiInstrumentation"
    result = adb.shell(f"pm list instrumentation {ASSISTANT_PACKAGE}", check=False, timeout=5)
    expected = f"instrumentation:{egypt} (target={ASSISTANT_PACKAGE})"
    if not result.returncode and expected in (result.stdout or "").splitlines():
        return egypt
    return COMPONENT


def close_session(adb, pid, events, wake):
    """Freeze evaluation before calling this. Only target the admitted assistant process."""
    if wake.get("event") == "WAKE_DETECTED" and not (wake.get("request_hash") or wake_identity(wake)):
        return dict(ok=False, status="唤醒已确认，会话身份待确认，未调用 close")
    if any(e["event"] in ("WAKE_DETECTED", "wake_attempt") or
           (e["event"] == "WAKE_ACCEPTED" and request_scope(e, wake) != "本次请求") for e in events):
        return dict(ok=False, status="会话已切换，未调用 close")
    if any(e["event"] == "round_finished" and e.get("device_pid") == pid for e in events):
        return dict(ok=True, status="会话已自然结束")
    try:
        receipt = adb.shell(f"am instrument -w --no-restart -e adbVoice close -e expectedPid {int(pid)} {dialogue_component(adb)}",
                            check=False, timeout=15)
        output = (receipt.stdout or "") + "\n" + (receipt.stderr or "")
        fields = receipt_fields(output)
        ok = (receipt.returncode == 0 and fields.get("outcome") == "CLOSED"
              and fields.get("pid") == str(pid) and fields.get("stopSuccess") == "true"
              and fields.get("listening") == "true" and fields.get("remoteClosed") == "true")
        if (receipt.returncode == 0 and fields.get("outcome") == "NO_ACTIVE_SESSION"
                and fields.get("pid") == str(pid) and fields.get("listening") == "true"
                and fields.get("connected") == "false" and fields.get("activeMedia") == "false"):
            return dict(ok=True, status="会话已自然结束，正在待唤醒", receipt=fields)
        return dict(ok=ok, status="CLOSED" if ok else "close 未确认", receipt=fields)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return dict(ok=False, status="close 调用失败", error=str(exc))


def admitted_tail(events, wake):
    """Return events since our admission, never those of a replacement session."""
    if wake.get("event") != "WAKE_ACCEPTED" or not wake_identity(wake) or not wake.get("device_pid"):
        return None
    for index, event in enumerate(events):
        if (event["event"] == "WAKE_ACCEPTED" and event.get("device_pid") == wake["device_pid"]
                and wake_identity(event) == wake_identity(wake) and request_scope(event, wake) == "本次请求"):
            tail = events[index + 1:]
            if any(e["event"] in ("wake_attempt", "WAKE_DETECTED", "WAKE_REQUESTED", "WAKE_ACCEPTED")
                   or e.get("device_pid", wake["device_pid"]) != wake["device_pid"]
                   or (e.get("event") == "interaction" and wake.get("generation") is not None
                       and (e.get("fields") or {}).get("generation") not in (None, str(wake["generation"])))
                   for e in tail):
                return None
            return tail
    return None


def _closed_idle(previous):
    pid = (previous.get("wake_event") or {}).get("device_pid")
    close = previous.get("session_close") or {}
    receipt = close.get("receipt") or {}
    return bool(pid and close.get("ok") and receipt.get("pid") == str(pid)
                and receipt.get("outcome") == "CLOSED" and receipt.get("activeMedia") == "false"
                and receipt.get("remoteClosed") == receipt.get("stopSuccess") == receipt.get("listening") == "true")


def wait_case_handover(monitor, start, previous, timeout, *, allow_probe):
    """Try a live check early after a confirmed close. Share one natural wait budget."""
    wake = previous.get("wake_event")
    if not (allow_probe and previous.get("wake_mode") == "adb" and (previous.get("adb_wake") or {}).get("ok")
            and _closed_idle(previous) and timeout > 5):
        return monitor.wait_ready(start, wake, timeout)
    deadline = time.monotonic() + timeout
    proof = monitor.wait_ready(start, wake, 2)
    if proof["status"] not in ("未关联到上一轮", "未见完整就绪信号"):
        return proof
    probe = probe_handover(monitor, monitor.items[start:], previous, proof, timeout=3)
    if probe["status"] != proof["status"]:
        return dict(probe, early_probe=True)
    # Busy, missing or inconclusive probe: wait for the remaining natural signals.
    return monitor.wait_ready(start, wake, max(0, deadline - time.monotonic()))


def probe_handover(monitor, events, previous, proof, *, timeout=10):
    """A live idle check may allow a fresh ADB admission, never a new prompt by itself."""
    wake = previous.get("wake_event") or {}
    pid = wake.get("device_pid")
    start = len(monitor.items)
    if (proof["status"] not in ("未关联到上一轮", "未见完整就绪信号", "未确认重启就绪")
            or previous.get("wake_mode") != "adb" or not (previous.get("adb_wake") or {}).get("ok")
            or admitted_tail(events, wake) is None):
        return proof
    if proof["status"] == "未关联到上一轮" and not _closed_idle(previous):
        return proof
    try:
        response = monitor.adb.shell(
            f"am instrument -w --no-restart -e adbVoice probe -e expectedPid {int(pid)} {dialogue_component(monitor.adb)}",
            check=False, timeout=timeout)
        fields = receipt_fields(response.stdout or "")
        required = dict(pid=str(pid), outcome="PROBED", listening="true", activeMedia="false",
                        connected="true", runtimeAvailable="true", backgroundEnabled="true")
        if (response.returncode or not re.search(r"(?m)^INSTRUMENTATION_CODE: -1\s*$", response.stdout or "")
                or any(fields.get(k) != v for k, v in required.items())):
            return proof
        end = monitor.mark()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return proof
    for event in monitor.items[start:end]:
        if (event.get("device_pid", pid) != pid or event["event"] in
                ("wake_attempt", "WAKE_DETECTED", "WAKE_REQUESTED", "WAKE_ACCEPTED", "TTS_FIRST_OUTPUT")
                or (event["event"] == "service_state" and event["state"] != "LISTENING")
                or (event["event"] == "interaction" and (event["fields"].get("admitted") == "true"
                    or event["fields"].get("playback", "IDLE") != "IDLE"
                    or event["fields"].get("generation") not in (None, str(wake.get("generation")))))):
            return dict(proof, status="恢复期间设备或会话已变化")
    return dict(proof, status="仅可请求新会话", recovery="idle_probe", device_pid=pid,
                previous_status=proof["status"])


def active_listening_context(adb, pid):
    """Read the latest assistant interaction, including its original request identity."""
    cmd = ('date +%s%3N; f=$(ls -t /data/log/aisf/voice_*.log | head -1); '
           'tail -c 524288 "$f" | grep " AISF_INTERACTION: " | tail -1')
    try:
        lines = shell_bytes(adb, cmd, timeout=2).strip().splitlines()
    except (AdbError, OSError, subprocess.TimeoutExpired):
        return None
    if len(lines) != 2 or not lines[0].isdigit():
        return None
    head = lines[1].split(" ", 5)
    if (len(head) != 6 or not head[0].isdigit() or head[3].split("-")[0] != str(pid)
            or not 0 <= int(lines[0]) - int(head[0]) <= 15000):
        return None
    f = dict(x.split("=", 1) for x in head[5].split() if "=" in x)
    required = dict(stage="interaction", lifecycle="ACTIVE", admitted="true", semantic="LISTENING",
                    mic="READY", capture="CAPTURING", playback="IDLE")
    if any(f.get(k) != val for k, val in required.items()):
        return None
    context = dict(listening_state_ms=int(head[0]))
    if re.fullmatch(r"sha256_[0-9a-f]{32}", f.get("requestHash", "")):
        context["request_hash"] = f["requestHash"]
    if f.get("generation", "").isdigit():
        context["generation"] = int(f["generation"])
    return context


def connected_adb(args):
    if args.serial:
        adb = AdbClient(args.serial, args.adb or "")
    else:
        cfg = load_config(args.config)
        adb = AdbClient(cfg.adb.resolved_serial, args.adb or cfg.adb.adb_path)
    state = adb.device_state()
    if not state or not state.ok:
        adb.connect()
    return adb


def confirm_dialogue_wake(stream, start, timeout, seen, pid, result, action, allow_adb_fallback,
                          *, require_admission=False):
    listening = (lambda *_: None) if require_admission else active_listening_context
    wake = stream.wait_voice_wake(start, timeout, seen, pid, listening)
    if wake is None and allow_adb_fallback:
        # Fence the two stimuli and catch a voice admission that arrived while marking.
        fallback_start = stream.mark()
        wake = stream.wait_voice_wake(start, 0, seen, pid, listening)
    result["voice_wake_confirmed"] = wake is not None
    if wake is not None or not allow_adb_fallback:
        return wake

    action("语音唤醒未确认，调用 ADB 唤醒兜底")
    return adb_dialogue_wake(stream, fallback_start, seen, pid, result, action, fallback=True)


def adb_dialogue_wake(stream, start, seen, pid, result, action, *, fallback=False):
    attempt = dict(ok=False)
    result["adb_wake_fallback" if fallback else "adb_wake"] = attempt
    deadline = time.monotonic() + 15
    try:
        component = dialogue_component(stream.adb)
        command = (f'p=$(pidof {ASSISTANT_PACKAGE}); [ "$p" = "{int(pid)}" ] && '
                   f'am instrument -w --no-restart -e adbVoice wake -e expectedPid "$p" {component}')
        receipt = stream.adb.shell(command, check=False, timeout=max(1, deadline - time.monotonic()))
    except (OSError, AdbError, subprocess.TimeoutExpired) as exc:
        attempt["error"] = str(exc)
        return None
    output = (receipt.stdout or "") + "\n" + (receipt.stderr or "")
    fields = receipt_fields(output)
    attempt.update(receipt=fields, returncode=receipt.returncode)
    if (receipt.returncode or not re.search(r"(?m)^INSTRUMENTATION_CODE: -1\s*$", output)
            or fields.get("command") != "wake" or fields.get("outcome") != "OPENED"
            or fields.get("pid") != str(pid) or fields.get("connected") != "true"):
        attempt["error"] = fields.get("errorType") or fields.get("outcome") or output.strip()[-400:] or "进程或接口回执未确认"
        return None
    # The test APK also emits wake_source=VOICE. Only its fresh admission identifies
    # the request whose ASR and TTS we can score.
    wake = stream.wait_voice_wake(start, max(0, deadline - time.monotonic()), seen, pid, lambda *_: None)
    if not wake or wake["event"] != "WAKE_ACCEPTED" or wake_identity(wake) is None:
        attempt["error"] = "接口已打开会话，未取得可关联的新 WAKE_ACCEPTED"
        return None
    attempt["ok"] = True
    action("ADB 唤醒已确认，已关联本次会话")
    return wake


def capture_case(args, case, index, directory, seen_wakes, require_identity, before_wake=None,
                 *, wait_after_missing_asr=True, row=None, inherited_wake=None, before_question=None, next_phase=None,
                 close_at_end=True, session_adb=None, allow_adb_fallback=True, monitor_events=None):
    import winsound

    stage_start = time.perf_counter()
    timings = {}

    playback_limit = getattr(args, "playback_timeout", 180)
    row = row or case.rounds[0]
    root = args.audio_dir or args.excel.parent
    media = directory / "steps"
    media.mkdir(parents=True)
    print("本轮证据目录:", directory, flush=True)
    progress.update_case(index=index, case_id=case.case_id, name=case.rounds[0].input_text,
                         status="running", device_status="running", device_label=f"采集第 {row.turn} 轮",
                         run_dir=str(directory.parent if len(case.rounds) > 1 else directory),
                         touch_device_current=True)
    result = dict(case_id=case.case_id, turn=row.turn, expected_text=row.input_text, outcome="capture_error",
                  wake_accepted=None, wake_latency_ms=None, question_playback_completed=False,
                  acoustic_review="pending", actions=[])
    if before_question:
        result["stage_timings_ms"] = timings
    result["language"] = row.metadata.get("language") or "zh"
    result["speech_onset_ms"] = row.metadata.get("speechOnsetMs")
    result["speech_annotation_method"] = row.metadata.get("speechAnnotationMethod")
    result["expected_answer"] = row.metadata.get("expected_answer") or None
    result["transcript_reliable"] = str(row.metadata.get("transcript_reliable", True)).lower() not in ("false", "no", "0")
    def action(name):
        result["actions"].append(dict(action=name, pc_wall_ms=time.time_ns() // 1_000_000,
                                      pc_monotonic_ms=time.monotonic_ns() // 1_000_000))
        print(name, flush=True)
    events = []
    start = question_start = question_end = None
    stream = None
    wake = None
    excluded = set()
    before_files = None
    write_json(directory / "case.json", dict(case_id=case.case_id, input_mode="dialogue_voice", name=row.input_text))
    try:
        wake_path = media / "wake.wav"
        wake_mode = getattr(args, "wake_mode", "auto")
        result["wake_mode"] = wake_mode if inherited_wake is None else "inherited"
        if inherited_wake is None and wake_mode != "adb":
            if args.wake:
                shutil.copyfile(args.wake, wake_path)
            elif available_wake_audio():
                select_wake_audio(wake_path)
            else:
                shutil.copyfile(REPO_ROOT / "assets/wake.wav", wake_path)
        shutil.copyfile(audio_file(row, root), media / "question.wav")
        adb = session_adb if session_adb is not None else connected_adb(args)
        result["serial"] = adb.serial
        action("检查 S50 后台唤醒服务")
        try:
            if inherited_wake is None:
                service = ensure_wake_service(adb)
            else:
                pid = inherited_wake.get("device_pid")
                if not pid:
                    raise WakeBoundaryError("追问前缺少原会话 PID")
                current = assistant_pids(adb)
                if str(pid) not in current:
                    new_pid = "、".join(current) or "进程已退出"
                    raise AssistantPidChanged(f"语音助手 PID 已变化（{pid} → {new_pid}），结束当前用例")
                service = dict(pid=pid, already_running=True)
        except (OSError, AdbError) as exc:
            raise AdbError(f"S50 唤醒服务预检失败：{exc}") from exc
        result["wake_service"] = service
        state_label = "已在运行" if service["already_running"] else "已启动"
        action(f"后台唤醒服务{state_label}，PID={service['pid']}")
        try:
            cursor_before = time.monotonic_ns() // 1_000_000
            result["device_window_start_ms"], before_files = log_cursor(adb)
            cursor_after = time.monotonic_ns() // 1_000_000
        except (OSError, ValueError, AdbError) as exc:
            result["aisf_file_note"] = str(exc)
        stream = CaseTimingStream(adb, directory)
        with stream, ExitStack() as recorder:
            mic_before = time.monotonic_ns() // 1_000_000
            mic = recorder.enter_context(WindowsMicrophone(media / "microphone.wav"))
            mic_after = time.monotonic_ns() // 1_000_000
            if getattr(args, "case_video", False) and getattr(mic, "start_bounds_ms", None):
                try:
                    write_json(media / "microphone-clock.json", list(mic.start_bounds_ms))
                except OSError as exc:
                    print(f"录屏缺少本轮音轨位置：{exc}", flush=True)
            if before_files is not None:
                device = result["device_window_start_ms"]
                result["mic_start_device_bounds_ms"] = [
                    device + mic_before - cursor_after, device + mic_after - cursor_before,
                ]
            if getattr(mic, "start_bounds_ms", None):
                # Bracket only waveInStart and one device clock read, excluding
                # audio setup and enumeration of the AISF log directory.
                try:
                    before_date = time.monotonic_ns() // 1_000_000
                    device = int(shell_bytes(adb, "date +%s%3N", timeout=2).strip())
                    after_date = time.monotonic_ns() // 1_000_000
                    low, high = mic.start_bounds_ms
                    result["mic_start_device_bounds_ms"] = [device + low - after_date - 1,
                                                            device + high - before_date + 1]
                except (AdbError, ValueError, OSError, subprocess.TimeoutExpired):
                    pass
            if inherited_wake is None:
                time.sleep(0.35)
                start = stream.mark()
            else:
                start = len(stream.items)
            require_admission = before_wake is not None and before_wake() is True
            if require_admission:
                # Exclude late events received while the batch monitor rechecked the boundary.
                start = stream.mark()
                result["require_new_admission"] = True
                action("上轮异常恢复，须确认新 WAKE_ACCEPTED 后播放正文")
            if inherited_wake is not None:
                wake = inherited_wake
                result["inherited_session"] = True
            elif wake_mode == "adb":
                action("调用 ADB 唤醒语音助手")
                result["voice_wake_confirmed"] = None
                wake = adb_dialogue_wake(stream, start, seen_wakes, service["pid"], result, action)
            else:
                action("播放唤醒词")
                winsound.PlaySound(str(wake_path), winsound.SND_FILENAME | winsound.SND_NODEFAULT)
                wake = confirm_dialogue_wake(stream, start, args.wake_timeout, seen_wakes, service["pid"],
                                            result, action, allow_adb_fallback and wake_mode == "auto",
                                            require_admission=require_admission)
            if require_admission and (not wake or wake.get("event") != "WAKE_ACCEPTED"
                                      or wake.get("device_pid") != service["pid"]
                                      or not wake_identity(wake) or wake_identity(wake) in seen_wakes):
                raise WakeBoundaryError("异常恢复后未确认新会话，未播放正文：" +
                                        ((result.get("adb_wake") or result.get("adb_wake_fallback") or {}).get("error")
                                         or "未取得新的 WAKE_ACCEPTED"))
            if wake is None:
                result.update(wake_accepted=False, wake_confirmed=False, outcome="wake_unconfirmed",
                              error="未确认唤醒：未见新接纳或等待用户说话状态下的新 WAKE_DETECTED",
                              recording_end_reason="wake_timeout")
                if result.get("adb_wake"):
                    result["error"] = "ADB 唤醒失败：" + result["adb_wake"]["error"]
                elif result.get("adb_wake_fallback"):
                    result["error"] = "语音唤醒未确认，ADB 兜底失败：" + result["adb_wake_fallback"]["error"]
            else:
                result["wake_confirmed"] = True if inherited_wake is None else None
                result["wake_accepted"] = (wake["event"] == "WAKE_ACCEPTED") if inherited_wake is None else None
                result["wake_basis"] = wake["event"] if inherited_wake is None else "inherited_session"
                result["wake_event"] = wake
                identity = stream.detected_key(wake) if wake["event"] == "WAKE_DETECTED" else wake_identity(wake)
                if wake["event"] == "WAKE_DETECTED" and inherited_wake is None:
                    action("等待用户说话时收到 WAKE_DETECTED，沿用当前会话播放正文")
                if stream.detected_key(wake) is not None:
                    seen_wakes.add(stream.detected_key(wake))
                if identity is not None:
                    seen_wakes.add(identity)
                elif require_identity:
                    raise ValueError("本轮 WAKE_ACCEPTED 缺少可区分用例的 request_id 或 run/generation")
                baseline = read_players(adb, service["pid"])
                question_start = stream.mark()
                if before_question:
                    timings["prepare"] = _elapsed_ms(stage_start)
                    stage_start = time.perf_counter()
                    try:
                        excluded = before_question(wake)
                    finally:
                        timings["pre_playback_check"] = _elapsed_ms(stage_start)
                    stage_start = time.perf_counter()
                    question_start = len(stream.items)
                question_ms = None
                if getattr(args, "turn_wait_seconds", None):
                    question_ms = int(shell_bytes(adb, "date +%s%3N", timeout=2).strip())
                    result["question_device_start_ms"] = question_ms
                action("同一会话播放追问" if inherited_wake is not None else "已确认唤醒，播放问句")
                if before_question:
                    timings["playback_setup"] = _elapsed_ms(stage_start)
                    stage_start = time.perf_counter()
                result["question_playback_started"] = True
                winsound.PlaySound(str(media / "question.wav"), winsound.SND_FILENAME | winsound.SND_NODEFAULT)
                result["question_playback_completed"] = True
                if before_question:
                    timings["question_playback"] = _elapsed_ms(stage_start)
                    stage_start = time.perf_counter()
                action("问句文件播放完毕，继续采集 S50 回复")
                observed_from = time.monotonic()
                limit = getattr(args, "turn_wait_seconds", None)
                prior = next((r.input_text for r in case.rounds if r.turn == row.turn - 1), "") if inherited_wake else ""
                idle = dict(last=observed_from, source="问句播完", question_ms=question_ms, previous_text=prior) if limit else None
                if idle is not None:
                    idle["playback_hard_limit"] = getattr(args, "playback_hard_limit", playback_limit)
                reason, players = wait_for_reply(stream, question_start, row.input_text, wake, adb,
                    service["pid"], baseline, args.observe, playback_limit, action, mic.levels, require_identity,
                    excluded, next_phase, idle, close_at_end)
                if before_question:
                    timings["reply_wait"] = _elapsed_ms(stage_start)
                    stage_start = time.perf_counter()
                if idle is not None:
                    result["last_progress_monotonic"] = idle["last"]
                    result["playback_extensions"] = idle.get("playback_extensions", 0)
                    result["playback_hard_limit_seconds"] = idle["playback_hard_limit"]
                    result["last_progress_source"] = idle["source"]
                    if "mic_quiet_at_timeout_seconds" in idle:
                        result["mic_quiet_at_timeout_seconds"] = idle["mic_quiet_at_timeout_seconds"]
                        result["last_seq_at_timeout"] = idle.get("last_seq_at_timeout")
                    if "empty_ready_at" in idle:
                        result["empty_ready_at"] = idle["empty_ready_at"]
                        result["empty_record_seq"] = idle["empty_record_seq"]
                    if "drained_positions" in idle:
                        result["local_playback_drained_positions"] = idle["drained_positions"]
                        result["local_output_epoch"] = idle["output_epoch"]
                        result["local_drain_confirmed_at"] = idle["confirmed_at"]
                        result["local_drain_record_seq"] = idle["record_seq"]
                    result["idle_at_decision_seconds"] = round(time.monotonic() - idle["last"], 3)
                result["reply_wait_seconds"] = round(time.monotonic() - observed_from, 3)
                result["question_end_monotonic"] = observed_from
                if monitor_events and question_ms is not None:
                    recover_monitor_records(stream, monitor_events(), wake, question_ms, excluded)
                question_end = stream.mark()
                window = [e for e in stream.items[question_start:question_end] if utterance_key(e) not in excluded]
                association = (idle or {}).get("output_association") if reason == "follow_up_ready" else None
                result.update(evidence(window, row.input_text, wake, require_identity, association))
                if association and association.get("asr_turn") == result.get("asr_turn"):
                    result["tts_output_association"] = association
                if (reason == "follow_up_ready" and association and not result["tts_first_output"]
                        and result.get("asr_turn") == association["asr_turn"]):
                    result.update(tts_first_output=True, tts_output_association=association)
                    result.pop("note", None)
                result.update(recording_end_reason=reason, playback_player_ids=players,
                              playback_timeout_seconds=playback_limit)
                if reason == "playback_timeout":
                    result.update(outcome="playback_end_unconfirmed", note="已达播报等待上限，未确认播完")
                elif reason == "unattributed_tail_ready":
                    result.update(outcome="reply_unconfirmed", note="播报归属待确认；设备输入就绪、播放空闲，仅放行下一问")
                elif reason == "interrupted_reply_ready":
                    result.update(outcome="reply_unconfirmed", note="设备确认停止播放后收到空终稿，本轮回复未确认完整")
                elif reason == "session_finished" and result["tts_first_output"]:
                    result.update(outcome="playback_end_unconfirmed", note="已匹配正文播报，会话退出，未单独确认播完")
                    action(result["note"])
                elif reason == "follow_up_ready" and result["tts_first_output"]:
                    result["outcome"] = "reply_output_logged"
                    action("已匹配正文播报，设备已进入同一会话的追问窗口")
                elif reason == "local_playback_drained" and result["tts_first_output"]:
                    result["outcome"] = "reply_output_logged"
                elif reason == "player_finished" and result["tts_first_output"]:
                    result["outcome"] = "reply_output_logged"
                    action("已跟踪的正文播放器已停止或释放，结束录音")
                elif reason in SILENCE_TIMEOUTS:
                    detail = "收到过声音，未确认播完" if reason == "reply_silence_timeout" else "未确认收到回复声音"
                    result.update(outcome="playback_end_unconfirmed",
                                  note=f"已匹配正文播报，麦克风连续静音 {MIC_SILENCE_LIMIT_SECONDS if reason == 'reply_silence_timeout' else NO_AUDIBLE_REPLY_SECONDS} 秒，{detail}")
                    action(result["note"])
                elif result["tts_first_output"]:
                    result.update(outcome="playback_end_unconfirmed", note="已收到正文播报，采集结束时未确认播完")
                    action(result["note"])
                elif result.get("missing_asr_kind") and reason in ("first_output_timeout", "unmatched_active_player", "no_progress_timeout", "session_finished", "follow_up_ready"):
                    result["outcome"] = "asr_body_missing"
                    if result["missing_asr_kind"] == "empty_final":
                        result["note"] = "拾音失败：本轮 ASR_FINAL 全为空"
                    elif result["missing_asr_kind"] != "backchannel_rejected":
                        result["note"] = "正文漏识别（疑似拾音）：" + result["note"]
                    action(result["note"])
                    if not close_at_end and wait_after_missing_asr and (result.get("audio_in_window") or reason == "unmatched_active_player"):
                        recorder.close()
                        action("核对本轮结束和待唤醒状态")
                        result["after_missing_asr"] = stream.wait_ready(start, wake, getattr(args, "ready_timeout", 90))
                        action("漏识别后的设备状态：" + result["after_missing_asr"]["status"])
                else:
                    result["outcome"] = "reply_unconfirmed"
                    if reason == "unlinked_playback_drained":
                        result["note"] = "同一会话有播报且本地已播完，未能将首输出关联到本轮 ASR"
                    elif not result.get("note"):
                        result["note"] = "未匹配到正文 TTS_FIRST_OUTPUT"
                result["playback_end_confirmed"] = reason in ("player_finished", "local_playback_drained")
                if close_at_end or reason == "playback_timeout":
                    recorder.close()
                    action("本用例结束录音，检查并关闭当前会话")
                    result["session_close"] = close_session(adb, service["pid"], stream.items[question_start:], wake)
                    action("会话收尾：" + result["session_close"]["status"])
            stream.check_live()
    except PidQueryTimeout as exc:
        result.update(outcome="pid_timeout", error=f"用例 {case.case_id} 第 {row.turn} 轮：{exc}")
    except AssistantPidChanged as exc:
        result.update(outcome="pid_changed", error=str(exc))
    except WakeBoundaryError as exc:
        result.update(outcome="boundary_unconfirmed", error=str(exc))
    except KeyboardInterrupt:
        result.update(outcome="interrupted", error="操作员中止本轮采集")
    except (OSError, ValueError, RuntimeError, AdbError, subprocess.TimeoutExpired) as exc:
        result.update(outcome="capture_error", error=str(exc))
    finally:
        if stream is not None and start is not None:
            events = stream.items[start:question_end]
            if inherited_wake is None:
                accepted = wake
                if wake and wake["event"] == "WAKE_DETECTED":
                    accepted = next((e for e in events if e["event"] == "WAKE_ACCEPTED"
                                     and e.get("device_pid") == wake.get("device_pid")
                                     and wake.get("wake_sequence") is not None
                                     and e.get("wake_sequence") == wake["wake_sequence"]), None)
                    result["wake_accepted"] = accepted is not None
                if not result.get("adb_wake_fallback") and not result.get("adb_wake"):
                    result["wake_latency_ms"] = wake_latency(events, accepted)
        if before_files is not None:
            try:
                with (directory / "aisf-timing.log").open("w", encoding="utf-8") as out:
                    for line in changed_log_lines(adb, before_files):
                        if timing_event(line):
                            out.write(line + "\n")
            except (OSError, ValueError, AdbError) as exc:
                result["aisf_file_note"] = str(exc)
        result["question_event_index"] = None if question_start is None else question_start - start
        scoring_events = [e for e in events if utterance_key(e) not in excluded]
        boundary = result["question_event_index"]
        scoring_index = None if boundary is None else sum(utterance_key(e) not in excluded for e in events[:boundary])
        record_window_asr(result, scoring_events, scoring_index, row.input_text, row.metadata.get("language") or "zh")
        if result.get("asr_text") is not None:
            try:
                result.update(word_error(normalized(row.input_text), normalized(result["asr_text"]),
                                         row.metadata.get("language") or "zh"))
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                result["wer_note"] = "；".join(filter(None, (result.get("wer_note"), str(exc))))
        result["observe_seconds"] = args.observe
        result["speech_offset_ms"] = row.metadata.get("speechOffsetMs")
        try:
            analyze_first_sound(directory, result, result["speech_offset_ms"])
        except (OSError, ValueError) as exc:
            result["first_sound_note"] = str(exc)
        write_json(directory / "timeline.json", events)
        if "reply_wait" in timings:
            timings["capture_cleanup"] = _elapsed_ms(stage_start)
        write_json(directory / "voice.json", result)
    if len(case.rounds)==1 and result.get("question_playback_completed") and wake:
        result["execution_outcome"] = result["outcome"]
        review_case_scores(directory,[result],adb,single=True)
    ok = result["outcome"] == "reply_output_logged"
    if result["outcome"] in ("boundary_unconfirmed", "pid_changed", "pid_timeout"):
        write_json(directory / "evaluation.json", dict(passed=None, executed=False, mode="dialogue_voice", **result))
        return result
    write_json(directory / "evaluation.json", dict(passed=ok, mode="dialogue_voice", **result))
    error = result.get("error") or result.get("note") or ("" if ok else result["outcome"])
    print("结果:", result["outcome"], error, flush=True)
    return result


FOLLOWUP_FIELDS = {
    "lifecycle": "ACTIVE", "semantic": "LISTENING", "bound": "READY", "mic": "READY",
    "capture": "CAPTURING", "playback": "IDLE", "sync": "CURRENT",
    "responsePending": "false", "outputKnown": "true", "admitted": "true",
}


def latest_body_reply_ms(events, wake, excluded, question_ms):
    """Use the device clock for both the turn boundary and the reply evidence."""
    finals = []
    replies = []
    for e in events:
        if (e["event"] not in ("ASR_FINAL", "TTS_TEXT", "TTS_FIRST_AUDIO", "TTS_FIRST_OUTPUT")
                or request_scope(e, wake) != "本次请求" or utterance_key(e) in excluded):
            continue
        ms = observation_ms(e)
        if ms < question_ms:
            continue
        if e["event"] == "ASR_FINAL":
            finals.append(e)
        else:
            replies.append((ms, e))
    body = [parts[-1] for parts in final_groups(finals)
            if (text := normalized(joined_parts(parts) or "")) and text not in WAKE_FORMS + CONFIRMED_WAKE_TRANSCRIPTS]
    return max((ms for ms, reply in replies if any(same_reply(f, reply) for f in body)), default=0)


REPLY_QUIET_SECONDS = 5
INTERRUPT_EMPTY_QUIET_SECONDS = 2
LIVE_INTERACTION_MAX_AGE_MS = 2000


def _elapsed_ms(start):
    return round((time.perf_counter() - start) * 1000)


class FollowupStateLogs:
    """Keep file-only evidence for one question, never the old device clock."""

    def __init__(self):
        self.file_evidence = []
        self.final_review = False
        self.stats = dict(live_hits=0, adb_reads=0, adb_read_ms=0, adb_errors=0)

    @staticmethod
    def live_current(events, wake, question_ms, now_ms):
        if not wake.get("time") or wake.get("generation") is None:
            return False
        for event in reversed(events):
            if event.get("event") != "interaction":
                continue
            # Never look past a possible process restart to reuse an older ready state.
            if event.get("device_pid") != wake.get("device_pid"):
                return False
            fields = event.get("fields") or {}
            if (fields.get("generation") != str(wake["generation"]) or fields.get("stage") != "interaction"
                    or fields.get("lifecycle") != "ACTIVE" or fields.get("admitted") != "true"
                    or fields.get("mic") != "READY"
                    or fields.get("playback") not in ("IDLE", "PLAYING", "DRAINING", "BUFFERING", "FLUSHING")):
                return False
            try:
                tz = datetime.strptime(wake["time"], "%Y-%m-%d %H:%M:%S.%f %z").tzinfo
                stamp = logcat_wall_ms(event["log_time"], question_ms, tz)
            except (KeyError, TypeError, ValueError, OverflowError):
                return False
            return stamp >= question_ms and 0 <= now_ms - stamp <= LIVE_INTERACTION_MAX_AGE_MS
        return False

    def read(self, adb, events, wake, question_ms, question_clock):
        # This estimate is only a freshness guard. The reply timers keep their own clocks.
        if not self.final_review:
            now_ms = question_ms + round((time.monotonic() - question_clock) * 1000)
            if self.live_current(events, wake, question_ms, now_ms):
                self.stats["live_hits"] += 1
                return ["", *self.file_evidence]
        command = ('date +%s%3N; f=$(ls -t /data/log/aisf/voice_*.log | head -1); '
                   'tail -n 1800 "$f" | grep -E "AISF_INTERACTION:|VoicePlayback:|AISF_OUTPUT:|VoiceCore: (snapshot lifecycle=|presentation state=)" | tail -100')
        started = time.perf_counter()
        self.stats["adb_reads"] += 1
        try:
            lines = shell_bytes(adb, command, timeout=1).splitlines()
            self.file_evidence = lines[1:] if lines and lines[0].isdigit() else lines
            return lines
        except (OSError, AdbError, subprocess.TimeoutExpired):
            self.stats["adb_errors"] += 1
            return []
        finally:
            self.stats["adb_read_ms"] += _elapsed_ms(started)


class ReplyQuietWindow:
    """Measure consecutive quiet time for one drained, identified output."""

    def __init__(self, seconds=REPLY_QUIET_SECONDS):
        self.seconds = seconds
        self.reset()

    def reset(self):
        self.activity = None
        self.since = None
        self.elapsed = 0.0

    def observe(self, activity):
        now = time.monotonic()
        if activity != self.activity:
            self.activity, self.since = activity, now
        self.elapsed = now - self.since
        return self.elapsed >= self.seconds


def body_playback_decision(events, wake, excluded, question_ms, fields, state_ms, signals, quiet=None,
                           last_busy_ms=0, interactions=(), association=None, handoff_reference=None):
    if last_busy_ms > state_ms:
        if quiet is not None:
            quiet.reset()
        return False, "收到新的播放活动，等待本地重新排空"
    ready, reason, activity = body_playback_evidence(events, wake, excluded, question_ms, fields, state_ms,
                                                     signals, interactions, association, handoff_reference)
    if quiet is not None:
        if activity is None:
            quiet.reset()
        elif quiet.observe((activity, last_busy_ms)):
            return True, f"推定播完：{reason}；连续 {quiet.seconds} 秒未收到新回复"
    return ready, reason


def continuation_anchor(outputs, relevant, body, excluded, fields, state_ms, signals, interactions):
    """Attribute an unlabelled playback cycle for handoff only, using device observations."""
    labelled = [(ms, e) for ms, e in outputs if e.get("request_turn")]
    if not labelled:
        return None
    anchor_ms, anchor = max(labelled, key=lambda pair: (pair[0], pair[1].get("record_seq", -1)))
    if utterance_key(anchor) in excluded or not any(same_reply(f, anchor) for f in body):
        return None
    scope_keys = ("session_id", "request_id", "generation", "run")
    epochs = {anchor.get("output_epoch")}
    if type(anchor.get("output_epoch")) is not int:
        return None
    for ms, e in outputs:
        if ms < anchor_ms:
            continue
        epoch = e.get("output_epoch")
        if (ms == anchor_ms and epoch == anchor["output_epoch"] and e.get("request_turn") == anchor["request_turn"]
                and all(e.get(k) == anchor.get(k) for k in scope_keys)):
            continue
        if (ms == anchor_ms or type(epoch) is not int or epoch <= anchor["output_epoch"]
                or any(e.get(k) != anchor.get(k) for k in scope_keys) or utterance_key(e) in excluded):
            return None
        epochs.add(epoch)
    if any(ms > anchor_ms and (e["event"].startswith("INTERRUPT_") or
           e["event"].startswith("ASR_") and e.get("turn") != anchor["request_turn"])
           for ms, e in relevant):
        return None
    if any(ms >= anchor_ms and status in ("STOPPED", "FAILED", "NO_OUTPUT", "CANCELED", "CANCELLED", "FLUSHED")
           for ms, status in signals):
        return None

    window_keys = ("generation", "sessionHash", "requestHash", "responseHash", "windowStart", "flush")
    if (not all(fields.get(k, "").startswith("sha256_") for k in ("sessionHash", "requestHash", "responseHash"))
            or not all(fields.get(k, "").isdigit() for k in ("windowStart", "flush"))):
        return None
    expected_window = tuple(fields[k] for k in window_keys)
    history = [(ms, f) for ms, f in interactions if anchor_ms <= ms <= state_ms]
    next_ms = min((ms for ms, e in outputs if ms > anchor_ms), default=anchor_ms)
    first_seen = min((ms for ms, f in history if ms < next_ms and f.get("epoch") == str(anchor["output_epoch"])),
                     default=None)
    if first_seen is None:
        return None
    seen_epochs = set()
    for ms, f in history + [(state_ms, fields)]:
        if ms < first_seen:
            continue
        if (f.get("stage") != "interaction" or f.get("lifecycle") != "ACTIVE" or f.get("admitted") != "true"
                or tuple(f.get(k) for k in window_keys) != expected_window):
            return None
        seen_epochs.add(f.get("epoch"))
    if seen_epochs != {str(epoch) for epoch in epochs}:
        return None
    return anchor


def prior_body_in_same_window(outputs, body, captions, relevant, fields, state_ms, signals, interactions, reference):
    """Prove that an earlier player answered this question. This never identifies the latest output."""
    expected, previous = map(normalized, reference)
    latest_ms, latest = max(outputs, key=lambda pair: (pair[0], pair[1].get("record_seq", -1)))
    scope = ("request_id", "session_id", "generation", "run")
    def scoped(event):
        return all(latest.get(k) is not None and event.get(k) == latest[k] for k in scope)
    def hashed(value):
        return "sha256_" + hashlib.sha256(value.encode()).hexdigest()[:32]
    latest_hash = fields.get("responseHash")
    if (type(latest.get("output_epoch")) is not int or not scoped(latest) or fields.get("sessionHash") != hashed(latest["session_id"])
            or fields.get("requestHash") != hashed(latest["request_id"])):
        return False
    caption_ids = {hashed(c["turn"]):c for c in captions if scoped(c)}
    if latest_hash not in caption_ids:
        return False
    window_keys = ("generation", "sessionHash", "requestHash", "windowStart", "flush")
    if not all(fields.get(k, "").isdigit() for k in ("windowStart", "flush")):
        return False
    for final in body:
        phrase = normalized(final.get("text") or "")
        if not scoped(final) or len(phrase) < 4 or phrase not in expected or phrase in previous:
            continue
        anchors = {h for h,c in caption_ids.items() if h != latest_hash and same_reply(final, c)}
        for start, out in outputs:
            epoch = out.get("output_epoch")
            if (not scoped(out) or not observation_ms(final) <= start < latest_ms or type(epoch) is not int or epoch >= latest["output_epoch"]
                    or out.get("request_turn") not in (None, final.get("turn"))):
                continue
            if not any(start <= ms < latest_ms and f.get("epoch") == str(epoch) and f.get("responseHash") in anchors
                       for ms, f in interactions):
                continue
            if any(ms >= start and (e["event"].startswith(("ASR_", "INTERRUPT_")) or not scoped(e)
                   or e.get("request_turn") not in (None, final.get("turn"))) for ms,e in relevant):
                continue
            if any(ms >= start and signal in ("STOPPED","FAILED","NO_OUTPUT","CANCELED","CANCELLED","FLUSHED")
                   for ms,signal in signals):
                continue
            if any(start <= ms <= state_ms and (f.get("stage") != "interaction" or f.get("lifecycle") != "ACTIVE"
                   or f.get("admitted") != "true" or any(f.get(k) != fields.get(k) for k in window_keys))
                   for ms,f in interactions):
                continue
            return True
    return False


def body_playback_evidence(events, wake, excluded, question_ms, fields, state_ms, signals, interactions=(),
                           association=None, handoff_reference=None):
    """Return readiness and its evidence on the device clock, for one PC question."""
    if fields.get("generation") != str(wake.get("generation")):
        return False, "会话代次不匹配", None
    if (fields.get("stage"), fields.get("lifecycle"), fields.get("admitted"), fields.get("mic")) != (
            "interaction", "ACTIVE", "true", "READY"):
        return False, "本地输入尚未就绪", None
    relevant = []
    # Keep partial subtitles as activity. The two log collectors can deliver
    # the same record more than once, or deliver an older record late.
    subtitles_seen = set()
    caption_turns = {}
    for e in events:
        name = e["event"]
        if (name not in ("ASR_FIRST_TEXT", "ASR_TEXT", "ASR_FINAL", "TTS_TEXT", "TTS_FIRST_AUDIO", "TTS_FIRST_OUTPUT",
                         "INTERRUPT_REQUESTED", "INTERRUPT_STOPPED")
                or request_scope(e, wake) != "本次请求"):
            continue
        ms = observation_ms(e)
        if ms < question_ms:
            continue
        if name == "TTS_TEXT":
            if utterance_key(e) not in excluded:
                subtitles_seen.add((e.get("run"), e.get("record_seq"), ms, e.get("turn"),
                                    e.get("text_id"), e.get("part"), e.get("text"), e.get("complete")))
                if e.get("turn") and not e.get("interrupted") and not e.get("gap"):
                    caption_turns[(e.get("session_id"), e["turn"], e.get("utterance"), e.get("request_turn"))] = e
            if e.get("complete") is not True:
                continue
        relevant.append((ms, e))
    outputs = [(ms, e) for ms, e in relevant if e["event"] == "TTS_FIRST_OUTPUT"]
    if not outputs:
        return False, "尚未取得本轮正文首输出", None
    start, output = max(outputs, key=lambda pair: (pair[0], pair[1].get("record_seq", -1)))
    epoch = output.get("output_epoch")
    body = [parts[-1] for parts in final_groups([e for _, e in relevant if utterance_key(e) not in excluded])
            if (text := normalized(joined_parts(parts) or "")) and text not in WAKE_FORMS + CONFIRMED_WAKE_TRANSCRIPTS]
    if (not output.get("session_id") or epoch is None or str(epoch) != fields.get("epoch")
            or utterance_key(output) in excluded):
        return False, "最新播放周期未关联到本轮正文", None
    owner = output
    owner_turn = output.get("request_turn")
    handoff_only = False
    label = f"epoch={epoch}"
    if output.get("request_turn"):
        if not any(same_reply(f, output) for f in body):
            return False, "最新播放周期未关联到本轮正文", None
    else:
        owner = continuation_anchor(outputs, relevant, body, excluded, fields, state_ms, signals, interactions)
        if owner is not None:
            owner_turn = owner["request_turn"]
            label = f"同一回复窗口接续播报 epoch={owner['output_epoch']}→{epoch}"
        else:
            # The player can omit request_turn. Its responseHash identifies the bot subtitle turn;
            # that subtitle still carries the utterance of the user's scoped ASR final.
            def matches_hash(value, field):
                return bool(value and fields.get(field) == "sha256_" + hashlib.sha256(value.encode()).hexdigest()[:32])
            owners = {f["turn"] for caption in caption_turns.values()
                      if caption.get("session_id") == output["session_id"] and matches_hash(caption["turn"], "responseHash")
                      for f in body if f.get("turn") and same_reply(f, caption)}
            if (len(owners) != 1 or not matches_hash(output["session_id"], "sessionHash")
                    or not matches_hash(output.get("request_id"), "requestHash")):
                if not handoff_reference or not prior_body_in_same_window(
                        outputs, body, caption_turns.values(), relevant, fields, state_ms, signals,
                        interactions, handoff_reference):
                    return False, "最新播放周期未关联到本轮正文", None
                handoff_only = True
                label = f"本问已有正文，后段播报归属待确认，仅放行追问 epoch={epoch}"
            else:
                owner_turn = owners.pop()
                label = f"本轮字幕与播放器 responseHash 一致，epoch={epoch}"
    if state_ms < start or fields.get("playback") != "IDLE":
        return False, "等待本轮播放转为空闲", None
    if any(ms > start and (e["event"] in ("TTS_FIRST_AUDIO", "INTERRUPT_REQUESTED", "INTERRUPT_STOPPED")
           or e["event"] == "ASR_FINAL" and e in body and not same_reply(e, output)) for ms, e in relevant):
        return False, "正文首输出之后出现新的音频、输入或打断", None
    subtitles = [e for _, e in relevant if e["event"] == "TTS_TEXT" and not e.get("interrupted")
                 and not e.get("gap") and output.get("utterance") is not None
                 and e.get("utterance") == output["utterance"] and e.get("session_id") == output["session_id"]]
    last = max(subtitles, key=lambda e: e.get("record_seq", -1), default={})
    final_text = joined_parts([e for e in subtitles if all(e.get(k) == last.get(k)
                              for k in ("turn", "revision", "text_id"))]) if subtitles else None
    cycle = [(ms, status) for ms, status in signals if ms >= start]
    end = max((ms for ms, status in cycle if status in ("COMPLETED", "MEDIA_END")), default=0)
    if any(ms >= end and status not in ("COMPLETED", "MEDIA_END") for ms, status in cycle):
        end = 0
    if any(status in ("FAILED", "NO_OUTPUT", "CANCELED", "CANCELLED", "FLUSHED", "STOPPED") for _, status in cycle):
        return False, "本轮播放周期中断", None
    last_start = max((ms for ms, status in cycle if status == "FIRST_OUTPUT"), default=0)
    if last_start > state_ms:
        return False, "新输出出现后尚未重新确认排空", None
    drained = (fields.get("acceptedMedia", "").isdigit() and fields.get("observedMedia", "").isdigit()
               and int(fields["observedMedia"]) >= int(fields["acceptedMedia"]) > 0
               and fields.get("playedFrames", "").isdigit() and int(fields["playedFrames"]) > 0
               and fields.get("outputKnown") != "false" and fields.get("drained") != "false")
    if end and output.get("request_turn"):
        if any(ms == end and status == "COMPLETED" for ms, status in cycle):
            return True, f"本轮正文播放器 COMPLETED，epoch={epoch}", None
        if drained and state_ms >= end and final_text:
            return True, f"本轮媒体结束请求后本地水位已排空，epoch={epoch}", None
    if drained:
        if handoff_only and association is not None:
            association["handoff_only"] = True
        elif association is not None:
            link = "caption_response_hash" if owner is None else ("request_turn" if owner is output else "continuation")
            association.update(basis=link, asr_turn=owner_turn, session_id=output["session_id"],
                               response_hash=fields.get("responseHash"), output_epoch=epoch,
                               output_record_seq=output.get("record_seq"))
        activity = (output["session_id"], owner_turn, handoff_only, fields.get("responseHash"), epoch, start, last_start,
                    fields.get("flush"), fields["acceptedMedia"], fields["observedMedia"],
                    fields["playedFrames"], frozenset(subtitles_seen))
        return False, f"本轮本地已排空，{label}", activity
    return False, "等待本轮本地播完证据", None


def listening_without_reply(fields):
    """Require active listening and no bot audio or pending media after an unanswered turn."""
    required = dict(FOLLOWUP_FIELDS, device="READY", mediaWait="NOT_WAITING",
                    cloudBotVoice="false", playedFrames="0", stage="interaction")
    del required["responsePending"]
    return (fields.get("activeRole") in ("null", "bot")
            and all(fields.get(key) == value for key, value in required.items()))


def next_question_wait_ms(fields, state_ms, now_ms, wake, question_ms, events, signals, last_busy_ms,
                           interactions=(), capture_finished=False, quiet_seconds=REPLY_QUIET_SECONDS):
    """Schedule a stimulus from local input/output state, independently of metric ownership."""
    if (not now_ms or state_ms < question_ms or last_busy_ms > state_ms
            or fields.get("generation") != str(wake.get("generation"))
            or (fields.get("stage"), fields.get("lifecycle"), fields.get("admitted"), fields.get("mic"),
                fields.get("playback")) != ("interaction", "ACTIVE", "true", "READY", "IDLE")):
        return None
    accepted, observed = fields.get("acceptedMedia"), fields.get("observedMedia")
    if accepted is not None and observed is not None:
        if not (str(accepted).isdigit() and str(observed).isdigit()) or int(observed) < int(accepted):
            return None
    # Repeated LISTENING snapshots can change unrelated fields while the player stays idle.
    # Date the current idle player state from its first observation after the last busy state.
    last_activity = state_ms
    player_keys = ("playback", "epoch", "playedFrames", "acceptedMedia", "observedMedia")
    player_state = tuple(fields.get(k) for k in player_keys)
    for stamp, snapshot in sorted(interactions, key=lambda item: item[0], reverse=True):
        if stamp > state_ms:
            continue
        if (stamp < max(question_ms, last_busy_ms) or snapshot.get("stage") != "interaction"
                or snapshot.get("generation") != fields.get("generation")
                or tuple(snapshot.get(k) for k in player_keys) != player_state):
            break
        last_activity = stamp
    saw_output = False
    for event in events:
        name = event.get("event", "")
        if not name.startswith(("TTS_", "ASR_", "INTERRUPT_")) or request_scope(event, wake) != "本次请求":
            continue
        stamp = observation_ms(event)
        if stamp >= question_ms:
            if name == "TTS_FIRST_OUTPUT" and stamp > state_ms:
                return None
            saw_output |= name == "TTS_FIRST_OUTPUT"
            last_activity = max(last_activity, stamp)
    for ms, signal in signals:
        if signal == "FIRST_OUTPUT" and ms > state_ms:
            return None
        last_activity = max(last_activity, ms)
    if (saw_output or capture_finished) and now_ms >= last_activity:
        return max(0, quiet_seconds * 1000 - (now_ms - last_activity))
    return None


def stalled_first_audio(fields, last, recent):
    """The original session still captures, with no audio delivered after a full idle budget."""
    needed = dict(stage="interaction", lifecycle="ACTIVE", admitted="true", mic="READY", capture="CAPTURING",
                  playback="IDLE", playedFrames="0", mediaWait="WAITING_FIRST_AUDIO", cloudBotVoice="false")
    if (last.get("recording_end_reason") != "no_progress_timeout" or
            last.get("idle_at_decision_seconds",0) < TURN_WAIT_SECONDS or last.get("mic_quiet_at_timeout_seconds",0) < 8
            or any(fields.get(k) != v for k,v in needed.items())):
        return False
    accepted, observed = fields.get("acceptedMedia",""), fields.get("observedMedia","")
    seq = last.get("last_seq_at_timeout")
    return (type(seq) is int and accepted.isdecimal() and observed.isdecimal() and int(accepted)==int(observed)
            and not any(e["event"] in ("TTS_FIRST_AUDIO","TTS_FIRST_OUTPUT") or
                        (e["event"].startswith(("ASR_","TTS_")) and isinstance(e.get("record_seq"),int)
                         and e["record_seq"] > seq) for e in recent))


def listening_after_interrupted_reply(events, wake, excluded, since_ms, fields, state_ms):
    if fields.get("responsePending") != "false" or not listening_without_reply(fields):
        return False
    stop_ms = empty_ms = activity_ms = 0
    for e in events:
        name = e.get("event", "")
        if not name.startswith(("ASR_", "TTS_", "INTERRUPT_")) or request_scope(e, wake) != "本次请求":
            continue
        if utterance_key(e) in excluded:
            continue
        stamp = observation_ms(e)
        if stamp < since_ms:
            continue
        if name == "INTERRUPT_STOPPED":
            stop_ms = max(stop_ms, stamp)
        elif (name == "ASR_FINAL" and e.get("complete") and e.get("text") == "" and not e.get("suppressed")
              and e.get("parts", 1) == 1 and not e.get("gap")):
            empty_ms = max(empty_ms, stamp)
        else:
            activity_ms = max(activity_ms, stamp)
    return empty_ms if stop_ms > 0 and activity_ms <= empty_ms and stop_ms <= empty_ms <= state_ms else None


def backchannel_on_previous_output(fields, previous, events):
    """A rejected interjection can leave the previous reply's media window open."""
    expected = dict(FOLLOWUP_FIELDS, stage="interaction", captureReleased="false",
                    cloudBotVoice="false", mediaWait="WAITING_MORE_MEDIA",
                    device="BUFFERING", responsePending="true")
    positions = previous.get("local_playback_drained_positions")
    prior = previous.get("followup_device_state", {})
    same_verified_output = (prior.get("playback_confirmed") and all(
        prior.get(k) is not None and fields.get(k) == prior[k]
        for k in ("generation", "epoch", "flush", "acceptedMedia", "observedMedia", "playedFrames")))
    same_track = (positions and all(str(row[0]).isdigit() for row in positions)
                  and fields.get("epoch") == str(previous.get("local_output_epoch")))
    if (fields.get("activeRole") not in ("null", "bot") or not (same_verified_output or same_track)
            or any(fields.get(key) != value for key, value in expected.items())
            or any(e["event"].startswith("TTS_") for e in events)):
        return False
    return only_backchannel_finals(events)


def review_case_scores(directory, rounds, adb, monitor_events=(), single=False):
    from echo_eval.judge.dialogue_asr_ownership import attach_word_scores, case_reviews
    from echo_eval.judge.dialogue_attribution import reconcile_rounds
    paths = [directory if single else directory / f"turn-{r.get('turn')}" for r in rounds]
    if not any((path / "timeline.json").is_file() for path in paths):
        return
    try:
        command = ('for f in $(ls -t /data/asr/*.asr.jsonl 2>/dev/null | head -3); do cat "$f"; done')
        lines = shell_bytes(adb, command, timeout=5).splitlines()
    except (OSError, AdbError, subprocess.TimeoutExpired):
        lines = []
    windows, extra, timelines = [], [], []
    for i, r in enumerate(rounds):
        path = paths[i]
        timeline = path / "timeline.json"
        events = json.loads(timeline.read_text("utf-8-sig")) if timeline.is_file() else []
        timelines.append(events)
        windows.append(events[r["question_event_index"]:] if isinstance(r.get("question_event_index"),int) else [])
        wake = r.get("wake_event") or {}
        start = r.get("question_device_start_ms")
        end = rounds[i+1].get("question_device_start_ms") if i+1 < len(rounds) else None
        if end is None and start is not None and wake.get("time"):
            log = path / "s50-timing.log"
            if log.is_file():
                with log.open(encoding="utf8",errors="replace") as f:
                    marks = [line[:18] for line in f if " EchoEvalVoice:" in line]
                if marks:
                    tz = datetime.strptime(wake["time"], "%Y-%m-%d %H:%M:%S.%f %z").tzinfo
                    end = logcat_wall_ms(marks[-1], start, tz)
        found = []
        for s in r.get("asr_segments", ()):
            s["order_ms"] = observation_ms(s)
        if start is not None and end is not None:
            for line in lines:
                e = dump_final_event(line,wake,start)
                if e and e["observed_at_ms"] < end:
                    found.append(dict(e, offline_dump=True, order_ms=e["observed_at_ms"]))
        extra.append(found)
        if found:
            r["asr_dump_finals"] = found
    # The turn recorder closes between PC questions; the continuous S50 collector
    # also sees and timestamps late finals, captions and actual player transitions.
    from bisect import bisect_right
    starts = [(r["question_device_start_ms"], i) for i,r in enumerate(rounds)
              if isinstance(r.get("question_device_start_ms"), int)]
    starts.sort()
    boundaries = [ms for ms,_ in starts]
    known = {(e.get("run"), e.get("record_seq")) for window in windows for e in window}
    states = []
    augmented = set()
    wake = next((r["wake_event"] for r in rounds if r.get("wake_event")), {})
    if starts and wake.get("time"):
        tz = datetime.strptime(wake["time"], "%Y-%m-%d %H:%M:%S.%f %z").tzinfo
        for e in monitor_events:
            if e["event"] == "interaction":
                if e.get("device_pid") == wake.get("device_pid") and e.get("log_time"):
                    states.append((logcat_wall_ms(e["log_time"], boundaries[0], tz), e["fields"]))
                continue
            if e["event"] not in ("ASR_FIRST_TEXT", "ASR_TEXT", "ASR_FINAL", "TTS_TEXT", "TTS_FIRST_OUTPUT"):
                continue
            key = e.get("run"), e.get("record_seq")
            if not key[0] or key[1] is None or key in known or request_scope(e,wake) != "本次请求":
                continue
            pos = bisect_right(boundaries, observation_ms(e))-1
            if pos >= 0:
                i = starts[pos][1]
                windows[i].append(e)
                known.add(key)
                if e["event"] == "ASR_FINAL":
                    augmented.add(i)
    for i in augmented:
        rec = rounds[i]
        copy = dict(rec)
        record_window_asr(copy, windows[i], 0, rec["expected_text"], rec.get("language") or "zh")
        original = {(e.get("run"), e.get("record_seq")) for e in rec.get("asr_segments", [])}
        rec.setdefault("asr_segments", []).extend(dict(e, case_review_recovered=True) for e in copy.get("asr_segments", [])
                if (e.get("run"),e.get("record_seq")) not in original)
    reconcile_rounds(rounds,windows,extra,normalized,playback_states=states)
    ownership = case_reviews(rounds,timelines)
    attach_word_scores(rounds,ownership)
    from echo_eval.judge.dialogue_timing import measure_owned_audio
    for path,r in zip(paths,rounds):
        if r.get("attribution"):
            r["voice_metrics"] = measure_owned_audio(path, r)
            decision = ownership.get(r.get("turn"))
            if decision:
                r["asr_ownership"] = decision
            write_json(path / "voice.json", r)
            write_json(path / "evaluation.json", dict(passed=r["outcome"]=="reply_output_logged",mode="dialogue_voice",**r))


def capture_multi(args, case, index, directory, seen, monitor, before_wake, on_checkpoint=None):
    rounds = []
    case_log_start = len(monitor.items)
    wake = None
    first_mark = turn_mark = None
    first_turn = True
    previous_failure = ""
    reply_ms = 0
    device_question_ms = 0
    question_clock = 0.0
    basis = ""
    last_device_state = {}
    empty_track_sample = None
    previous_turn_keys = set()
    captured_events = ()
    quiet_seconds = getattr(args, "reply_quiet_seconds", REPLY_QUIET_SECONDS)
    quiet = ReplyQuietWindow(quiet_seconds)
    interrupt_quiet = ReplyQuietWindow(INTERRUPT_EMPTY_QUIET_SECONDS)
    handoff_quiet = ReplyQuietWindow(quiet_seconds)
    file_interactions = {}
    state_logs = None
    handoff_reference = None

    def phase():
        return follow_status(monitor.items[turn_mark:], wake["device_pid"], first_turn)

    def observed_phase(turn_events=(), idle=None, unanswered=False, confirmed_empty=False, capture_finished=False):
        nonlocal empty_track_sample, basis, reply_ms, captured_events
        if phase() == "会话已结束或切换":
            quiet.reset()
            return "会话已结束或切换"
        current = "等待追问窗口"
        recent = [e for e in monitor.items[turn_mark:] if request_scope(e, wake) == "本次请求"
                  and utterance_key(e) not in previous_turn_keys]
        if turn_events:
            captured_events = tuple(turn_events)
        live_events = monitor.items[turn_mark:]
        body_events = [*captured_events, *live_events]
        reply_ms = max(reply_ms, latest_body_reply_ms(body_events, wake, previous_turn_keys, device_question_ms))
        lines = state_logs.read(monitor.adb, live_events, wake, device_question_ms, question_clock)
        latest = None
        latest_interaction = None
        latest_phase_ms = 0
        latest_interaction_ms = 0
        last_busy_ms = 0
        signals = set()
        for line in lines:
            if " VoicePlayback: " in line or " AISF_OUTPUT: " in line:
                head = line.split(" ", 5)
                if len(head) == 6 and head[0].isdigit() and head[3].split("-")[0] == str(wake["device_pid"]):
                    parts = dict(x.split("=", 1) for x in head[5].split() if "=" in x)
                    signal = playback_signal(head[4].rstrip(":"), parts)
                    if signal and parts.get("generation") == str(wake.get("generation")):
                        signals.add((int(head[0]), signal))
                continue
            if " AISF_INTERACTION: " in line:
                head = line.split(" ", 5)
                if len(head) == 6 and head[0].isdigit() and int(head[0]) >= device_question_ms and head[3].split("-")[0] == str(wake["device_pid"]):
                    fields = dict(x.split("=", 1) for x in head[5].split() if "=" in x)
                    if fields.get("stage") in ("interaction", "stop_requested"):
                        file_interactions[(int(head[0]), head[5])] = (int(head[0]), fields)
                    if (fields.get("generation") == str(wake.get("generation"))
                            and fields.get("playback") in ("PLAYING", "DRAINING", "BUFFERING", "FLUSHING")):
                        last_busy_ms = max(last_busy_ms, int(head[0]))
                    if wake.get("generation") is not None and fields.get("generation") is not None and int(head[0]) >= latest_interaction_ms:
                        latest_interaction = fields
                        latest_interaction_ms = int(head[0])
                continue
            m = re.match(r"(\d+) .*? (\d+)-\d+ VoiceCore: (?:snapshot lifecycle=|presentation state=)(\w+) phase=(\w+)", line)
            if not m or int(m[1]) <= device_question_ms or int(m[2]) != wake["device_pid"]:
                continue
            if int(m[1]) >= latest_phase_ms:
                latest = (m[3], m[4])
                latest_phase_ms = int(m[1])
        interactions = list(file_interactions.values())
        # logcat often receives a state several seconds before the file writer flushes.
        time_hint = wake.get("time")
        if time_hint:
            try:
                tz = datetime.strptime(time_hint, "%Y-%m-%d %H:%M:%S.%f %z").tzinfo
                for e in live_events:
                    if (e["event"] == "playback_signal" and e["device_pid"] == wake["device_pid"]
                            and e["generation"] == str(wake.get("generation"))):
                        signals.add((logcat_wall_ms(e["log_time"], device_question_ms, tz), e["signal"]))
                    if e["event"] == "interaction" and e["device_pid"] == wake["device_pid"]:
                        stamp = logcat_wall_ms(e["log_time"], device_question_ms, tz)
                        observed = e["fields"]
                        interactions.append((stamp, observed))
                        if (observed.get("generation") == str(wake.get("generation")) and
                                observed.get("playback") in ("PLAYING", "DRAINING", "BUFFERING", "FLUSHING")):
                            last_busy_ms = max(last_busy_ms, stamp)
                found = set()
                for e in reversed(monitor.items[turn_mark:]):
                    name = e["event"]
                    if name not in ("interaction", "phase_snapshot", "presentation") or e.get("device_pid") != wake["device_pid"]:
                        continue
                    kind = "interaction" if name == "interaction" else "phase"
                    if kind in found:
                        continue
                    stamp = logcat_wall_ms(e["log_time"], device_question_ms, tz)
                    if stamp < device_question_ms:
                        continue
                    found.add(kind)
                    if kind == "interaction" and stamp >= latest_interaction_ms:
                        latest_interaction, latest_interaction_ms = e["fields"], stamp
                    if kind == "phase" and stamp >= latest_phase_ms:
                        latest, latest_phase_ms = (e["state"], e["phase"]), stamp
                    if len(found) == 2:
                        break
            except (KeyError, ValueError):
                pass
        if not latest_interaction:
            interrupt_quiet.reset()
        if not latest_interaction or not reply_ms:
            quiet.reset()
        if latest_interaction:
            fields = latest_interaction
            last_device_state.clear()
            last_device_state.update({key: fields[key] for key in
                                      ("stage", "generation", "responseHash", "windowStart", "lifecycle", "admitted", "mic", "acceptedMedia",
                                       "observedMedia", "flush", "semantic", "playback", "capture", "epoch",
                                       "playedFrames", "mediaWait", "cloudBotVoice", "activeRole", "responsePending")
                                      if key in fields}, device_ms=latest_interaction_ms)
            if (fields.get("generation") != str(wake.get("generation")) or fields.get("stage") == "stop_requested"
                    or fields.get("admitted") == "false" or fields.get("lifecycle") in ("STOPPING", "INACTIVE")):
                quiet.reset()
                return "会话已结束或切换"
            if latest and latest[1] == "IDLE" and latest_phase_ms >= latest_interaction_ms:
                quiet.reset()
                return "会话已结束或切换"
            # Only grant permission for the next stimulus. Recompute the same decision at
            # capture, handoff and immediately before playback; never infer a TTS association.
            schedule_wait = None
            if handoff_reference and not (latest and latest[1] == "SPEAKING" and latest_phase_ms > latest_interaction_ms):
                now_ms = (int(lines[0]) if lines and lines[0].isdigit() else
                          device_question_ms + round((time.monotonic() - question_clock) * 1000))
                schedule_wait = next_question_wait_ms(fields, latest_interaction_ms, now_ms, wake, device_question_ms,
                                                       body_events, signals, last_busy_ms, interactions, capture_finished, quiet_seconds)
            if schedule_wait is not None:
                last_device_state["next_question_wait_ms"] = schedule_wait
            empty_ms = listening_after_interrupted_reply(body_events, wake, previous_turn_keys, device_question_ms,
                                                        fields, latest_interaction_ms)
            if empty_ms:
                settled = interrupt_quiet.observe((device_question_ms, empty_ms))
                remaining = max(0, round((interrupt_quiet.seconds - interrupt_quiet.elapsed) * 1000))
                last_device_state.update(next_question_wait_ms=remaining,
                                         interrupt_empty_elapsed_ms=round(interrupt_quiet.elapsed * 1000))
                if not settled:
                    basis = "设备停止播放后已恢复监听，等待迟到的识别或回复"
                    return "等待追问窗口"
                if idle is not None:
                    idle["reply_interrupted"] = True
                basis = f"设备确认停止播放，随后收到空终稿；原会话持续监听且连续 {interrupt_quiet.seconds} 秒无新的识别或回复"
                return "可追问"
            interrupt_quiet.reset()
            if (unanswered and rounds and stalled_first_audio(fields,rounds[-1],recent)
                    and (not latest or latest[1] != "SPEAKING")
                    and mic_capture_active(monitor.adb,wake["device_pid"])):
                basis = "本问首音超时，录音持续静音且设备未收到待播音频；复核原会话仍拾音，仅放行下一问"
                return "可追问"
            if reply_ms:
                if (idle is not None and fields.get("playedFrames", "").isdigit()
                        and fields.get("epoch") not in (None, "-1") and latest_interaction_ms >= reply_ms):
                    epoch = fields["epoch"]
                    frames = int(fields["playedFrames"])
                    highwater = idle.setdefault("frames_by_epoch", {})
                    if epoch in highwater and frames > highwater[epoch]:
                        idle.update(last=time.monotonic(), source="本轮 S50 已播帧数增加")
                        idle["frame_progress"] = idle["last"]
                    highwater[epoch] = max(frames, highwater.get(epoch, 0))
                association = {}
                ready, basis = body_playback_decision(body_events, wake, previous_turn_keys, device_question_ms,
                                                      fields, latest_interaction_ms, signals, quiet, last_busy_ms,
                                                      interactions, association, handoff_reference)
                # Device idle can predate the collector's first quiet sample.
                # Finish the identified player's quiet window before falling back
                # to an unowned handoff that cannot support a playback verdict.
                if not ready and schedule_wait == 0 and not association.get("asr_turn"):
                    ready = True
                    association = {"handoff_only": True}
                    basis = f"同会话输入就绪、播放空闲且连续 {quiet_seconds} 秒无新活动，仅放行下一问"
                if idle is not None:
                    idle.pop("output_association", None)
                    idle["handoff_only"] = ready and association.get("handoff_only", False)
                    if ready and association and not idle["handoff_only"]:
                        idle["output_association"] = association
                last_device_state["playback_basis"] = basis
                last_device_state["playback_confirmed"] = bool(ready and quiet.since is None and not association.get("handoff_only"))
                if quiet.since is not None:
                    last_device_state["reply_quiet_seconds"] = round(quiet.elapsed, 3)
                    last_device_state["playback_estimated"] = ready
                    # Both stamps are from the S50 wall clock.
                    last_device_state["recent_drain"] = bool(lines and lines[0].isdigit()
                        and 0 <= int(lines[0])-latest_interaction_ms <= max(1, TURN_WAIT_SECONDS-quiet_seconds-1)*1000)
                return "可追问" if ready else current
            if schedule_wait == 0 and not confirmed_empty:
                if idle is not None:
                    idle["handoff_only"] = True
                    idle.pop("output_association", None)
                basis = f"同会话输入就绪、播放空闲且连续 {quiet_seconds} 秒无新活动，仅放行下一问"
                return "可追问"
            if (fields.get("semantic") in ("THINKING", "SPEAKING") or fields.get("playback") == "PLAYING"
                    or fields.get("cloudBotVoice") == "true"):
                return "设备仍在思考或播报"
            if (confirmed_empty and not reply_ms and listening_without_reply(fields)
                    and (latest_interaction_ms >= latest_phase_ms or latest in (("ACTIVE", "LISTENING"), ("LISTENING", "FOLLOW_UP")))
                    and mic_capture_active(monitor.adb, wake["device_pid"])):
                basis = "本轮空终稿，开播前复核原会话监听、无待播媒体且麦克风仍在采集"
                return "可追问"
            if (unanswered and not reply_ms and listening_without_reply(fields)
                    and latest not in (("ACTIVE", "SPEAKING"), ("ACTIVE", "THINKING"))
                    and not any(e["event"] in ("TTS_FIRST_AUDIO", "TTS_FIRST_OUTPUT") for e in recent)):
                fresh = (latest == ("ACTIVE", "LISTENING") and lines and lines[0].isdigit()
                         and 0 <= int(lines[0]) - max(latest_phase_ms, latest_interaction_ms) <= 5000)
                if fresh or mic_capture_active(monitor.adb, wake["device_pid"]):
                    basis = "本轮无回复超时，原会话持续监听、麦克风就绪且无待播媒体"
                    return "可追问"
            if (unanswered and not reply_ms and len(rounds) >= 2
                    and backchannel_on_previous_output(fields, rounds[-2], recent)
                    and latest not in (("ACTIVE", "SPEAKING"), ("ACTIVE", "THINKING"))
                    and (not rounds[-2].get("local_playback_drained_positions")
                         or local_output_positions(monitor.adb, wake["device_pid"], require_capture=True)
                         == rounds[-2]["local_playback_drained_positions"])):
                basis = "本轮被标记为 backchannel 拒识，原会话仍拾音，上一回复的播放轨和帧位置复核未变"
                return "可追问"
        if latest and latest[1] in ("THINKING", "SPEAKING"):
            return "设备仍在思考或播报"
        if latest and latest[1] == "IDLE":
            return "会话已结束或切换"
        # Empty recognition needs no assistant reply. File logs may flush after
        # the device's idle timeout; corroborate the live turn with AudioFlinger.
        finals = [joined_parts(parts) for parts in final_groups(recent)]
        if (reply_ms or not finals or any(t != "" for t in finals)
                or any(e["event"].startswith("TTS_") or e["event"] in ("ASR_TEXT", "ASR_FIRST_TEXT") and e.get("text")
                       for e in recent)):
            empty_track_sample = None
            return current
        # The last listening transition may precede question playback. A fresh
        # empty final proves this session received this turn, even without a new transition.
        context = active_listening_context(monitor.adb, wake["device_pid"])
        if (context and wake.get("generation") is not None and context.get("generation") == wake["generation"]
                and (not context.get("request_hash") or request_scope(wake, context) == "本次请求")
                and phase() != "会话已结束或切换"):
            basis = "本轮空终稿，原会话仍在等待用户说话"
            return "可追问"
        try:
            dump = shell_bytes(monitor.adb, "dumpsys media.audio_flinger", timeout=2)
        except (OSError, AdbError, subprocess.TimeoutExpired):
            return current
        if not re.search(r"(?m)^\s*yes\s+\d+\s+" + str(wake["device_pid"]) + r"\s+", dump):
            return current
        tracks = drained_tracks(dump, wake["device_pid"])
        if tracks is None:
            players = read_players(monitor.adb, wake["device_pid"])
            if players is None or any(v[0] not in ("paused", "stopped", "idle", "released") for v in players.values()):
                empty_track_sample = None
                return current
            tracks = {}
        now = time.monotonic()
        if empty_track_sample is None or empty_track_sample[0] != tracks:
            empty_track_sample = (tracks, now)
        elif now - empty_track_sample[1] >= 1:
            basis = "本轮空终稿，原进程仍拾音且输出轨道持续空闲"
            return "可追问"
        return current

    def handoff():
        nonlocal basis
        last = rounds[-1] if rounds else {}
        unanswered = (last.get("recording_end_reason") == "no_progress_timeout" and last.get("question_playback_completed")
                      and not last.get("audio_in_window") and not last.get("tts_first_output"))
        confirmed_empty = bool(last.get("empty_ready_at")) and not any(
            e.get("record_seq", -1) > last["empty_record_seq"] and request_scope(e, wake) == "本次请求"
            and (e["event"].startswith("TTS_") or e["event"].startswith("ASR_") and e.get("text"))
            for e in monitor.items[turn_mark:])
        current = observed_phase(unanswered=unanswered, confirmed_empty=confirmed_empty, capture_finished=True)
        if current == "等待追问窗口" and interrupt_quiet.since is not None:
            # The generic player-idle fallback must not replace the interrupt timer.
            handoff_quiet.reset()
            return current
        if current not in ("可追问", "会话已结束或切换"):
            # Capture has finished. An uncertain metric may never close a case.
            # Observe the local player independently, including after an interrupt resets epoch/frames.
            state = last_device_state
            if (state.get("stage") == "interaction" and state.get("generation") == str(wake.get("generation"))
                    and state.get("lifecycle") == "ACTIVE" and state.get("admitted") == "true"
                    and state.get("mic") == "READY" and state.get("playback") == "IDLE"):
                newest = max((observation_ms(e) for e in (*captured_events, *monitor.items[turn_mark:])
                              if e["event"].startswith(("TTS_", "INTERRUPT_"))
                              and request_scope(e, wake) == "本次请求"), default=0)
                signature = tuple(state.get(k) for k in ("generation","epoch","flush","acceptedMedia","observedMedia","playedFrames"))
                settled = handoff_quiet.observe((device_question_ms, signature, newest))
                state["next_question_wait_ms"] = max(0, round((quiet_seconds - handoff_quiet.elapsed) * 1000))
                if settled:
                    basis = f"原会话仍拾音，播放器持续空闲 {quiet_seconds} 秒，仅放行下一问"
                    return "可追问"
                basis = "原会话仍拾音，观察播放器空闲时间"
                return "等待追问窗口"
            handoff_quiet.reset()
        if current in ("可追问", "会话已结束或切换", "设备仍在思考或播报"):
            if current == "设备仍在思考或播报":
                keys = ("semantic", "playback", "mediaWait", "activeRole", "epoch", "playedFrames")
                detail = " ".join(f"{k}={last_device_state[k]}" for k in keys if k in last_device_state)
                basis = (current + " " + detail).rstrip()
                return "等待追问窗口"
            return current
        if confirmed_empty and time.monotonic() - last["empty_ready_at"] <= 5:
            basis = "本轮空终稿，S50 原进程仍拾音且未出现新的回复"
            return "可追问"
        if not reply_ms:
            basis = "尚未确认原会话可接收追问"
        return "等待追问窗口"

    def check_handoff(last_progress):
        nonlocal basis
        left = last_progress + TURN_WAIT_SECONDS - time.monotonic()
        status = wait_followup(monitor, handoff, left) if left > 0 else handoff()
        # Capture can end on an empty final, followed by a real answer during
        # cleanup. Allow the quiet check to finish only for a recent drain.
        if status == "等待追问窗口" and quiet.since is not None:
            elapsed = time.monotonic() - quiet.since
            if 0 <= elapsed < quiet_seconds and last_device_state.get("recent_drain"):
                status = wait_followup(monitor, handoff, quiet_seconds - elapsed + 1)
        if status == "等待追问窗口" and last_device_state.get("next_question_wait_ms") is not None:
            remaining = last_device_state["next_question_wait_ms"] / 1000
            status = wait_followup(monitor, handoff, remaining + 1)
        if status != "等待追问窗口":
            return status
        # The wait budget is for a lack of progress. Take a final fresh decision; only
        # positive device evidence may withhold the next stimulus after that budget.
        last_player = None
        last_change = time.monotonic()
        deadline = rounds[-1].get("question_end_monotonic", last_change) + getattr(
            args, "playback_hard_limit", getattr(args, "playback_timeout", 180))
        while True:
            if time.monotonic() >= deadline:
                basis = "追问前等待播放器结束达到上限，停止本例追问"
                return "等待追问窗口"
            status = handoff()
            if status != "等待追问窗口":
                return status
            try:
                players = read_players(monitor.adb, wake["device_pid"])
            except subprocess.TimeoutExpired:
                players = None
            state = last_device_state
            if phase() == "会话已结束或切换":
                return "会话已结束或切换"
            active = (any(p[0] == "started" for p in players.values()) if players is not None else
                      state.get("playback") in ("PLAYING", "DRAINING", "BUFFERING", "FLUSHING"))
            if not active:
                basis = "已到无进展上限，未检测到仍在播放的设备音轨，仅放行下一问"
                return "可追问"
            fingerprint = (tuple(sorted((players or {}).items())), state.get("epoch"), state.get("playedFrames"),
                           state.get("observedMedia"), state.get("acceptedMedia"), state.get("flush"))
            if last_player != fingerprint:
                last_player, last_change = fingerprint, time.monotonic()
            elif time.monotonic() - last_change >= TURN_WAIT_SECONDS:
                basis = "设备播放器持续活动，但帧数和媒体水位连续 20 秒无进展，停止本例追问"
                return "等待追问窗口"
            with monitor.condition:
                monitor.check_live()
                monitor.condition.wait(1)

    def mark_question(admission):
        nonlocal handoff_reference, state_logs
        nonlocal wake, turn_mark, first_mark, first_turn, reply_ms, device_question_ms, empty_track_sample, previous_turn_keys
        nonlocal captured_events, basis
        nonlocal question_clock
        monitor.mark()
        if wake:
            # Include all retries of the original pre-playback check in the fresh file path.
            state_logs.final_review = True
            status = handoff()
            if status == "等待追问窗口":
                status = check_handoff(rounds[-1].get("last_progress_monotonic", 0))
            if status != "可追问":
                raise WakeBoundaryError(f"播放追问前复核：{status}（{basis}）")
        if wake and phase() == "会话已结束或切换":
            raise WakeBoundaryError("追问准备期间原会话已结束")
        end = len(monitor.items)
        excluded = set()
        if first_mark is None:
            first_mark = end
        else:
            excluded = {utterance_key(e) for e in monitor.items[first_mark:end]} - {None}
        empty_track_sample = None
        handoff_reference = None
        if len(rounds) + 1 < len(case.rounds):
            handoff_reference = (case.rounds[len(rounds)].input_text, case.rounds[len(rounds)-1].input_text if rounds else "")
        captured_events = ()
        quiet.reset()
        handoff_quiet.reset()
        interrupt_quiet.reset()
        file_interactions.clear()
        state_logs = FollowupStateLogs()
        basis = ""
        previous_turn_keys = excluded
        last_device_state.clear()
        first_turn = not rounds
        wake = admission
        turn_mark = end
        reply_ms = 0
        device_question_ms = int(shell_bytes(monitor.adb, "date +%s%3N").strip())
        question_clock = time.monotonic()
        return excluded

    def snapshot(outcome, reason=""):
        record = dict(case_id=case.case_id, wake_event=rounds[0].get("wake_event"),
                      wake_accepted=rounds[0].get("wake_accepted"), wake_basis=rounds[0].get("wake_basis"),
                      wake_confirmed=rounds[0].get("wake_confirmed"), outcome=outcome,
                      voice_wake_confirmed=rounds[0].get("voice_wake_confirmed", rounds[0].get("wake_confirmed")),
                      adb_wake_fallback=rounds[0].get("adb_wake_fallback"),
                      wake_mode=rounds[0].get("wake_mode"), adb_wake=rounds[0].get("adb_wake"),
                      rounds=list(rounds), session_close=rounds[-1].get("session_close"),
                      asr_rejected_rounds=sum(r.get("missing_asr_kind") == "backchannel_rejected" for r in rounds),
                      planned_rounds=len(case.rounds),
                      played_rounds=sum(bool(r.get("question_playback_completed")) for r in rounds))
        if reason:
            record["error"] = reason
            record["note"] = reason
        write_json(directory / "voice.json", record)
        return record

    for j, row in enumerate(case.rounds):
        if j:
            if not wake or rounds[-1]["outcome"] in ("capture_error", "interrupted", "boundary_unconfirmed"):
                previous_failure = "上一轮未建立可继续采集的会话"
                break
            since = rounds[-1].get("question_end_monotonic", time.monotonic())
            last_progress = rounds[-1].get("last_progress_monotonic", time.monotonic())
            handoff_start = time.perf_counter()
            status = check_handoff(last_progress)
            rounds[-1].setdefault("stage_timings_ms", {})["followup_wait"] = _elapsed_ms(handoff_start)
            rounds[-1]["followup_decision_seconds"] = round(time.monotonic() - since, 3)
            rounds[-1]["followup_basis"] = basis
            if last_device_state:
                rounds[-1].setdefault("followup_device_state", dict(last_device_state))
            print(f"第 {row.turn} 轮追问前状态：{status} {basis}", flush=True)
            if status != "可追问":
                previous_failure = (f"未在本轮等待预算内确认可追问：{basis}"
                                    if status == "等待追问窗口" else status)
                if wake and status == "等待追问窗口":
                    rounds[-1]["session_close"] = close_session(monitor.adb, wake["device_pid"], monitor.items[turn_mark:], wake)
                break
        print(f"用例 {index}，第 {row.turn}/{len(case.rounds)} 轮：{row.input_text}", flush=True)
        result = capture_case(args, case, index, directory / f"turn-{row.turn}", seen, True,
                              before_wake if not j else None, row=row, inherited_wake=wake,
                              session_adb=monitor.adb, before_question=mark_question, next_phase=observed_phase,
                              wait_after_missing_asr=False, close_at_end=j+1 == len(case.rounds),
                              monitor_events=lambda: monitor.items[turn_mark:])
        if result["outcome"] == "boundary_unconfirmed" and not j:
            return result
        # Save the playback evidence at the decision, including the last turn
        # which has no subsequent handoff and closes the device session.
        if result.get("recording_end_reason") == "follow_up_ready" and last_device_state:
            result["followup_device_state"] = dict(last_device_state)
        if state_logs is not None and result.get("question_playback_started"):
            result["followup_log_stats"] = state_logs.stats
        rounds.append(result)
        if result.get("recording_end_reason") == "playback_timeout":
            previous_failure = result.get("note") or "播报等待超时"
            break
        if result["outcome"] in ("boundary_unconfirmed", "pid_changed", "pid_timeout"):
            previous_failure = result.get("error") or "追问前未确认原会话仍可追问"
            break
        if j + 1 < len(case.rounds):
            checkpoint_start = time.perf_counter()
            checkpoint = snapshot("in_progress")
            if on_checkpoint is not None:
                on_checkpoint(index, checkpoint)
            result.setdefault("stage_timings_ms", {})["checkpoint"] = _elapsed_ms(checkpoint_start)
    failed = next((r for r in rounds if r["outcome"] != "reply_output_logged"), None)
    outcome = "followup_not_run" if previous_failure else "reply_output_logged"
    if failed and not (previous_failure and rounds[-1]["outcome"] == "boundary_unconfirmed"):
        outcome = failed["outcome"]
    for r in rounds:
        if r["outcome"] in ("interrupted", "capture_error"):
            outcome = r["outcome"]
            break
    reason = (failed or {}).get("error") or (failed or {}).get("note")
    details = [previous_failure] if previous_failure else []
    device_end = None
    if previous_failure and wake and turn_mark is not None:
        # A failing gateway can stop immediately after WAKE_ACCEPTED, before
        # the first question marker. The case boundary still isolates its generation.
        stop_start = case_log_start if len(rounds)==1 else turn_mark
        for event in reversed(monitor.items[stop_start:]):
            fields = event.get("fields") or {}
            if (event.get("event") == "interaction" and event.get("device_pid") == wake.get("device_pid")
                    and fields.get("stage") == "stop_requested" and wake.get("generation") is not None
                    and fields.get("generation") == str(wake["generation"]) and fields.get("reason")):
                stop = {k: fields[k] for k in ("reason", "generation", "failureLayerHash", "failureCodeHash",
                                               "lifecycle", "bound") if k in fields}
                stop["log_time"] = event.get("log_time")
                rounds[-1]["device_session_stop"] = stop
                device_end = stop
                details.append("S50 stop_requested reason=" + stop["reason"])
                break
    if (device_end and len(rounds)==1 and not rounds[0].get("asr_text") and not rounds[0].get("audio_in_window")
            and device_end.get("reason")=="ERROR" and device_end.get("lifecycle")=="PREPARING"
            and device_end.get("bound")=="NOT_READY"):
        last=rounds[0]
        reason_before=reason
        last.update(outcome="device_session_ended",missing_asr_kind="device_prepare_error",
                    note="S50 建会准备阶段报错，尚未绑定，未取得正文 ASR 或 TTS")
        reason=last["note"]
        if reason_before in details:
            details.remove(reason_before)
        outcome="device_session_ended"
    if (device_end and device_end["reason"] in ("ERROR","IDLE_TIMEOUT") and len(rounds)>1
            and rounds[-1]["outcome"]=="boundary_unconfirmed" and not rounds[-1].get("question_playback_started")):
        # The device stopped after the previous handoff check, before the new
        # stimulus. Preserve the case, then check readiness for the next case.
        last=rounds[-1]
        last["outcome"]="device_session_ended"
        outcome="device_session_ended"
        path=directory/f"turn-{last['turn']}"
        write_json(path/"voice.json",last)
        write_json(path/"evaluation.json",dict(passed=None,executed=False,mode="dialogue_voice",**last))
    if reason and reason != previous_failure:
        details.append(reason)
    execution_outcome = outcome
    preflight_failure = rounds[-1]["outcome"] in ("pid_changed", "pid_timeout")
    # The interrupted round has no stimulus. Only review the earlier questions.
    review_rounds = rounds[:-1] if preflight_failure else rounds
    if review_rounds:
        review_case_scores(directory, review_rounds, monitor.adb, monitor.items[first_mark:] if first_mark is not None else ())
    if any(r.get("attribution") for r in rounds):
        failed = next((r for r in rounds if r["outcome"] != "reply_output_logged"), None)
        if execution_outcome not in ("capture_error","interrupted","boundary_unconfirmed"):
            outcome = failed["outcome"] if failed else ("followup_not_run" if previous_failure else "reply_output_logged")
        if reason and reason in details:
            details.remove(reason)
        if failed:
            details.append(failed.get("error") or failed.get("note") or failed["outcome"])
    # A later preflight failure takes precedence over earlier ASR/TTS scoring failures.
    if preflight_failure:
        execution_outcome = outcome = rounds[-1]["outcome"]
        details = [rounds[-1]["error"]]
    record = snapshot(outcome, "；".join(details))
    if device_end:
        record["device_session_stop"] = device_end
    record["execution_outcome"] = execution_outcome
    write_json(directory / "voice.json", record)
    return record


def stop_reason(result, *, monitors_readiness=False):
    outcome = result.get("execution_outcome", result["outcome"])
    if outcome == "pid_timeout":
        return result["error"]
    if outcome == "pid_changed":
        return ""
    close = result.get("session_close")
    if close and not close["ok"]:
        return close["status"]
    if (monitors_readiness and (result.get("device_session_stop") or {}).get("reason") in ("ERROR","IDLE_TIMEOUT")
            and outcome not in ("capture_error","interrupted","boundary_unconfirmed")):
        return ""
    if close and outcome not in ("capture_error", "interrupted"):
        return ""
    if result.get("recording_end_reason") in SILENCE_TIMEOUTS:
        return "" if monitors_readiness else result["note"]
    if monitors_readiness and outcome == "asr_body_missing":
        return ""
    if outcome in ("capture_error", "interrupted"):
        return result.get("error") or outcome
    if outcome == "playback_end_unconfirmed" or result.get("recording_end_reason") == "playback_timeout":
        return "达到播报等待上限，未确认本条播完"
    if outcome == "asr_body_missing":
        boundary = (result.get("after_missing_asr") or {}).get("status")
        if boundary == "已就绪":
            return ""
        # The only identified output answers the wake word. After the bounded wait
        # a fresh WAKE_ACCEPTED isolates the next case, even if readiness was not logged.
        if (result.get("wake_only_output") and result.get("recording_end_reason") == "first_output_timeout"
                and boundary in ("未见完整就绪信号", "未关联到上一轮")):
            return ""
    if outcome in ("reply_unconfirmed", "asr_body_missing") and (result.get("audio_in_window") or
                                           result.get("recording_end_reason") == "unmatched_active_player"):
        return "发现未能归属的播报或活动播放器，未确认本条播完"
    return ""


def save_summary(batch, cases, records, stopped, *, audio_checks=None):
    mixed = any(len(c.rounds) > 1 for c in cases)
    has_matching = mixed or any(r.get("attribution") for r in records)
    if has_matching:
        write_turns(batch, cases, records)
    rows = []
    for i, (case, result) in enumerate(zip(cases, records), 1):
        rows.append(dict(case_id=case.case_id, name=case.rounds[0].input_text,
                         passed=None if result["outcome"] == "in_progress" else result["outcome"] == "reply_output_logged",
                         run_dir=str(batch / str(i)),
                         error=result.get("error") or result.get("note") or "", outcome=result["outcome"],
                         wake_handover=result.get("wake_handover"),
                         missing_asr_kind=result.get("missing_asr_kind") if result["outcome"] == "asr_body_missing" else None))
    passed = sum(row["passed"] is True for row in rows)
    failed = sum(row["passed"] is False for row in rows)
    def played(record):
        return record.get("played_rounds", int(bool(record.get("question_playback_completed"))))
    round_counts = dict(planned_rounds=sum(len(c.rounds) for c in cases),
                        played_rounds=sum(played(r) for r in records),
                        skipped_in_finished_cases=sum(len(c.rounds) - played(r) for c, r in zip(cases, records)
                                                      if r["outcome"] != "in_progress"))
    if has_matching:
        reviewed = [t for r in records for t in r.get("rounds",[r]) if t.get("attribution")]
        from echo_eval.judge.dialogue_links import match_summary
        round_counts["round_matching"] = match_summary(cases, records, stopped=bool(stopped))
        round_counts.update(reviewed_rounds=len(reviewed), wer_scored_rounds=sum(t.get("wer") is not None for t in reviewed),
                            asr_pending_rounds=sum(t["attribution"]["status"] in ("uncertain","empty_in_window") for t in reviewed))
    write_json(batch / "summary.json", dict(**round_counts, audio_checks=audio_checks or [],
               results=rows, total=len(cases), executed=len(rows),
               passed=passed, failed=failed, errors=0, not_run=len(cases)-len(rows),
               asr_body_missing=sum(r["outcome"] == "asr_body_missing" for r in rows),
               remaining_case_ids=[c.case_id for c in cases[len(rows):]], stop_reason=stopped))


def write_results_csv(batch, cases, records, stopped):
    def flag(value):
        return "" if value is None else ("是" if value else "否")

    with (batch / "batch_results.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["序号", "用例ID", "执行状态", "唤醒成功", "参考问句", "ASR原文", "整句匹配", "WER",
                         "疑似带入唤醒词", "已匹配正文播报输出", "录音结束原因", "说明", "证据目录",
                         "正文额外前缀", "同窗其他非空ASR", "结果类型", "回复关联ASR", "整句评分文本", "下一条唤醒前状态", "ADB唤醒兜底"])
        for i, case in enumerate(cases, 1):
            ref = case.rounds[0].input_text
            if i > len(records):
                writer.writerow([i, case.case_id, "未执行", "", ref, "", "", "", "", "", "", stopped, "", "", "", "", "", "", "", ""])
                continue
            r = records[i-1]
            passed = r["outcome"] == "reply_output_logged"
            details = [r.get("error") or r.get("note"), r.get("wer_note")]
            if r.get("confirmed_wake_mistranscription"):
                details.append("正文前缀为已确认的唤醒词误识别")
            transcript = r.get("asr_text")
            if transcript is None and "asr_segments" in r:
                transcript = "\n".join(s["text"] for s in r["asr_segments"])
            status = "进行中" if r["outcome"] == "in_progress" else ("通过" if passed else "失败")
            writer.writerow([i, case.case_id, status, flag(r.get("voice_wake_confirmed", r.get("wake_confirmed", r.get("wake_accepted")))), ref,
                             transcript, flag(r.get("sentence_match")),
                             format(r["wer"], ".2%") if r.get("wer") is not None else "",
                             "待复核" if r.get("asr_extra_prefix") and r.get("suspected_wake_prefix") is None
                             else flag(r.get("suspected_wake_prefix")), flag(r.get("tts_first_output")),
                             r.get("recording_end_reason") or r["outcome"],
                             "；".join(x for x in details if x), str(i), r.get("asr_extra_prefix"),
                             " | ".join(r.get("other_asr_texts") or []), r["outcome"], r.get("reply_asr_text"), r.get("asr_text"),
                             (r.get("wake_handover") or {}).get("status"), flag((r.get("adb_wake_fallback") or {}).get("ok"))])


def load_batch(args):
    cases = load_dialogue_cases(args.excel)
    if args.case_id:
        ids = {v.strip() for v in args.case_id.split(",") if v.strip()}
        missing = ids.difference(c.case_id for c in cases)
        if missing:
            raise ValueError("数据集中没有这些用例：" + ", ".join(sorted(missing)))
        cases = [c for c in cases if c.case_id in ids]
    if not cases:
        raise ValueError("没有可执行的语音用例")
    for case in cases:
        if any(str(row.metadata.get(k) or "no").strip().lower() not in ("no", "false", "0")
               for row in case.rounds for k in ("is_bargein", "expect_bargein")):
            raise ValueError(f"{case.case_id}：当前语音联调不支持打断用例")
    validate_assets(cases, args.audio_dir or args.excel.parent)
    return cases


def run(args):
    cases = load_batch(args)
    args.output.mkdir(parents=True, exist_ok=True)
    batch = Path(mkdtemp(prefix="voice-", dir=args.output)).resolve()
    print(f"批次目录：{batch}", flush=True)
    def init_order():
        write_json(batch / "input.json", dict(
            csv_sha256=hashlib.sha256(args.excel.read_bytes()).hexdigest(),
            case_ids=[case.case_id for case in cases],
        ))
        progress.init_progress([(c.case_id, c.rounds[0].input_text) for c in cases])

    init_order()
    seen_wakes = set()
    records = []
    stopped = ""
    pid_timeout = False
    audio_checks = []
    auto_disable_mic = getattr(args, "auto_disable_mic_effects", False) is True
    audio_blocked = False
    timeout = getattr(args, "ready_timeout", 90)
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("就绪等待时长须为正整数，单位为秒")
    def save_checkpoint(index, record):
        records[index - 1:index] = [record]
        save_summary(batch, cases, records, "", audio_checks=audio_checks)
        write_results_csv(batch, cases, records, "")

    def report_audio_block(message):
        progress.set_batch_phase(phase="audio_enhancements_enabled", phase_label=message)
        save_summary(batch, cases, records, message, audio_checks=audio_checks)
        write_results_csv(batch, cases, records, message)
        print(f"summary_path: {batch / 'summary.json'}", flush=True)
        # Cloud Agent extracts the line immediately after this marker.
        print(f"run: FAIL\n{message}", flush=True)
        return 2

    try:
        check_input_effects(audio_checks, auto_disable=auto_disable_mic)
    except AudioEnhancementsEnabled as exc:
        return report_audio_block(str(exc))
    save_summary(batch, cases, records, stopped, audio_checks=audio_checks)
    vp_report = {}
    quality = None
    if not getattr(args, "no_quality", False):
        from echo_eval.judge.dialogue_quality import BackgroundQuality
        try:
            quality = BackgroundQuality(batch, sum(len(case.rounds) for case in cases),
                                        getattr(args, "quality_model_config", None))
            print(f"独立指标评测已启动，结果 {quality.out}", flush=True)
        except (OSError, RuntimeError) as exc:
            if getattr(args, "wait_for_quality", False):
                raise
            print(f"后台评测未启动，可独立回评：{exc}", file=sys.stderr)
    try:
        voiceprint = nullcontext()
        if getattr(args, "voiceprint_dir", None):
            from echo_eval.runner.voiceprint import grouped, prepare

            def apply_plan(groups):
                nonlocal cases
                ordered = grouped(cases, groups)
                if ordered != cases:
                    cases = ordered
                    init_order()
                    save_summary(batch, cases, records, stopped, audio_checks=audio_checks)

            progress.wait_if_paused()
            voiceprint = prepare(connected_adb(args), cases, args.voiceprint_dir, vp_report,
                                 batch / "voiceprint.pending", on_plan=apply_plan,
                                 strategy=getattr(args, "voiceprint_grouping", "auto"))
        monitor_context = nullcontext()
        mixed = any(len(c.rounds) > 1 for c in cases)
        if mixed:
            args.turn_wait_seconds = TURN_WAIT_SECONDS
        if mixed or getattr(args, "recover_ready_timeout", False):
            timeout = min(timeout, TURN_WAIT_SECONDS)
        if len(cases) > 1 or mixed:
            state_dir = batch / "wake-state"
            state_dir.mkdir()
            monitor_type = DialogueMonitor if mixed or getattr(args, "recover_ready_timeout", False) else WakeMonitor
            monitor_context = monitor_type(connected_adb(args), state_dir)
        with voiceprint as activate, monitor_context as monitor:
            previous_start = None
            from echo_eval.runner.voice_state import can_request_new_admission
            allowed = ("已就绪", "未观察到新会话", "仅可请求新会话")

            def check_admission(events, previous, proof):
                if getattr(args, "wake_mode", "auto") == "adb" and can_request_new_admission(events,previous,proof):
                    return dict(proof,status="仅可请求新会话",recovery="fresh_adb_admission")
                if getattr(args, "recover_ready_timeout", False) and getattr(args, "wake_mode", "auto") == "adb":
                    return probe_handover(monitor, events, previous, proof)
                return proof

            def before_wake():
                nonlocal previous_start
                require_admission = False
                try:
                    end = monitor.mark()
                except (OSError, RuntimeError) as exc:
                    if records and "wake_handover" in records[-1]:
                        records[-1]["wake_handover"]["status"] = "就绪复核失败"
                    raise WakeBoundaryError(f"无法复核设备状态，未播放唤醒词：{exc}") from exc
                if records and records[-1]["outcome"] != "pid_changed":
                    previous = records[-1]
                    events = monitor.items[previous_start:end]
                    handover = previous["wake_handover"]
                    if handover.get("process_replaced"):
                        previous_start = end
                        return
                    if "recovery_index" in handover:
                        proof = restart_proof(monitor.items[handover["recovery_index"]:end], handover["device_pid"])
                    else:
                        proof = readiness(events, previous.get("wake_event"))
                    proof = check_admission(events,previous,proof)
                    handover.update(proof)
                    close = previous.get("session_close")
                    require_admission = bool(handover.get("recovery") or (close and not close["ok"])
                                             or previous.get("outcome") == "capture_error")
                    if proof["status"] not in allowed:
                        raise WakeBoundaryError("开播前未确认设备仍可唤醒：" + proof["status"])
                    # A late admission in the previous window belongs to that stimulus.
                    for event in events:
                        if event["event"] in ("WAKE_DETECTED", "WAKE_ACCEPTED"):
                            key = CaseTimingStream.detected_key(event)
                            if key is not None:
                                seen_wakes.add(key)
                        if event["event"] == "WAKE_ACCEPTED" and wake_identity(event) is not None:
                            seen_wakes.add(wake_identity(event))
                previous_start = end
                return require_admission

            for i, case in enumerate(cases, 1):
                progress.wait_if_paused()
                # A replaced process cannot emit the old session's finish signals.
                # The next case preflights the new service and requires a fresh wake.
                if records and records[-1]["outcome"] != "pid_changed":
                    previous = records[-1]
                    label = f"上一条录音已结束，等待 S50 恢复待唤醒（上限 {timeout} 秒）"
                    progress.set_batch_phase(phase="waiting_ready", phase_label=label)
                    print(label, flush=True)
                    wait_start = time.monotonic()
                    proof = wait_case_handover(monitor, previous_start, previous, timeout,
                        allow_probe=getattr(args, "recover_ready_timeout", False) and getattr(args, "wake_mode", "auto") == "adb")
                    old_pid = (previous.get("wake_event") or {}).get("device_pid")
                    if proof["status"] not in allowed and old_pid and str(old_pid) not in assistant_pids(monitor.adb):
                        proof = dict(status="已就绪", process_replaced=True, device_pid=old_pid)
                        print("原语音助手进程已退出，下一用例重新检查服务并唤醒", flush=True)
                    if (getattr(args, "recover_ready_timeout", False) and previous.get("wake_event")
                            and proof["status"] in ("未见完整就绪信号", "未关联到上一轮")):
                        proof = check_admission(monitor.items[previous_start:], previous, proof)
                        if proof["status"] == "未见完整就绪信号":
                            proof = recover_handover(monitor, previous_start, previous)
                            if proof["status"] == "未确认重启就绪":
                                proof = check_admission(monitor.items[previous_start:], previous, proof)
                    previous["wake_handover"] = dict(proof, waited_seconds=round(time.monotonic() - wait_start, 2))
                    print("下一条唤醒前状态：" + proof["status"], flush=True)
                    if proof["status"] in allowed and proof.get("recovery"):
                        basis = {"idle_probe": "同一进程已恢复监听且媒体空闲，须验证全新 ADB 会话",
                                 "fresh_adb_admission": "旧轮已结束且不可复用，须验证全新 ADB 会话",
                                 "inactive_listening": "原会话 INACTIVE → LISTENING",
                                 "listening_reusable": "ROUND_FINISHED → LISTENING → 同代 INACTIVE 且可复用"}
                        print("收尾恢复依据：" + basis.get(proof["recovery"], "服务 STARTING → LISTEN_READY → LISTENING"), flush=True)
                    if proof["status"] not in allowed:
                        stopped = "未确认上一轮已退出并恢复待唤醒：" + proof["status"]
                        break
                if activate and activate(case):
                    if records and records[-1].get("wake_handover"):
                        records[-1]["wake_handover"].update(process_replaced=True, voiceprint_group_changed=True)
                    progress.wait_if_paused()
                # Waiting for a previous session or a pause can outlast a settings change.
                check_input_effects(audio_checks, case.case_id, auto_disable=auto_disable_mic)
                print(f"[{i}/{len(cases)}] {case.case_id}  {case.rounds[0].input_text}", flush=True)
                video = nullcontext()
                if getattr(args, "case_video", False):
                    from echo_eval.runner.case_video import record_case
                    video = record_case(args, batch / str(i))
                with video:
                    if len(case.rounds) > 1:
                        result = capture_multi(args, case, i, batch / str(i), seen_wakes, monitor, before_wake,
                                               on_checkpoint=save_checkpoint)
                    else:
                        result = capture_case(args, case, i, batch / str(i), seen_wakes, monitor is not None,
                                              before_wake if monitor is not None else None,
                                              wait_after_missing_asr=monitor is None)
                if result["outcome"] == "boundary_unconfirmed":
                    stopped = result.get("error") or result.get("note") or "未确认用例开始边界"
                    break
                records[i - 1:i] = [result]
                # Recover a turn-local capture failure only after the question actually ran.
                # Setup failures, a broken log stream or a changed session must still stop.
                recover_capture = (result["outcome"] == "capture_error" and i < len(cases)
                                   and monitor is not None and previous_start is not None
                                   and getattr(args, "recover_ready_timeout", False) and result.get("wake_event")
                                   and (result.get("rounds") or [result])[-1].get("question_playback_completed"))
                if recover_capture and not result.get("session_close"):
                    wake = result.get("wake_event") or {}
                    tail = admitted_tail(monitor.items[previous_start:monitor.mark()], wake)
                    if tail is not None:
                        result["session_close"] = close_session(monitor.adb, wake["device_pid"], tail, wake)
                # For a missed utterance, the batch monitor handles readiness after recording.
                stopped = stop_reason(result, monitors_readiness=monitor is not None)
                if recover_capture and (result.get("session_close") or {}).get("ok"):
                    print("保留采集失败结果，下一条须重新确认就绪和新会话", flush=True)
                    stopped = ""
                pid_timeout = result["outcome"] == "pid_timeout"
                if (monitor is not None and i < len(cases) and result.get("session_close")
                        and not result["session_close"]["ok"] and result.get("wake_event")
                        and result["outcome"] not in ("capture_error", "interrupted")):
                    print("收尾未确认，下一用例须通过设备就绪复核", flush=True)
                    stopped = ""
                if (stopped and not result.get("session_close") and monitor is not None and getattr(args, "recover_ready_timeout", False)
                        and result.get("wake_event") and result["outcome"] in ("reply_unconfirmed", "playback_end_unconfirmed")):
                    # Keep the failed result; the monitored handover gates the next stimulus.
                    stopped = ""
                save_summary(batch, cases, records, stopped, audio_checks=audio_checks)
                passed = result["outcome"] == "reply_output_logged"
                status = "passed" if passed else "failed"
                progress.update_case(index=i, case_id=case.case_id, name=case.rounds[0].input_text,
                                     status=status, device_status="done", judge_status=status,
                                     device_label="采集结束", judge_label="已记录用例结果", run_dir=str(batch / str(i)))
                if quality:
                    quality.checkpoint(i)
                if stopped:
                    break
    except AudioEnhancementsEnabled as exc:
        audio_blocked = True
        stopped = str(exc)
        report_audio_block(stopped)
    except PidQueryTimeout as exc:
        pid_timeout = True
        stopped = f"用例 {case.case_id} 开始前：{exc}"
    except KeyboardInterrupt:
        stopped = "操作员中止批次"
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        stopped = "无法继续语音批次：" + str(exc)
    finally:
        try:
            if stopped and records and records[-1]["outcome"] == "in_progress":
                partial = records[-1]
                outcome = "interrupted" if stopped == "操作员中止批次" else "capture_error"
                partial.update(outcome=outcome, error=stopped, note=stopped)
                write_json(batch / str(len(records)) / "voice.json", partial)
        finally:
            if quality:
                quality.checkpoint(len(records), closed=True)
    if vp_report:
        write_json(batch / "voiceprint.json", vp_report)
    if (stopped and getattr(args, "voiceprint_dir", None)
            and (vp_report.get("switch_pending") or vp_report.get("registration_pending")
                 or not vp_report.get("restored"))):
        save_summary(batch, cases, records, stopped, audio_checks=audio_checks)
        write_results_csv(batch, cases, records, stopped)
        progress.set_batch_phase(phase="finished", phase_label=stopped)
        print(f"run: FAIL\n{stopped}", flush=True)
        return 2
    if pid_timeout:
        progress.set_batch_phase(phase="pid_timeout", phase_label=stopped)
    if quality and getattr(args, "wait_for_quality", False):
        if not pid_timeout and not audio_blocked:
            progress.set_batch_phase(phase="judging", phase_label="采集结束，等待剩余主对话评分")
        code = quality.wait()
        report = quality.out / "summary.json"
        if code not in (0, 1) or not report.is_file() or json.loads(report.read_bytes()).get("state") != "completed":
            raise RuntimeError(f"主对话评分未完成，请检查 {quality.out / 'worker.log'}")
    if audio_blocked:
        return 2
    if stopped:
        print(f"批次停止：{stopped}；未执行 {len(cases)-len(records)} 条", flush=True)
        save_summary(batch, cases, records, stopped, audio_checks=audio_checks)
        if not pid_timeout:
            progress.set_batch_phase(phase="finished", phase_label=stopped)
    else:
        progress.finish_batch()
    write_results_csv(batch, cases, records, stopped)
    print(f"批次结果表：{batch / 'batch_results.csv'}", flush=True)
    print(f"summary_path: {batch / 'summary.json'}", flush=True)
    return int(bool(stopped) or any(r["outcome"] != "reply_output_logged" for r in records))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--excel", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case-id")
    parser.add_argument("--config")
    parser.add_argument("--quality-model-config", type=Path, help="后台语音指标评测使用的 model.yaml")
    parser.add_argument("--no-quality", action="store_true", help="仅采集，之后可独立启动指标评测")
    parser.add_argument("--case-video", action="store_true", help="每个用例额外录制带现场声音的回看视频")
    parser.add_argument("--auto-disable-mic-effects", action="store_true",
                        help="批次及每例开始前自动关闭默认麦克风的 Windows 音频增强，结束后保持关闭")
    parser.add_argument("--serial")
    parser.add_argument("--adb")
    parser.add_argument("--wake", type=Path)
    parser.add_argument("--audio-dir", type=Path)
    parser.add_argument("--voiceprint-grouping", choices=("auto", "balanced", "three-first"), default="auto")
    parser.add_argument("--voiceprint-dir", type=Path, help="批测前按说话人注册声纹，指定专用 WAV 目录")
    parser.add_argument("--wake-timeout", type=int, default=10)
    parser.add_argument("--observe", type=int, default=35)
    parser.add_argument("--playback-timeout", type=int, default=180)
    parser.add_argument("--ready-timeout", type=int, default=210)
    parser.add_argument("--recover-ready-timeout", action="store_true", help="独立用例间等待超时后尝试重启唤醒服务一次")
    args = parser.parse_args()
    if min(args.observe, args.wake_timeout, args.playback_timeout, args.ready_timeout) <= 0:
        parser.error("观察时间须大于零")
    try:
        import os
        from echo_eval.judge.model_config import find_model_config_path
        from echo_eval.runner.pc2_local import voice_serial_lock
        if not args.quality_model_config:
            args.quality_model_config = find_model_config_path()
        kit = os.environ.get("ECHO_EVAL_LOCAL_VOICE_KIT")
        if kit:
            from echo_eval.runner.pc2_local import local_voice_device
            with local_voice_device(kit, args):
                with voice_serial_lock(args.serial):
                    return run(args)
        if not args.serial:
            config = load_config(args.config)
            args.serial = config.adb.resolved_serial
            args.adb = args.adb or config.adb.adb_path
        args.recover_ready_timeout = True
        with voice_serial_lock(args.serial):
            return run(args)
    except (OSError, ValueError, RuntimeError, AdbError) as exc:
        print(f"主对话任务失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
