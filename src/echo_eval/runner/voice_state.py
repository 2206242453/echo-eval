"""Correlate S50 wake-service readiness with an admitted voice round."""
from __future__ import annotations

import re
import time

from echo_eval.runner.voice_capture import TimingStream, timing_event, wake_identity

HEADER = re.compile(r"^(\d\d-\d\d\s+[\d:.]+)\s+(\d+)\s+\d+\s+[A-Z]\s+(\w+)\s*:\s*(.*)$")
WAKE_REQUEST = re.compile(r"WAKE_REQUESTED attempt=(\d+) source=VOICE\b")
FINISHED = re.compile(r"ROUND_FINISHED attempt=(\d+) stopped=true\b")
SERVICE = re.compile(r"SERVICE_STATE state=(\w+)")


def state_event(line):
    header = HEADER.match(line)
    if not header:
        return None
    clock, pid, tag, msg = header.groups()
    if tag != "VoiceWake":
        event = timing_event(line)
        if event and event["event"] in ("WAKE_DETECTED", "WAKE_REQUESTED", "WAKE_ACCEPTED", "INTERRUPT_STOPPED"):
            return dict(event, device_pid=int(pid))
        return None
    row = dict(log_time=clock, device_pid=int(pid))
    for pattern, name in ((WAKE_REQUEST, "wake_attempt"), (FINISHED, "round_finished")):
        match = pattern.match(msg)
        if match:
            return dict(row, event=name, attempt=int(match[1]))
    state = SERVICE.match(msg)
    if state:
        return dict(row, event="service_state", state=state[1])
    if msg.strip() == "LISTEN_READY":
        return dict(row, event="listen_ready")
    return None


def readiness(events, wake):
    """Accept normal completion or an inactive snapshot followed by fresh listening."""
    if wake and wake.get("event") == "WAKE_DETECTED":
        # No new admission is expected in an already-listening session. Anchor the
        # boundary to this detection and require its subsequent finish/ready cycle.
        key = CaseTimingStream.detected_key(wake)
        pos = next((i for i, e in enumerate(events) if e["event"] == "WAKE_DETECTED"
                    and CaseTimingStream.detected_key(e) == key), None)
        if pos is None:
            return dict(status="未关联到上一轮", attempt=None)
        events = events[pos:]
        if any(e["event"] == "WAKE_DETECTED" and CaseTimingStream.detected_key(e) != key for e in events):
            return dict(status="已检测到其他唤醒", attempt=None)
        if any(e["event"] == "WAKE_ACCEPTED" and (wake.get("wake_sequence") is None or e.get("wake_sequence") != wake["wake_sequence"]) for e in events):
            return dict(status="已进入其他轮次", attempt=None)
        events = [e for e in events if e["event"] != "WAKE_ACCEPTED"]
        wake = None
    if wake is None:
        # A previously timed-out wake may have been admitted between captures.
        wake = next((e for e in events if e["event"] == "WAKE_ACCEPTED"), None)
    identity = wake_identity(wake or {})
    attempt = pid = None
    bound = False
    listening_after_finish = None
    reusable_after_finish = None
    proof = dict(status="未关联到上一轮" if wake else "未观察到新会话", attempt=None)
    for e in events:
        if "device_pid" not in e:
            continue
        name = e["event"]
        if wake is None:
            # A genuinely missed wake can continue. Activity without admission must
            # first finish and return to listening on the same process.
            if bound and pid != e["device_pid"]:
                return dict(proof, status="进程已切换")
            if name in ("WAKE_DETECTED", "wake_attempt") or (not bound and (
                    name in ("round_finished", "INTERRUPT_STOPPED") or
                    name == "service_state" and e["state"] != "LISTENING")):
                bound = True
                pid = e["device_pid"]
                if name == "wake_attempt":
                    attempt = e["attempt"]
                proof = dict(status="未见完整就绪信号", attempt=attempt, device_pid=pid)
        elif name == "wake_attempt":
            if bound:
                return dict(proof, status="已进入其他轮次")
            attempt, pid = e["attempt"], e["device_pid"]
        if name == "WAKE_ACCEPTED":
            if identity is not None and wake_identity(e) == identity and e["device_pid"] == pid and attempt is not None:
                bound = True
                proof.update(status="未见完整就绪信号", attempt=attempt, device_pid=pid)
            elif bound:
                return dict(proof, status="已进入其他轮次")
            else:
                attempt = None
        if not bound:
            continue
        if e["device_pid"] != pid:
            return dict(proof, status="进程已切换")
        if wake and name in ("WAKE_DETECTED", "WAKE_REQUESTED") and (
                proof.get("finished_at") or proof.get("inactive_at")):
            return dict(proof, status="已检测到其他唤醒")
        if name == "interaction" and wake:
            fields = e.get("fields") or {}
            # v84 can publish LISTENING before the final reusable snapshot.
            # Only the matching attempt's finish can anchor this reverse order.
            inactive = (fields.get("stage") == "interaction" and fields.get("lifecycle") == "INACTIVE"
                        and wake.get("generation") is not None
                        and str(fields.get("generation")) == str(wake["generation"])
                        and fields.get("admitted") != "true" and fields.get("playback", "IDLE") == "IDLE")
            if not inactive:
                listening_after_finish = None
            reusable_after_finish = (e["log_time"] if inactive and proof.get("finished_at")
                                     and fields.get("reusable") == "true" and fields.get("mic") == "READY"
                                     and fields.get("admitted") == "false" and fields.get("playback") == "IDLE"
                                     else None)
            # Bind the fallback to the admitted generation, never an old idle snapshot.
            if (inactive and fields.get("reusable") != "false"
                    and (proof.get("recovery") != "listening_reusable" or reusable_after_finish)):
                proof["inactive_at"] = e["log_time"]
                if listening_after_finish and reusable_after_finish and not proof.get("listen_ready_at"):
                    proof.update(status="已就绪", listening_at=listening_after_finish, recovery="listening_reusable")
            else:
                proof.pop("inactive_at", None)
                if proof.get("recovery") in ("inactive_listening", "listening_reusable"):
                    proof.pop("recovery")
                    proof.pop("listening_at", None)
                    proof["status"] = "未见完整就绪信号"
        elif name == "round_finished" and (e["attempt"] == attempt or (not wake and attempt is None)):
            listening_after_finish = None
            reusable_after_finish = None
            proof["finished_at"] = e["log_time"]
            proof["attempt"] = e["attempt"]
        elif name == "listen_ready" and proof.get("finished_at"):
            proof["listen_ready_at"] = e["log_time"]
        elif name == "service_state":
            listening_after_finish = e["log_time"] if e["state"] == "LISTENING" and proof.get("finished_at") else None
            if e["state"] == "LISTENING" and proof.get("listen_ready_at"):
                proof.update(status="已就绪", listening_at=e["log_time"])
            elif e["state"] == "LISTENING" and proof.get("inactive_at"):
                proof.update(status="已就绪", listening_at=e["log_time"], recovery="inactive_listening")
            elif e["state"] != "LISTENING":
                proof.pop("inactive_at", None)
                proof.pop("recovery", None)
                proof.update(status="未见完整就绪信号")
                proof.pop("listen_ready_at", None)
                proof.pop("listening_at", None)
                if e["state"] != "STARTING":
                    reusable_after_finish = None
                    proof.pop("finished_at", None)
                elif reusable_after_finish:
                    # STARTING is also emitted while re-arming the same foreground service.
                    proof["inactive_at"] = reusable_after_finish
    return proof


class WakeMonitor(TimingStream):
    tags = ("VoiceWake:V", *TimingStream.tags)
    parse_event = staticmethod(state_event)

    def wait_ready(self, start, wake, timeout):
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                self.check_live()
                proof = readiness(self.items[start:], wake)
                remaining = deadline - time.monotonic()
                if proof["status"] in ("已就绪", "未观察到新会话", "已进入其他轮次", "已检测到其他唤醒", "进程已切换") or remaining <= 0:
                    return proof
                self.condition.wait(remaining)


class CaseTimingStream(WakeMonitor):
    """Keep the case's ASR and TTS events as well as its wake lifecycle."""

    @staticmethod
    def detected_key(event):
        stamp = event.get("wake_sequence")
        if stamp is None:
            stamp = event.get("time") or event.get("time_ns")
        return ("detection", event.get("device_pid"), stamp) if stamp is not None else None

    def wait_voice_wake(self, start, timeout, seen, pid, listening):
        deadline = time.monotonic() + timeout
        while True:
            with self.condition:
                self.check_live()
                rows = self.items[start:]
                detection = next((e for e in reversed(rows) if e.get("device_pid") == pid
                                  and (e["event"] in ("WAKE_DETECTED", "WAKE_ACCEPTED", "round_finished", "wake_attempt", "WAKE_REQUESTED")
                                       or e["event"] == "service_state" and e.get("state") in ("STOPPING", "STOPPED", "STARTING"))), None)
                if detection and detection["event"] == "WAKE_ACCEPTED" and wake_identity(detection) not in seen:
                    return detection
                cursor = len(self.items)
            if detection and detection["event"] == "WAKE_DETECTED":
                key = self.detected_key(detection)
                if key and key not in seen:
                    context = listening(self.adb, pid)
                    with self.condition:
                        self.check_live()
                        if any(e["event"] in ("WAKE_DETECTED", "WAKE_ACCEPTED", "round_finished", "wake_attempt", "service_state")
                               for e in self.items[cursor:]):
                            if time.monotonic() >= deadline:
                                return next((e for e in reversed(self.items[cursor:]) if e["event"] == "WAKE_ACCEPTED"
                                             and e.get("device_pid") == pid and wake_identity(e) not in seen), None)
                            continue
                        if context and (detection.get("generation") is None
                                        or detection["generation"] == context.get("generation")):
                            return dict(detection, **context)
            with self.condition:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                if len(self.items) == cursor:
                    self.condition.wait(min(0.5, left))

    @staticmethod
    def parse_event(line):
        return state_event(line) or timing_event(line)
