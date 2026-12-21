"""Recovery at a case boundary must not admit audio into an old conversation."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from echo_eval.runner import dialogue_voice as runner
from echo_eval.runner.voice_followup import DialogueMonitor
from echo_eval.runner.voice_state import readiness

PID = 7488
WAKE = dict(event="WAKE_ACCEPTED", device_pid=PID, generation=3, request_id="previous")
BOUND = [dict(event="wake_attempt", device_pid=PID, attempt=5), WAKE]


def service(state):
    return dict(device_pid=PID, log_time="17:43:38.721", event="service_state", state=state)


def interaction(**changes):
    fields = dict(stage="interaction", generation="3", lifecycle="INACTIVE",
                  admitted="false", playback="IDLE", reusable="true")
    fields.update(changes)
    return dict(device_pid=PID, log_time="17:43:38.700", event="interaction", fields=fields)


READY = dict(event="listen_ready", device_pid=PID, log_time="17:44:07.965")
LISTENING = service("LISTENING")
RESTART = [service("STARTING"), READY, LISTENING]


def test_natural_recovery_requires_new_listening_after_inactive():
    events = BOUND + [service("FAULTED"), interaction()]
    assert readiness(events, WAKE)["status"] != "已就绪"
    assert readiness(BOUND + [LISTENING, interaction()], WAKE)["status"] != "已就绪"
    proof = readiness(events + [LISTENING], WAKE)
    assert proof["status"] == "已就绪" and proof["recovery"] == "inactive_listening"
    normal = BOUND + [dict(event="round_finished", device_pid=PID, attempt=5, log_time="t"), READY, LISTENING]
    assert readiness(normal, WAKE)["status"] == "已就绪"


@pytest.mark.parametrize("bad", [
    interaction(generation="2"), interaction(admitted="true"), interaction(reusable="false"),
    interaction(playback="PLAYING"), interaction(lifecycle="ACTIVE"), interaction(stage="stop_requested"),
    dict(interaction(), device_pid=9), service("FAULTED"), dict(WAKE, request_id="new"),
    dict(event="WAKE_DETECTED", device_pid=PID),
])
def test_stale_or_invalid_recovery_does_not_release(bad):
    assert readiness(BOUND + [bad, LISTENING], WAKE)["status"] != "已就绪"
    assert readiness(BOUND + [interaction(), LISTENING, bad], WAKE)["status"] != "已就绪"


@pytest.mark.parametrize("prefix", [[], [service("STOPPED")], [service("STOPPING"), service("FAULTED")]])
def test_restart_proof_allows_missing_stopped(prefix):
    assert runner.restart_proof(prefix + RESTART, PID)["status"] == "已就绪"


@pytest.mark.parametrize("rows", [
    [READY, LISTENING], [service("STARTING"), LISTENING], RESTART[:-1],
    RESTART + [service("FAULTED")], RESTART + [dict(WAKE, request_id="other")],
    RESTART + [interaction(lifecycle="ACTIVE")], RESTART + [dict(READY, device_pid=99)],
    [service("STARTING"), READY, service("FAULTED"), LISTENING],
])
def test_restart_requires_complete_and_current_evidence(rows):
    assert runner.restart_proof(rows, PID)["status"] != "已就绪"


def test_timeout_waits_for_the_new_service_instead_of_aborting(monkeypatch, tmp_path):
    monitor = DialogueMonitor(Mock(), tmp_path)
    monitor.items = BOUND + [service("FAULTED")]
    monitor.mark = lambda: len(monitor.items)
    monitor.check_live = Mock()
    monkeypatch.setattr(runner, "wake_service_pid", lambda adb: PID)
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 9, 10, 11])))
    def start(adb):
        monitor.items.extend([service("STOPPING"), service("FAULTED"), *RESTART])
        return dict(pid=PID)
    monkeypatch.setattr(runner, "ensure_wake_service", start)
    proof = runner.recover_handover(monitor, 0, dict(wake_event=WAKE))
    assert proof["status"] == "已就绪"
    assert runner.restart_proof(monitor.items[proof["recovery_index"]:], PID)["status"] == "已就绪"


def test_recovery_never_treats_detection_in_previous_session_as_admission(monkeypatch, tmp_path):
    from echo_eval.runner.voice_state import CaseTimingStream
    stream = CaseTimingStream(Mock(), tmp_path)
    stream.check_live = Mock()
    stream.items = [dict(event="WAKE_DETECTED", device_pid=PID, generation=3, wake_sequence=5)]
    monkeypatch.setattr(runner, "active_listening_context", lambda *_: dict(generation=3))
    def confirm():
        return runner.confirm_dialogue_wake(stream, 0, 0, {("request", "previous")}, PID,
                                            {}, Mock(), False, require_admission=True)
    assert confirm() is None
    stream.items.append(WAKE)
    assert confirm() is None
    stream.items.append(dict(WAKE, request_id="fresh", generation=4))
    assert confirm()["request_id"] == "fresh"


def test_batch_keeps_failed_case_and_advances_after_natural_recovery(monkeypatch, tmp_path):
    from contextlib import nullcontext
    import json

    dataset = tmp_path/"input.csv"
    dataset.write_text("stub", encoding="utf8")
    args = SimpleNamespace(output=tmp_path, excel=dataset, no_quality=True, recover_ready_timeout=True)
    row = SimpleNamespace(input_text="问题", turn=1, metadata={})
    cases = [SimpleNamespace(case_id=i, rounds=[row]) for i in ("2", "3")]
    monitor = DialogueMonitor(Mock(), tmp_path)
    monitor.mark = lambda: len(monitor.items)
    monitor.check_live = Mock()
    monkeypatch.setattr(runner, "load_batch", lambda _: cases)
    monkeypatch.setattr(runner, "check_input_effects", Mock())
    monkeypatch.setattr(runner, "progress", Mock())
    monkeypatch.setattr(runner, "connected_adb", Mock())
    monkeypatch.setattr(runner, "DialogueMonitor", lambda *_: nullcontext(monitor))
    monkeypatch.setattr(runner, "recover_handover", Mock(side_effect=AssertionError("unnecessary restart")))

    def capture(args, case, index, directory, seen, strict, before_wake, **kw):
        fresh = before_wake()
        if index == 1:
            assert not fresh
            monitor.items.extend(BOUND + [service("FAULTED"), interaction(), LISTENING])
            return dict(outcome="reply_unconfirmed", wake_event=WAKE, question_playback_completed=True,
                        session_close={"ok": False, "status": "close 未确认"})
        assert fresh and ("request", "previous") in seen
        return dict(outcome="reply_output_logged", question_playback_completed=True)

    monkeypatch.setattr(runner, "capture_case", capture)
    runner.run(args)
    summary = json.loads(next(tmp_path.glob("voice-*/summary.json")).read_bytes())
    assert summary["executed"] == 2 and not summary["stop_reason"]
    assert summary["failed"] == summary["passed"] == 1
    assert summary["results"][0]["wake_handover"]["recovery"] == "inactive_listening"


def test_v84_listening_precedes_last_inactive_snapshot_only_after_matching_finish():
    finish = dict(event="round_finished", device_pid=PID, attempt=5, log_time="t")
    reusable = interaction(mic="READY")
    before = BOUND + [finish, service("STARTING"), LISTENING, interaction(reusable="false")]
    assert readiness(before, WAKE)["status"] != "已就绪"
    assert readiness(before + [reusable], WAKE)["recovery"] == "listening_reusable"
    assert readiness(BOUND + [finish, reusable, service("STARTING"), LISTENING], WAKE)["status"] == "已就绪"
    assert readiness(BOUND + [finish, reusable, service("STOPPING"), service("STARTING"), LISTENING], WAKE)["status"] != "已就绪"
    for wrong in [dict(finish, attempt=6), dict(finish, device_pid=9)]:
        assert readiness(BOUND + [wrong, LISTENING, reusable], WAKE)["status"] != "已就绪"
    for invalid in [service("FAULTED"), interaction(generation="2"), interaction(lifecycle="ACTIVE"),
                    dict(WAKE, request_id="new"), dict(WAKE, event="WAKE_DETECTED")]:
        assert readiness(before + [invalid, reusable], WAKE)["status"] != "已就绪"
        assert readiness(before + [reusable, invalid], WAKE)["status"] != "已就绪"
    for incomplete in [interaction(), interaction(mic="READY", reusable="false"), interaction(mic="BUSY")]:
        assert readiness(before + [incomplete], WAKE)["status"] != "已就绪"


@pytest.mark.parametrize("source", ["VOICE", "REMOTE"])
def test_attempt_parser_pairs_both_wake_sources(source):
    from echo_eval.runner.voice_state import state_event
    prefix = f"12-21 10:13:37.600  {PID}  6157 I VoiceWake: "
    requested = state_event(prefix + "WAKE_REQUESTED attempt=5 source=" + source)
    done = state_event(prefix + "ROUND_FINISHED attempt=5 stopped=true elapsedMs=37000")
    assert readiness([requested, WAKE, done, READY, LISTENING], WAKE)["status"] == "已就绪"
    assert state_event(prefix + "WAKE_REQUESTED attempt=5 source=REMOTE_OTHER") is None
    assert readiness([requested, WAKE, dict(done, attempt=6), READY, LISTENING], WAKE)["status"] != "已就绪"


def closed_remote():
    return dict(wake_mode="adb", adb_wake=dict(ok=True), wake_event=dict(WAKE, wake_source="REMOTE"),
                session_close=dict(ok=True, receipt=dict(outcome="CLOSED", pid=str(PID),
                    remoteClosed="true", stopSuccess="true", listening="true", activeMedia="false")))


def probe_monitor(tmp_path, **changes):
    monitor = DialogueMonitor(Mock(), tmp_path)
    monitor.items = [WAKE]
    monitor.mark = lambda: len(monitor.items)
    monitor.check_live = Mock()
    fields = dict(pid=str(PID), outcome="PROBED", listening="true", activeMedia="false",
                  connected="true", runtimeAvailable="true", backgroundEnabled="true")
    fields.update(changes)
    text = "".join(f"INSTRUMENTATION_RESULT: {k}={v}\n" for k, v in fields.items())
    monitor.adb.shell.return_value = SimpleNamespace(returncode=0, stdout=text + "INSTRUMENTATION_CODE: -1\n")
    return monitor


@pytest.mark.parametrize("change", [
    dict(activeMedia="true"), dict(pid="123"), dict(listening="false"), dict(connected="false"),
    dict(backgroundEnabled="false"), dict(runtimeAvailable="false"), dict(outcome="FAILED"),
])
def test_unbound_remote_rejects_unready_or_foreign_probe(tmp_path, change):
    monitor = probe_monitor(tmp_path, **change)
    old = closed_remote()
    proof = readiness(monitor.items, WAKE)
    assert runner.probe_handover(monitor, monitor.items, old, proof) == proof


@pytest.mark.parametrize("bad", [dict(WAKE, request_id="next"), service("STARTING"),
                                  interaction(admitted="true"), dict(event="wake_attempt", device_pid=PID)])
def test_no_new_question_if_activity_during_probe(tmp_path, bad):
    monitor = probe_monitor(tmp_path)
    def mark():
        monitor.items.append(bad)
        return len(monitor.items)
    monitor.mark = mark
    result = runner.probe_handover(monitor, monitor.items[:], closed_remote(), readiness([WAKE], WAKE))
    assert result["status"] == "恢复期间设备或会话已变化"


def test_missing_attempt_requires_close_for_same_pid(tmp_path):
    monitor = probe_monitor(tmp_path)
    old = closed_remote()
    proof = readiness(monitor.items, WAKE)
    assert proof["status"] == "未关联到上一轮"
    for key, value in (("remoteClosed", "false"), ("pid", "123"), ("activeMedia", "true")):
        previous = closed_remote()
        previous["session_close"]["receipt"][key] = value
        assert runner.probe_handover(monitor, monitor.items, previous, proof) == proof
    for events in [[], [WAKE, dict(WAKE, request_id="new")], [WAKE, interaction(generation="9")]]:
        assert runner.probe_handover(monitor, events, old, proof) == proof
    monitor.adb.shell.assert_not_called()
    result = runner.probe_handover(monitor, monitor.items, old, proof)
    assert result["status"] == "仅可请求新会话" and result["recovery"] == "idle_probe"


@pytest.mark.parametrize("error", ["playback_end_unconfirmed", "capture_error"])
def test_failed_case_recovers_with_missing_attempt_and_requires_fresh_wake(tmp_path, monkeypatch, error):
    import json
    from contextlib import nullcontext

    monitor = probe_monitor(tmp_path)
    monitor.items.clear()
    monitor.wait_ready = Mock(return_value=dict(status="未关联到上一轮", attempt=None))
    source = tmp_path / "cases.csv"
    source.write_text("stub")
    args = SimpleNamespace(output=tmp_path, excel=source, wake_mode="adb", ready_timeout=210,
                           no_quality=True, recover_ready_timeout=True)
    row = SimpleNamespace(input_text="问句", turn=1, metadata={})
    cases = [SimpleNamespace(case_id=str(i), rounds=[row]) for i in (1, 2)]
    monkeypatch.setattr(runner, "load_batch", lambda _: cases)
    monkeypatch.setattr(runner, "check_input_effects", Mock())
    monkeypatch.setattr(runner, "progress", Mock())
    monkeypatch.setattr(runner, "connected_adb", Mock())
    monkeypatch.setattr(runner, "assistant_pids", lambda _: [str(PID)])
    monkeypatch.setattr(runner, "DialogueMonitor", lambda *_: nullcontext(monitor))
    monkeypatch.setattr(runner, "close_session", Mock(return_value=closed_remote()["session_close"]))

    def capture(args, case, index, directory, seen, strict, before_wake, **kw):
        require_new = before_wake()
        if index == 1:
            assert not require_new
            monitor.items.append(WAKE)
            result = closed_remote()
            if error == "capture_error":
                del result["session_close"]
            return dict(result, outcome=error, question_playback_completed=True)
        assert require_new and ("request", "previous") in seen
        return dict(outcome="reply_output_logged", question_playback_completed=True)

    monkeypatch.setattr(runner, "capture_case", capture)
    assert runner.run(args) == 1
    summary = json.loads(next(tmp_path.glob("voice-*/summary.json")).read_bytes())
    assert summary["executed"] == 2 and not summary["stop_reason"]
    assert summary["failed"] == summary["passed"] == 1
    assert summary["results"][0]["wake_handover"]["recovery"] == "idle_probe"
    assert summary["results"][0]["wake_handover"]["early_probe"]
    assert monitor.wait_ready.call_args.args[-1] == 2
    assert runner.close_session.call_count == int(error == "capture_error")


def test_failed_restart_can_use_fresh_probe_but_only_with_admission(tmp_path):
    monitor = probe_monitor(tmp_path)
    previous = closed_remote()
    previous["session_close"] = dict(ok=False)
    proof = runner.restart_proof([], PID)
    assert proof["status"] == "未确认重启就绪"
    assert runner.probe_handover(monitor, [], previous, proof) == proof
    monitor.adb.shell.assert_not_called()
    recovered = runner.probe_handover(monitor, monitor.items, previous, proof)
    assert recovered["status"] == "仅可请求新会话"
    monitor.adb.shell.return_value.stdout = monitor.adb.shell.return_value.stdout.replace(
        "INSTRUMENTATION_CODE: -1", "INSTRUMENTATION_CODE: 0")
    assert runner.probe_handover(monitor, monitor.items, previous, proof) == proof


def test_fast_probe_busy_consumes_natural_wait_budget(tmp_path, monkeypatch):
    monitor = probe_monitor(tmp_path, activeMedia="true")
    monitor.wait_ready = Mock(side_effect=[readiness([WAKE], WAKE), dict(status="已就绪")])
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=Mock(side_effect=[10., 14.])))
    result = runner.wait_case_handover(monitor, 0, closed_remote(), 20, allow_probe=True)
    assert result == dict(status="已就绪")
    assert [call.args[-1] for call in monitor.wait_ready.call_args_list] == [2, 16]
    assert monitor.adb.shell.call_args.kwargs["timeout"] == 3


def test_no_early_probe_without_idle_receipt(tmp_path):
    monitor = probe_monitor(tmp_path)
    monitor.wait_ready = Mock(return_value=dict(status="未关联到上一轮"))
    previous = closed_remote()
    previous["session_close"]["receipt"]["activeMedia"] = "true"
    result = runner.wait_case_handover(monitor, 0, previous, 20, allow_probe=True)
    assert result["status"] == "未关联到上一轮"
    monitor.wait_ready.assert_called_once_with(0, previous["wake_event"], 20)
    monitor.adb.shell.assert_not_called()
