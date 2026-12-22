import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from urllib.parse import quote

import pytest

from echo_eval.device.adb import AdbError
from echo_eval.device.secperf import summarize_secperf
from echo_eval.runner.run_export import HEADERS, SDK_RESPONSE_HEADER, WSS_HEADER, _step_control_metrics
from echo_eval.runner.secperf_asr import apply_voice_control_latency, summarize_asr_tail, summarize_voice_secperf
from echo_eval.runner.secperf_evidence import collect_case_timing
from echo_eval.runner.utterance_logs import write_utterance_logs


BASE = datetime(2026, 12, 2, 6, 0, tzinfo=timezone.utc)
BASE_MS = int(BASE.timestamp() * 1000)
BEIJING = timezone(timedelta(hours=8))


def event(ms, trace, stage, name, fields):
    timestamp = (BASE + timedelta(milliseconds=ms)).astimezone(BEIJING).isoformat()
    return f"ts={timestamp} epochMs={BASE_MS + ms} trace={trace} stage={stage} event={name} {fields}"


def entry(ms, trace, text, request_id="adb-asr-fixture"):
    return event(ms, trace, "ASR", "ENTRY", f"text={quote(text)} requestId={request_id}")


def operation(ms, trace, plan, action):
    return [
        event(ms - 1, trace, "CONTROL", "START", f"plan={plan}"),
        event(ms, trace, "ACTION", "START", f"seq=0 action={action}"),
        event(ms + 8, trace, "ACTION", "END", f"seq=0 action={action} success=true"),
        event(ms + 9, trace, "CONTROL", "END", f"plan={plan} success=true"),
    ]


def text_step(index, text, before, after):
    start = (BASE + timedelta(milliseconds=before)).isoformat()
    return {
        "index": index,
        "text": text,
        "broadcast_started_at": start,
        "broadcast_returned_at": (BASE + timedelta(milliseconds=after)).isoformat(),
        "latency_started_at": start,
    }


def voice_step(index, text, before, after):
    return {
        "index": index,
        "text": text,
        "play_started_at": (BASE + timedelta(milliseconds=before)).isoformat(),
        "play_ended_at": (BASE + timedelta(milliseconds=after)).isoformat(),
    }


def test_control_action_start_with_local_source_measures_without_an_intent_or_plan():
    raw = "\n".join([
        event(304, "asr-1", "ASR", "FINAL", "turn=u-1 textLen=7 suppressed=false timing=MEASURED costMs=5170"),
        event(317, "u-1", "TURN", "ASR_FINAL", "request=voice-1 textLen=7"),
        event(365, "u-1", "FEEDBACK", "RECEIVED", "outcome=PROGRESS clientSessionId=- success=false"),
        event(365, "u-1", "CONTROL", "ACTION_START",
              "startNanos=11223984455309 source=LOCAL action=sys_launch_app_by_name generation=11 clientSessionId=-"),
        event(4046, "u-1", "FEEDBACK", "RECEIVED", "outcome=LOCAL_SUCCESS clientSessionId=- success=true code=OK"),
    ])
    logcat = "\n".join(f"12-02 14:00:00.000 12505 21365 I SecPerf : {line}" for line in raw.splitlines())
    steps = [voice_step(1, "帮我打开爱奇艺", 100, 300)]
    [row] = summarize_voice_secperf(steps, "", "", secperf_logcat=logcat, enabled=True, window_sec=8)["utterances"]
    assert (row["action"], row["actual_path"], row["turn"]) == ("sys_launch_app_by_name", "fast", "u-1")
    assert (row["device_control_ms"], row["end_to_end_control_ms"]) == (61, 65)
    assert row["device_control_started_at"].endswith("00.304000+08:00")
    assert row["action_started_at"].endswith("00.365000+08:00")
    assert row["action_ended_at"] is None
    assert any("event=ACTION_START" in line for line in row["local_logs"]["raw_log_lines"])


@pytest.mark.parametrize("has_feedback", [True, False])
def test_traced_cloud_action_ignores_preparation_and_other_turns(has_feedback):
    raw = "\n".join([
        event(300, "asr-1", "ASR", "FINAL", "turn=u-1 textLen=4"),
        event(310, "u-1", "TURN", "ASR_FINAL", "request=voice-1 textLen=4"),
        *([event(340, "u-1", "FEEDBACK", "RECEIVED", "outcome=CLOUD_SUBMITTED clientSessionId=s1 success=true")]
          if has_feedback else []),
        event(350, "u-1", "CONTROL", "ACTION_START", "source=LOCAL action=gui_screenshot clientSessionId=-"),
        event(390, "-", "CLOUD", "TX_WRITTEN", "messageType=TaskAssignment clientSessionId=s1"),
        event(500, "u-other", "CONTROL", "ACTION_START", "source=LOCAL action=sys_back clientSessionId=-"),
        event(650, "-", "CLOUD", "RX_RECEIVED", "messageType=UserOutput clientSessionId=s1"),
        event(710, "u-1", "CONTROL", "ACTION_START", "source=CLOUD action=gui_click_by_point clientSessionId=s1"),
    ])
    [row] = summarize_voice_secperf(
        [voice_step(1, "点击按钮", 100, 275)], "", "", secperf_logcat=raw, enabled=True, window_sec=8,
    )["utterances"]
    assert row["action"] == "gui_click_by_point" and row["actual_path"] == "slow"
    assert row["device_control_ms"] == 410 and row["cloud"]["wss_first_output_ms"] == 260


@pytest.mark.parametrize("has_intent", [True, False])
def test_new_action_marker_keeps_the_text_intent_start_requirement(has_intent):
    raw = "\n".join([
        event(150, "u-1", "TURN", "START", "request=adb-asr-one asr=false"),
        *([event(165, "u-1", "INTENT", "START", "textLen=2")] if has_intent else []),
        event(205, "u-1", "CONTROL", "ACTION_START", "source=LOCAL action=sys_back clientSessionId=-"),
    ])
    [row] = summarize_secperf(
        raw, [text_step(1, "返回", 100, 175)], text_mode=True, enabled=True, window_sec=2, control_metrics=True,
    )["utterances"]
    assert row["actual_path"] == "fast" and row["action"] == "sys_back"
    assert row["action_started_at"].endswith("00.205000+08:00")
    assert row["device_control_ms"] == (40 if has_intent else None)
    assert row["device_control_status"] == ("measured" if has_intent else "no_intent_start")


@pytest.mark.parametrize("variant", ["matched", "other_pid", "ambiguous", "paired_wss", "two_writes", "overlap"])
def test_sdk_first_response_is_separate_from_gateway_wss(variant):
    def sdk(trace, seq, node, ms, pid):
        fields = {
            "trace_id": trace, "task_seq": seq, "node": node,
            "time": (BASE + timedelta(milliseconds=ms)).astimezone(BEIJING).isoformat(),
            "request_id": f"req-{seq}", "since_node": "TX_WRITTEN", "since_ms": 2637,
        }
        return f"12-02 14:00:00.000 {pid} 99 I AISF_TEXT_TIMING: {json.dumps(fields)}"

    logs = [
        event(125, "stream", "ASR", "FINAL", "turn=u-1 textLen=2"),
        event(147, "u-1", "TURN", "ASR_FINAL", 'request=voice-1 textLen=2 text="返回"'),
        event(565, "u-1", "CLOUD", "ASSEMBLY_END", "clientSessionId=s1 hasImage=true accepted=true"),
        event(720, "-", "CLOUD", "TX_WRITTEN", "messageType=TaskAssignment clientSessionId=s1"
              if variant == "paired_wss" else "wireMessage=97 metadata=LARGE"),
        event(750, "-", "CLOUD", "TX_WRITTEN", "clientSessionId=old messageType=TaskStop"),
        *([event(800, "-", "CLOUD", "TX_WRITTEN", "wireMessage=98 metadata=LARGE")] if variant == "two_writes" else []),
        *([event(820, "other", "CLOUD", "ASSEMBLY_END", "clientSessionId=s2 accepted=true")]
          if variant == "overlap" else []),
        event(3100, "-", "CLOUD", "RX_RECEIVED", "messageType=TaskStatusReport clientSessionId=s1"),
        event(3310, "-", "CLOUD", "RX_RECEIVED", "messageType=UserOutput clientSessionId=s1"),
        event(3513, "u-1", "CONTROL", "ACTION_START", "source=CLOUD action=gui_click_by_point clientSessionId=s1"),
    ]
    pid = 200 if variant == "other_pid" else 100
    sdk_logs = [sdk("sdk-one", 4, node, ms, pid)
                for node, ms in zip(("SDK_SUBMIT", "TX_WRITTEN", "FIRST_RESPONSE"), (564, 674, 3312))]
    sdk_logs.append(sdk_logs[-1].replace("I AISF_TEXT_TIMING:", "W LogService: AISF_TEXT_TIMING:"))
    if variant == "ambiguous":
        sdk_logs.extend(sdk("sdk-two", 5, node, ms, pid)
                        for node, ms in zip(("SDK_SUBMIT", "TX_WRITTEN", "FIRST_RESPONSE"), (564, 674, 3312)))
    raw = "\n".join([*(f"12-02 14:00:00.000 100 88 I SecPerf : {l}" for l in logs), *sdk_logs])
    adb = Mock()
    adb.read_secperf_log.return_value = ""
    steps = [voice_step(1, "返回", 100, 120)]
    summary, _, errors = collect_case_timing(
        adb, steps, "", text_mode=False, enabled=True, window_sec=8, streamed_logcat=raw,
    )
    [row] = summary["utterances"]
    [asr] = summary["asr_tail"]["utterances"]
    assert not errors and asr["asr_text"] == "返回"
    assert row["actual_path"] == "slow" and row["device_control_ms"] == 3388
    expected_sdk = 2637 if variant not in ("other_pid", "ambiguous") else None
    expected_wss = None if variant in ("two_writes", "overlap") else 2590
    expected_match = None if expected_wss is None else "session_id" if variant == "paired_wss" else "time_window"
    assert row["cloud"].get("sdk_first_response_ms") == expected_sdk
    assert row["cloud"].get("wss_first_output_ms") == expected_wss
    assert row["cloud"].get("wss_match") == expected_match
    assert row["cloud"]["wss_output_status"] == ("ambiguous_window" if expected_wss is None else "measured")
    metrics = _step_control_metrics(steps[0], row, asr, summary)
    exported = dict(zip(HEADERS[-len(metrics):], metrics, strict=True))
    assert exported[SDK_RESPONSE_HEADER] == expected_sdk
    assert exported[WSS_HEADER] == expected_wss


def test_large_write_time_window_does_not_cross_the_next_utterance():
    lines = [
        event(125, "stream", "ASR", "FINAL", "turn=u-1 textLen=2"),
        event(140, "u-1", "TURN", "ASR_FINAL", 'request=voice-1 textLen=2 text="返回"'),
        event(250, "u-1", "CLOUD", "ASSEMBLY_END", "clientSessionId=s1 accepted=true"),
        event(300, "-", "CLOUD", "TX_WRITTEN", "wireMessage=97 metadata=LARGE"),
        event(650, "-", "CLOUD", "RX_RECEIVED", "messageType=UserOutput clientSessionId=s1"),
    ]
    raw = "\n".join(f"12-02 14:00:00.000 100 88 I SecPerf : {line}" for line in lines)
    summary = summarize_voice_secperf(
        [voice_step(1, "返回", 100, 120), voice_step(2, "打开设置", 500, 620)],
        "", "", secperf_logcat=raw, enabled=True, window_sec=8,
    )
    cloud = summary["utterances"][0]["cloud"]
    assert cloud["first_output_at"].endswith("00.650000+08:00")
    assert cloud["wss_output_status"] == "unmatched_request"
    assert "wss_first_output_ms" not in cloud


@pytest.mark.parametrize("with_request_metadata", [False, True])
def test_compact_logcat_joins_cloud_feedback_by_turn_and_session(with_request_metadata):
    lines = [
        event(100, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=previous messageType=TaskStatusReport"),
        event(700, "asr-1", "ASR", "FINAL", "turn=u-1 textLen=7 suppressed=false timing=FOLLOW_UP"),
        event(715, "u-1", "TURN", "ASR_FINAL", "request=req-1 textLen=7"),
        event(1270, "u-1", "FEEDBACK", "RECEIVED", "outcome=CLOUD_SUBMITTED clientSessionId=current success=true"),
        event(1524, "-", "CLOUD", "TX_WRITTEN", "wireMessage=1453 bytes=266713 " + (
            "messageType=TaskAssignment clientSessionId=current" if with_request_metadata else "metadata=LARGE"
        )),
        event(2800, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=other messageType=UserOutput"),
        event(3770, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=current messageType=UserOutput taskId=business"),
        event(3853, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=current messageType=TaskStatusReport"),
        event(4192, "u-1", "PROMPT", "EXEC_RESULT", "success=true"),
        event(4195, "u-1", "FEEDBACK", "RECEIVED", "outcome=CLOUD_SUCCESS clientSessionId=current success=true"),
    ]
    raw = "\n".join(f"12-02 14:00:00.000 6130 25830 I SecPerf : {line}" for line in lines)
    steps = [voice_step(1, "点播放器右上角", 135, 600)]
    summary = summarize_voice_secperf(steps, "", "", enabled=True, window_sec=8, secperf_logcat=raw)
    [row] = summary["utterances"]
    [asr] = summary["asr_tail"]["utterances"]
    assert (asr["source"], asr["latency_ms"], asr["asr_text_length"]) == ("secperf_logcat", 100, 7)
    assert asr["asr_text"] is None
    assert (row["turn"], row["actual_path"], row["status"]) == ("u-1", "slow", "no_action")
    assert row["action_started_at"] is row["device_control_ms"] is row["end_to_end_control_ms"] is None
    cloud = row["cloud"]
    assert cloud["client_session_id"] == "current" and cloud["reply_task_id"] == "business"
    assert cloud["execution_status"] == "succeeded"
    assert "execution_feedback_at" in cloud and "execution_finished_at" not in cloud
    assert "clientSessionId=other" not in "\n".join(cloud["raw_log_lines"])
    if with_request_metadata:
        assert cloud["wss_first_output_ms"] == 2246
        assert cloud["wss_output_status"] == "measured"
    else:
        assert cloud["request_status"] == "submitted"
        assert cloud["wss_output_status"] == "ambiguous_window"
        assert "first_output_at" in cloud and "wss_first_output_ms" not in cloud


def test_feedback_does_not_select_between_two_voice_turns():
    raw = "\n".join([
        event(700, "asr-1", "ASR", "FINAL", "turn=u-1 textLen=7"),
        event(715, "u-1", "TURN", "ASR_FINAL", "request=req-1 textLen=7"),
        event(760, "asr-2", "ASR", "FINAL", "turn=u-2 textLen=7"),
        event(775, "u-2", "TURN", "ASR_FINAL", "request=req-2 textLen=7"),
        event(1270, "u-2", "FEEDBACK", "RECEIVED", "outcome=CLOUD_SUBMITTED clientSessionId=other success=true"),
    ])
    steps = [voice_step(1, "点播放器右上角", 135, 600)]
    summary = summarize_voice_secperf(steps, "", "", enabled=True, window_sec=8, secperf_logcat=raw)
    assert summary["utterances"][0]["actual_path"] is None
    assert summary["asr_tail"]["utterances"][0]["status"] == "ambiguous"


def test_logcat_fallback_fills_the_missing_step_and_deduplicates_mirrored_lines():
    steps = [text_step(1, "返回", 100, 170), text_step(2, "下一首", 500, 570)]
    first_intent = event(150, "one", "INTENT", "START", "textLen=2")
    second_entry = entry(520, "two", "下一首")
    second_intent = event(550, "two", "INTENT", "START", "textLen=3")
    primary = [entry(140, "one", "返回"), first_intent, *operation(190, "one", "turn_one", "sys_back"),
               second_entry, second_intent]
    adb = Mock()
    adb.read_secperf_logcat.return_value = "\n".join(f"12-02 14:00:00.000 14 25 I SecPerf : {line}" for line in primary)
    adb.read_secperf_log.return_value = "\n".join([
        first_intent, *operation(180, "one", "turn_one_file", "sys_back"),
        second_entry, second_intent, *operation(590, "two", "turn_two", "sys_next"),
    ])

    summary, raw, errors = collect_case_timing(adb, steps, "", text_mode=True, enabled=True, window_sec=2)
    assert [call[0] for call in adb.mock_calls] == ["read_secperf_logcat", "read_secperf_log"]
    assert not errors and raw.count(second_entry) == raw.count(second_intent) == 1
    first, second = summary["utterances"]
    assert (first["device_control_ms"], first["log_source"]) == (40, "logcat")
    assert (second["device_control_ms"], second["log_source"]) == (40, "logcat+secperf_file")
    assert summary["measured"] == 2 and summary["mean_sec"] == 0.04
    assert steps[0]["latency"]["action_started_at"] == first["action_started_at"]


def test_file_fallback_keeps_asr_from_logcat_on_legacy_firmware():
    steps = [voice_step(1, "返回", 100, 300)]
    adb = Mock()
    adb.read_secperf_logcat.side_effect = AdbError("not available")
    adb.read_secperf_log.return_value = "\n".join([
        entry(320, "one", "返回", request_id="voice-test"),
        event(350, "one", "ASR", "FINAL", "turn=u1 textLen=2"),
        *operation(480, "one", "turn_one", "sys_back"),
    ])
    voice = "AISF_VOICE_TIMING: " + json.dumps({
        "event": "ASR_FINAL", "observed_at_ms": BASE_MS + 340, "request_id": "voice-test",
        "turn": "u1", "text": "返回",
    })

    summary, _, errors = collect_case_timing(adb, steps, voice, text_mode=False, enabled=True, window_sec=2)
    [row] = summary["utterances"]
    [tail] = summary["asr_tail"]["utterances"]
    assert errors == ["logcat SecPerf：not available"]
    assert (tail["source"], tail["latency_ms"]) == ("voice_logcat", 40)
    assert row["device_control_ms"] == 140 and row["end_to_end_control_ms"] == 180
    assert row["log_source"] == "secperf_file"


def test_file_fallback_fills_missing_wss_output_without_changing_action_start():
    steps = [text_step(1, "点击播放", 100, 175)]
    adb = Mock()
    adb.read_secperf_logcat.return_value = "\n".join([
        entry(150, "one", "点击播放"),
        event(170, "one", "INTENT", "START", "textLen=4"),
        event(330, "one", "CLOUD", "TX_WRITTEN", "clientSessionId=s1 messageType=TaskAssignment fileUUID=-"),
        *operation(400, "one", "cloud_1", "gui_click_by_point"),
    ])
    adb.read_secperf_log.return_value = event(350, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=s1 messageType=UserOutput")

    summary, _, _ = collect_case_timing(adb, steps, "", text_mode=True, enabled=True, window_sec=2)
    [row] = summary["utterances"]
    assert row["actual_path"] == "slow"
    assert row["device_control_ms"] == 230
    assert row["cloud"]["wss_first_output_ms"] == 20


def test_interrupted_logcat_stream_combines_saved_records_with_buffer_snapshot():
    steps = [text_step(1, "返回", 100, 175)]
    adb = Mock()
    start = event(160, "one", "INTENT", "START", "textLen=2")
    captured = "\n".join([entry(140, "one", "返回"), start])
    adb.read_secperf_logcat.return_value = "\n".join([start, *operation(220, "one", "turn_one", "sys_back")])

    summary, raw, errors = collect_case_timing(
        adb, steps, "", text_mode=True, enabled=True, window_sec=2,
        streamed_logcat=captured, stream_error="logcat stopped",
    )
    [row] = summary["utterances"]
    assert row["device_control_ms"] == 60
    assert raw.count(start) == 1
    assert errors == ["logcat stopped"]
    adb.read_secperf_log.assert_not_called()


@pytest.mark.parametrize("route", ["GUI_TEXT", "GUI_VISION", "fast", None])
def test_control_v2_measures_both_voice_intervals_as_slow_for_a_cloud_plan(route):
    raw = "\n".join([
        event(210, "wake", "ASR", "START", "source=VOICE"),
        event(445, "actual", "INPUT", "START", "source=VOICE requestId=voice-2"),
        entry(455, "actual", "返回桌面", request_id="voice-2"),
        *operation(460, "actual", "preparation", "gui_screenshot"),
        event(500, "actual", "ASR", "FINAL", "source=VOICE requestId=voice-2 turn=turn-2 textLen=4"),
        *operation(672, "actual", "cloud_2" + (f" route={route}" if route else ""), "gui_click_by_point"),
    ])
    steps = [voice_step(1, "点击播放", 100, 300)]
    summary = summarize_secperf(raw, steps, text_mode=False,
                                enabled=True, window_sec=8, control_metrics=True)
    summary["asr_tail"] = summarize_asr_tail(steps, raw, "", window_sec=8, log_errors=[])
    apply_voice_control_latency(steps, summary)
    [row] = summary["utterances"]
    assert (summary["schema_version"], summary["input_mode"]) == (2, "voice")
    assert (row["device_received_event"], row["device_request_id"]) == ("INPUT START", "voice-2")
    assert row["match_source"] == "asr_window"
    assert row["actual_path"] == "slow"
    assert row["action"] == "gui_click_by_point"
    assert summary["device_control_start_event"] == "asr_final"
    [tail] = summary["asr_tail"]["utterances"]
    assert row["device_control_started_at"] == tail["end_at"]
    assert (tail["latency_ms"], tail["asr_text"], tail["asr_text_length"], tail["text_differs"]) == (200, None, 4, None)
    assert row["device_control_ms"] == steps[0]["latency"]["device_control_ms"] == 172
    assert row["end_to_end_control_ms"] == 372


def test_control_v2_uses_route_for_associated_cloud_session_only():
    raw = "\n".join([
        entry(150, "one", "点击按钮", request_id="voice-1"),
        event(330, "one", "CLOUD", "TX_WRITTEN", "clientSessionId=s1 messageType=TaskAssignment fileUUID=-"),
        event(340, "other", "CLOUD", "RX_RECEIVED", "clientSessionId=s2 messageType=UserOutput actualPath=slow"),
        event(350, "one", "CLOUD", "RX_RECEIVED", "clientSessionId=s1 messageType=UserOutput actualPath=medium"),
        *operation(400, "one", "cloud_1", "gui_click_by_point"),
    ])
    [row] = summarize_secperf(raw, [voice_step(1, "点击按钮", 100, 300)], text_mode=False,
                              enabled=True, window_sec=8, control_metrics=True)["utterances"]
    assert row["actual_path"] == "slow"
    assert row["cloud"]["wss_first_output_ms"] == 20


def test_control_v2_keeps_end_to_end_when_compact_log_lacks_ingress():
    raw = "\n".join([
        event(200, "-", "INTENT", "START", "textLen=2"),
        event(215, "-", "INTENT", "END", "matched=true actions=[sys_back]"),
        *operation(310, "-", "turn_back", "sys_back"),
    ])
    [row] = summarize_secperf(raw, [voice_step(1, "返回", 100, 300)], text_mode=False,
                              enabled=True, window_sec=8, control_metrics=True)["utterances"]
    assert row["device_control_status"] == "no_asr_final"
    assert row["device_received_at"] is row["device_control_ms"] is None
    assert row["end_to_end_control_ms"] == 10
    assert row["local_logs"]["raw_log_lines"] == raw.splitlines()


def test_text_control_v2_leaves_latency_empty_without_matching_intent_start():
    raw = "\n".join([
        entry(150, "current", "返回"),
        event(165, "other", "INTENT", "START", "textLen=2"),
        *operation(200, "current", "turn_back", "sys_back"),
    ])
    [row] = summarize_secperf(raw, [text_step(1, "返回", 100, 175)], text_mode=True,
                              enabled=True, window_sec=8, control_metrics=True)["utterances"]
    assert row["device_received_event"] == "ASR ENTRY"
    assert row["device_control_status"] == "no_intent_start"
    assert row["start_at"] is row["device_control_ms"] is None
    assert row["action_ended_at"] is not None


def test_same_utterance_uses_its_own_trace_and_ignores_preparation_screenshot():
    raw = "\n".join([
        entry(20, "old", "点击播放"),
        entry(600, "cloud", "点击播放"),
        *operation(800, "cloud", "direct_image", "gui_screenshot"),
        entry(3100, "local", "点击播放"),
        *operation(3200, "local", "turn_click", "gui_click_by_message"),
        *operation(9600, "cloud", "cloud_click", "gui_click_by_point"),
    ])
    steps = [text_step(1, "点击播放", 500, 650), text_step(2, "点击播放", 3000, 3150)]
    summary = summarize_secperf(raw, steps, text_mode=True, enabled=True, window_sec=12)

    rows = summary["utterances"]
    assert [row["trace"] for row in rows] == ["cloud", "local"]
    assert [row["actual_path"] for row in rows] == ["slow", "fast"]
    assert [row["latency_sec"] for row in rows] == [9.1, 0.2]
    assert rows[0]["action_started_at"] == "2026-12-02T14:00:09.600000+08:00"
    assert rows[0]["action_ended_at"] == "2026-12-02T14:00:09.608000+08:00"
    assert rows[0]["end_event"] == summary["end_event"] == "action_start"
    assert summary["mean_sec"] == 4.65
    assert rows[0]["cloud"]["raw_log_lines"] == [
        entry(600, "cloud", "点击播放"),
        *operation(9600, "cloud", "cloud_click", "gui_click_by_point"),
    ]
    assert rows[1]["local_logs"]["raw_log_lines"] == [
        entry(3100, "local", "点击播放"),
        *operation(3200, "local", "turn_click", "gui_click_by_message"),
    ]

    types_only = summarize_secperf(raw, steps, text_mode=True, enabled=False, window_sec=12)
    assert [row["actual_path"] for row in types_only["utterances"]] == ["slow", "fast"]
    assert all(row["latency_sec"] is None for row in types_only["utterances"])
    assert types_only["utterances"][1]["local_logs"] == rows[1]["local_logs"]


@pytest.mark.parametrize(("action_started_ms", "status", "latency_sec"), [
    (350, "action_before_start", -0.006345),
    (360, "measured", 0.003655),
])
def test_voice_uses_action_start_even_if_action_starts_during_playback(action_started_ms, status, latency_sec):
    step = {
        "index": 1, "text": "点第一个视频",
        "play_started_at": "2026-12-02T14:00:00.001+08:00",
        "play_ended_at": "2026-12-02T14:00:00.356345+08:00",
    }
    raw = "\n".join([
        entry(100, "ignored", step["text"]),
        entry(120, "background", "点错别的了", request_id="voice-other"),
        entry(250, "voice", "点第一个视频。", request_id="voice-fixture"),
        *operation(action_started_ms, "voice", "turn_click", "gui_click_by_message"),
    ])
    summary = summarize_secperf(raw, [step], text_mode=False, enabled=True, window_sec=12)

    row = summary["utterances"][0]
    assert row["start_at"] == "2026-12-02T14:00:00.356345+08:00"
    assert row["end_event"] == summary["end_event"] == "action_start"
    assert row["action_started_at"] == (
        BASE + timedelta(milliseconds=action_started_ms)
    ).astimezone(BEIJING).isoformat()
    assert row["action_ended_at"] == (
        BASE + timedelta(milliseconds=action_started_ms + 8)
    ).astimezone(BEIJING).isoformat()
    assert row["actual_path"] == "fast"
    assert "match_source" not in row
    assert row["status"] == status
    assert row["latency_sec"] == latency_sec
    assert summary["mean_sec"] == (latency_sec if status == "measured" else None)
    assert summary["measured"] == (1 if status == "measured" else 0)


@pytest.mark.parametrize("asr_text", ["点击推见", "点推见"])
def test_voice_window_links_unique_mismatched_trace_to_its_own_late_action(asr_text):
    steps = [
        voice_step(1, "点击推荐", 100, 300),
        {"index": 2, "text": "缺少播放时间"},
        voice_step(3, "返回", 800, 1000),
    ]
    raw = "\n".join([
        entry(70, "outside", "点击节目", request_id="voice-earlier"),
        entry(200, "first", asr_text, request_id="voice-first"),
        entry(205, "first", asr_text, request_id="voice-first"),
        entry(210, "adb", "点击推荐"),
        entry(800, "second", "返回。", request_id="voice-second"),
        *operation(1020, "second", "turn_back", "sys_back"),
        *operation(1100, "first", "cloud_click", "gui_click_by_point"),
    ])
    first, missing_clock, following = summarize_secperf(
        raw, steps, text_mode=False, enabled=True, window_sec=8,
    )["utterances"]

    assert (first["trace"], first["match_source"], first["asr_text"]) == ("first", "asr_window", asr_text)
    assert first["action_ended_at"] == "2026-12-02T14:00:01.108000+08:00"
    assert (first["actual_path"], first["latency_sec"]) == ("slow", 0.8)
    assert missing_clock["status"] == "invalid_clock"
    assert (following["trace"], following["actual_path"], following["latency_sec"]) == ("second", "fast", 0.02)
    assert "match_source" not in following


def test_voice_window_does_not_choose_between_mismatched_traces():
    raw = "\n".join([
        entry(180, "one", "点击推见", request_id="voice-one"),
        entry(200, "two", "打开推荐", request_id="voice-two"),
        *operation(240, "one", "turn_click", "gui_click_by_message"),
    ])
    [row] = summarize_secperf(
        raw, [voice_step(1, "点击推荐", 100, 220)], text_mode=False, enabled=True, window_sec=8,
    )["utterances"]

    assert row["status"] == "ambiguous_trace"
    assert row["latency_sec"] is row["action_ended_at"] is None
    assert "trace" not in row


def test_window_fallback_excludes_late_voice_entries_and_text_mode():
    late_voice_log = "\n".join([
        entry(501, "late", "点击推见", request_id="voice-late"),
        *operation(510, "late", "turn_click", "gui_click_by_message"),
    ])
    adb_log = "\n".join([
        entry(150, "adb", "点击推见"),
        *operation(170, "adb", "turn_click", "gui_click_by_message"),
    ])
    [voice] = summarize_secperf(
        late_voice_log, [voice_step(1, "点击推荐", 100, 300)], text_mode=False, enabled=True, window_sec=0.2,
    )["utterances"]
    [adb] = summarize_secperf(
        adb_log, [text_step(1, "点击推荐", 100, 160)], text_mode=True, enabled=True, window_sec=8,
    )["utterances"]

    assert voice["status"] == adb["status"] == "no_trace"
    assert voice["latency_sec"] is adb["latency_sec"] is None


def test_text_retains_matched_action_end_as_evidence():
    raw = "\n".join([
        entry(150, "local", "返回"),
        event(160, "local", "CONTROL", "START", "thread=agent plan=turn_back"),
        event(170, "local", "ACTION", "START", "thread=agent seq=0 action=sys_back"),
        event(180, "local", "ACTION", "END", "thread=other seq=0 action=sys_back success=true"),
        event(190, "local", "ACTION", "END", "thread=agent seq=1 action=sys_back success=true"),
        event(200, "local", "ACTION", "END", "thread=agent seq=0 action=sys_back success=false"),
        event(210, "local", "CONTROL", "END", "thread=agent plan=turn_back success=false"),
    ])
    [row] = summarize_secperf(
        raw, [text_step(1, "返回", 100, 250)], text_mode=True, enabled=True, window_sec=8,
    )["utterances"]

    assert row["status"] == "measured"
    assert row["latency_sec"] == 0.07
    assert row["action_ended_at"] == "2026-12-02T14:00:00.200000+08:00"


@pytest.mark.parametrize("text_mode", [True, False])
def test_measures_first_target_action_start_without_its_end(text_mode):
    raw = "\n".join([
        entry(150, "local", "返回", request_id="adb-asr-fixture" if text_mode else "voice-fixture"),
        event(152, "local", "ASR", "FINAL", "textLen=2 requestId=voice-fixture"),
        event(152, "local", "INTENT", "START", "textLen=2"),
        event(160, "local", "CONTROL", "START", "plan=turn_first"),
        event(170, "local", "ACTION", "START", "seq=0 action=sys_back"),
        event(180, "local", "CONTROL", "END", "plan=turn_first success=true"),
        *operation(200, "local", "turn_second", "sys_back"),
    ])
    step = text_step(1, "返回", 100, 140)
    if text_mode:
        summary = summarize_secperf(raw, [step], text_mode=True, enabled=True, window_sec=8, control_metrics=True)
    else:
        summary = summarize_voice_secperf([voice_step(1, "返回", 100, 140)], raw, "", enabled=True, window_sec=8)
    [row] = summary["utterances"]

    assert row["actual_path"] == "fast"
    assert row["action_started_at"] == "2026-12-02T14:00:00.170000+08:00"
    assert row["action_ended_at"] is None
    assert row["device_control_ms"] == 18
    if not text_mode:
        assert row["end_to_end_control_ms"] == 30
        assert summary["asr_tail"]["utterances"][0]["latency_ms"] == 12
    assert row["status"] == "measured"
    assert summary["measured"] == 1


def test_missing_and_ambiguous_event_data_does_not_invent_latency_or_path():
    raw = "\n".join([
        entry(200, "pending", "点击播放"),
        *operation(450, "pending", "direct_image", "gui_screenshot"),
        entry(1100, "duplicate1", "返回"),
        entry(1200, "duplicate2", "返回"),
    ])
    steps = [text_step(1, "点击播放", 100, 300), text_step(2, "返回", 1000, 1150)]
    summary = summarize_secperf(raw, steps, text_mode=True, enabled=True, window_sec=12)
    assert [row["status"] for row in summary["utterances"]] == ["no_action", "ambiguous_trace"]
    assert all(row["actual_path"] is row["latency_sec"] is row["action_started_at"] is None for row in summary["utterances"])
    assert summary["no_action"] == 1

    inaccessible = summarize_secperf("", steps, text_mode=True, enabled=True, window_sec=12, read_error="run-as failed")
    assert inaccessible["utterances"][0]["status"] == "log_unavailable"
    assert inaccessible["utterances"][0]["error"] == "run-as failed"


def compact_intent(ms, text_len, actions="[]"):
    return [
        event(ms, "-", "INTENT", "START", f"thread=agent textLen={text_len}"),
        event(ms + 1, "-", "INTENT", "END",
              f"thread=agent matched={'false' if actions == '[]' else 'true'} actions={actions}"),
    ]


def compact_operation(ms, plan, action):
    return [line + " thread=agent" for line in operation(ms, "-", plan, action)]


def turn_intent(ms, turn, action=None):
    # The ASR stream and conversation request can both span multiple turns.
    return [
        event(ms, "asr-shared", "ASR", "FINAL", f"turn={turn} textLen=6 suppressed=false"),
        event(ms + 143, turn, "TURN", "ASR_FINAL", "request=shared session=c-shared textLen=6"),
        event(ms + 146, turn, "TURN", "START", "request=shared session=c-shared asr=true textLen=6"),
        event(ms + 149, turn, "INTENT", "START", "thread=agent textLen=6"),
        event(ms + 180, turn, "INTENT", "END",
              f"thread=agent matched={'true' if action else 'false'} actions=[{action or ''}]"),
    ]


def test_turn_log_joins_session_and_hidden_plan_to_untraced_action():
    # Relative times mirror the 10:35:31.469 S50 turn on December 16.
    raw = "\n".join([
        *turn_intent(1000, "u-new"),
        event(1229, "acm", "CLOUD", "SESSION_BOUND", "turn=u-new request=shared"),
        *operation(1238, "acm", "plan_123", "gui_screenshot"),
        event(2157, "-", "CLOUD", "SCREENSHOT_UPLOAD_OK", "clientSessionId=acm hasFileUUID=true"),
        event(2175, "u-new", "CLOUD_DISPATCH", "END", "session=acm sent=true"),
        event(2186, "-", "CLOUD", "TX_WRITTEN", "clientSessionId=acm messageType=TaskAssignment hasFileUUID=true"),
        event(2200, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=acm messageType=TaskStatusReport"),
        event(2400, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=other messageType=UserOutput streamStatus=Completed"),
        *compact_operation(2490, "cloud_other", "gui_click_by_point"),
        event(3640, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=acm messageType=UserOutput streamStatus=Streaming"),
        event(3650, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=acm messageType=UserOutput streamStatus=Completed"),
        event(3746, "u-new", "CLOUD", "RX_NOTIFY", "session=acm"),
        event(3776, "u-new", "CLOUD", "PREP_HIDE_START", "plan=cloud_target"),
        event(3917, "u-new", "CLOUD", "PREP_HIDE_END", "plan=cloud_target success=true"),
        *compact_operation(3921, "cloud_target", "sys_volume_up"),
        event(4019, "u-new", "TURN", "END", "result=CLOUD_SUCCESS"),
    ])
    steps = [voice_step(1, "增大音量", 100, 700)]
    result = summarize_voice_secperf(steps, raw, "", enabled=True, window_sec=8)
    [row] = result["utterances"]
    assert row["actual_path"] == "slow" and row["action"] == "sys_volume_up"
    assert row["device_control_ms"] == 2921 and row["end_to_end_control_ms"] == 3221
    assert result["asr_tail"]["utterances"][0]["latency_ms"] == 300
    assert row["device_control_started_at"] == result["asr_tail"]["utterances"][0]["end_at"]
    assert steps[0]["latency"]["device_control_ms"] == 2921
    cloud = row["cloud"]
    assert cloud["wss_first_output_ms"] == 1454 and cloud["execution_status"] == "succeeded"
    assert cloud["screenshot_status"] == "uploaded" and cloud["request_status"] == "sent_image_unverified"
    assert cloud["execution_plan"] == "cloud_target"
    assert "cloud_other" not in "\n".join(cloud["raw_log_lines"])


def test_turn_replacement_ignores_superseded_intent_and_late_finals():
    raw = "\n".join([
        *turn_intent(300, "u-cancelled"),
        *turn_intent(308, "u-live", "sys_brightness_down"),
        event(470, "u-cancelled", "TURN", "END", "result=SUPERSEDED"),
        *compact_operation(507, "plan_is_1", "sys_brightness_down"),
        event(531, "u-live", "TURN", "END", "result=LOCAL_SUCCESS"),
        event(710, "asr-shared", "ASR", "FINAL", "turn=u-live textLen=12"),
        event(950, "asr-shared", "ASR", "FINAL", "turn=u-live textLen=20"),
    ])
    voice = "AISF_VOICE_TIMING: " + json.dumps({
        "event": "ASR_FINAL", "observed_at_ms": BASE_MS + 306, "request_id": "shared",
        "turn": "u-live", "text": "亮度降低点。",
    })
    steps = [voice_step(1, "调暗屏幕", 100, 280)]
    result = summarize_voice_secperf(steps, "", voice, enabled=True, window_sec=8, secperf_logcat=raw)
    [row] = result["utterances"]
    assert row["turn"] == "u-live" and row["actual_path"] == "fast"
    assert (row["device_control_ms"], row["end_to_end_control_ms"]) == (199, 227)
    assert result["asr_tail"]["utterances"][0]["asr_text"] == "亮度降低点。"
    assert "cloud" not in row and "sys_brightness_down" in "\n".join(row["local_logs"]["raw_log_lines"])


@pytest.mark.parametrize("variant", ["matched", "other_turn", "other_thread", "other_action",
                                     "no_end", "next_intent", "superseded", "failed", "other_api"])
def test_phonetic_retry_requires_a_confirmed_same_turn_action(variant):
    # SYS2-008-05: the original intent misses, then PHONETIC runs a nested,
    # untraced intent and local plan before the original turn returns.
    turn = "u-retry"
    action = "sys_unmute"
    raw = [
        *turn_intent(1500, turn),
        event(1710, turn, "PHONETIC", "START", "thread=agent turn=u-retry"),
        *compact_intent(1715, 5, "[sys_unmute]"),
    ]
    if variant == "next_intent":
        raw.extend(compact_intent(1720, 5, "[sys_unmute]"))
    raw.extend(compact_operation(1746, "plan_is_retry", "sys_mute" if variant == "other_api" else action))
    if variant != "no_end":
        thread = "other" if variant == "other_thread" else "agent"
        name = "sys_mute" if variant == "other_action" else action
        success = "false" if variant == "failed" else "true"
        raw.append(event(1853, "u-other" if variant == "other_turn" else turn, "PHONETIC", "END",
                         f"thread={thread} hit=true action={name} success={success}"))
    result = "SUPERSEDED" if variant == "superseded" else "LOCAL_SUCCESS"
    raw.append(event(1858, turn, "TURN", "END", f"result={result}"))
    steps = [voice_step(1, "把声音打开", 100, 188)]
    [row] = summarize_voice_secperf(steps, "\n".join(raw), "", enabled=True, window_sec=8)["utterances"]
    if variant != "matched":
        assert row["device_control_ms"] is row["end_to_end_control_ms"] is None
        return
    assert row["turn"] == turn and row["actual_path"] == "fast" and row["action"] == action
    assert (row["device_control_ms"], row["end_to_end_control_ms"]) == (246, 1558)
    assert "stage=PHONETIC event=END" in "\n".join(row["local_logs"]["raw_log_lines"])


def test_turn_never_borrows_unlinked_cloud_action_or_another_turn_final():
    raw = "\n".join([
        *turn_intent(300, "u-first"),
        event(490, "acm", "CLOUD", "SESSION_BOUND", "turn=u-first"),
        event(500, "-", "CLOUD", "TX_WRITTEN", "clientSessionId=acm messageType=TaskAssignment"),
        event(600, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=acm messageType=UserOutput streamStatus=Completed"),
        event(605, "u-first", "CLOUD", "PREP_HIDE_START", "plan=cloud_missing"),
        *compact_operation(610, "cloud_other", "gui_click_by_point"),
        *turn_intent(1010, "u-second", "sys_volume_up")[1:],
        *compact_operation(1260, "plan_is_2", "sys_volume_up"),
    ])
    steps = [voice_step(1, "点推荐", 100, 280), voice_step(2, "大点声", 800, 980)]
    first, second = summarize_voice_secperf(steps, raw, "", enabled=True, window_sec=8)["utterances"]
    assert first["cloud"]["wss_first_output_ms"] == 100  # raw diagnostics only
    assert first["device_control_ms"] is first["end_to_end_control_ms"] is None
    assert second["device_control_ms"] is None and second["end_to_end_control_ms"] == 280
    assert second["device_control_status"] == "no_asr_final"


def test_turn_text_uses_intent_start_and_no_asr():
    raw = "\n".join([
        event(140, "u-text", "TURN", "START", "asr=false textLen=4"),
        event(150, "u-text", "INTENT", "START", "thread=agent textLen=4"),
        event(160, "u-text", "INTENT", "END", "thread=agent matched=true actions=[sys_volume_up]"),
        *compact_operation(190, "plan_is_1", "sys_volume_up"),
    ])
    [row] = summarize_secperf(raw, [text_step(1, "调高音量", 100, 180)], text_mode=True,
                              enabled=True, window_sec=8, control_metrics=True)["utterances"]
    assert row["device_control_ms"] == 40 and row["actual_path"] == "fast"
    assert "end_to_end_control_ms" not in row


def test_turn_late_plan_is_logged_only_for_its_owner(tmp_path):
    action = compact_operation(1020, "cloud_a", "sys_volume_up")
    raw = "\n".join([
        *turn_intent(300, "u-a"),
        event(500, "u-a", "CLOUD_DISPATCH", "END", "session=acm-a sent=true"),
        event(503, "-", "CLOUD", "TX_WRITTEN", "clientSessionId=acm-a messageType=TaskAssignment"),
        *turn_intent(680, "u-b"),
        event(900, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=acm-a messageType=UserOutput"),
        event(950, "u-a", "CLOUD", "PREP_HIDE_END", "plan=cloud_a success=true"),
        *action,
    ])
    steps = [voice_step(1, "音量大点", 100, 280), voice_step(2, "热播", 600, 610)]
    summary = summarize_voice_secperf(steps, raw, "", enabled=True, window_sec=2)
    first, second = summary["utterances"]
    assert first["device_control_ms"] == 720 and first["cloud"]["wss_first_output_ms"] == 397
    assert second["device_control_ms"] is None and "cloud" not in second
    write_utterance_logs(tmp_path, steps, summary, raw, "", text_mode=False, window_sec=2, read_errors=[])
    logs = tmp_path / "utterance_logs"
    assert action[1] in (logs / "step-1.log").read_text(encoding="utf-8")
    assert action[1] not in (logs / "step-2.log").read_text(encoding="utf-8")


def test_distinct_active_turns_in_one_playback_window_are_ambiguous():
    raw = "\n".join([
        *turn_intent(300, "u-1", "sys_volume_up"),
        *compact_operation(500, "plan_is_1", "sys_volume_up"),
        *turn_intent(700, "u-2", "sys_volume_up"),
        *compact_operation(900, "plan_is_2", "sys_volume_up"),
    ])
    [row] = summarize_voice_secperf([voice_step(1, "音量大点", 100, 250)], raw, "",
                                     enabled=True, window_sec=2)["utterances"]
    assert row["status"] == "ambiguous_trace"
    assert row["device_control_ms"] is row["end_to_end_control_ms"] is None


def compact_cloud(ms, reply_session="session-1"):
    return [
        event(ms, "-", "CLOUD", "SCREENSHOT_UPLOAD_OK", "clientSessionId=session-1 fileUUID=image-1"),
        event(ms + 100, "-", "CLOUD", "TX_WRITTEN",
              "clientSessionId=session-1 fileUUID=image-1 messageType=TaskAssignment"),
        event(ms + 500, "-", "CLOUD", "RX_RECEIVED",
              f"clientSessionId={reply_session} messageType=UserOutput streamStatus=Completed"),
    ]


@pytest.mark.parametrize("text_mode", [False, True])
def test_wss_first_streamed_output_is_independent_of_status_and_action(text_mode):
    raw = "\n".join([
        *compact_intent(350, 4),
        event(460, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=s1 messageType=UserOutput"),
        event(497, "-", "CLOUD", "TX_WRITTEN",
              "clientSessionId=s1 messageType=TaskAssignment taskId= wireMessage=1 hasFileUUID=true"),
        event(510, "-", "CLOUD", "TX_WRITTEN", "clientSessionId=s1 messageType=UserInput"),
        event(600, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=s1 messageType=TaskStatusReport"),
        event(620, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=s2 messageType=UserOutput"),
        event(630, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=s1 messageType=SdkTrace"),
        event(640, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=s1 messageType=UserOutput metadata=INVALID_JSON"),
        event(1565, "s1", "CLOUD", "RX_RECEIVED",
              "clientSessionId=s1 messageType=UserOutput taskId=17_0 streamStatus=Running wireMessage=9"),
        event(1700, "-", "CLOUD", "RX_RECEIVED",
              "clientSessionId=s1 messageType=UserOutput taskId=17 streamStatus=Completed wireMessage=10"),
    ])
    step = text_step(1, "点击播放", 100, 400) if text_mode else voice_step(1, "点击播放", 100, 300)
    [row] = summarize_secperf(raw, [step], text_mode=text_mode, enabled=True, window_sec=8,
                              control_metrics=True)["utterances"]
    assert row["actual_path"] == "slow" and row["action_started_at"] is None
    cloud = row["cloud"]
    assert cloud["reply_message_type"] == "TaskStatusReport"
    assert cloud["wss_output_status"] == "measured"
    assert cloud["wss_first_output_ms"] == step["latency"]["cloud"]["wss_first_output_ms"] == 1068
    assert cloud["first_output_at"] == "2026-12-02T14:00:01.565000+08:00"


def test_wss_zero_latency_with_untraced_gateway_reply():
    raw = "\n".join([
        entry(150, "input", "返回"),
        event(300, "input", "CLOUD", "TX_WRITTEN", "clientSessionId=s1 messageType=TaskAssignment"),
        event(300, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=s1 messageType=UserOutput"),
    ])
    [row] = summarize_secperf(raw, [text_step(1, "返回", 100, 200)], text_mode=True,
                              enabled=True, window_sec=8, control_metrics=True)["utterances"]
    assert row["cloud"]["wss_first_output_ms"] == 0


@pytest.mark.parametrize(("other_session", "status"), [("s1", "ambiguous_request"), ("s2", None)])
def test_wss_ambiguous_writes_are_not_measured(other_session, status):
    raw = "\n".join([
        *compact_intent(150, 4),
        event(300, "-", "CLOUD", "TX_WRITTEN", "clientSessionId=s1 messageType=TaskAssignment"),
        event(310, "-", "CLOUD", "TX_WRITTEN", f"clientSessionId={other_session} messageType=TaskAssignment"),
        event(400, "-", "CLOUD", "RX_RECEIVED", "clientSessionId=s1 messageType=UserOutput"),
    ])
    [row] = summarize_secperf(raw, [text_step(1, "点击播放", 100, 200)], text_mode=True,
                              enabled=True, window_sec=8, control_metrics=True)["utterances"]
    assert row["cloud"].get("wss_output_status") == status
    assert "wss_first_output_ms" not in row["cloud"]


@pytest.mark.parametrize(("use_cloud", "path"), [(False, "fast"), (True, "slow")])
def test_compact_voice_uses_final_length_to_find_target_action(use_cloud, path):
    raw = [event(310, "asr-1", "ASR", "FINAL", "turn=u-first textLen=5")]
    if use_cloud:
        raw.extend([
            *compact_intent(330, 5),
            *compact_operation(350, "plan_123_0", "gui_screenshot"),
            *compact_cloud(400),
            *compact_operation(940, "cloud_volume", "sys_volume_up"),
        ])
    else:
        raw.extend([
            *compact_intent(330, 5, "[sys_volume_up]"),
            *compact_operation(940, "plan_is_123_0", "sys_volume_up"),
        ])
    steps = [voice_step(1, "调高音量", 100, 300)]
    summary = summarize_voice_secperf(steps, "\n".join(raw), "", enabled=True, window_sec=8)

    [row] = summary["utterances"]
    assert (row["action"], row["actual_path"], row["match_source"]) == ("sys_volume_up", path, "asr_final_window")
    assert row["device_control_ms"] == 630
    assert row["end_to_end_control_ms"] == 640


def test_compact_voice_final_cannot_recover_an_earlier_intent_or_a_future_one():
    raw = "\n".join([
        *compact_intent(240, 5, "[sys_volume_up]"),
        *compact_operation(280, "plan_is_1", "sys_volume_up"),
        event(310, "asr-1", "ASR", "FINAL", "turn=u-first textLen=5"),
        *compact_intent(510, 5, "[sys_volume_down]"),
        *compact_operation(535, "plan_is_2", "sys_volume_down"),
    ])
    steps = [voice_step(1, "调高音量", 100, 300), voice_step(2, "请调低音量", 500, 560)]
    first, second = summarize_voice_secperf(steps, raw, "", enabled=True, window_sec=8)["utterances"]
    assert first["status"] == "no_trace"
    assert first["action_ended_at"] is None
    assert second["action"] == "sys_volume_down"


def test_complete_utterance_log_keeps_all_window_lines_and_scopes_late_replies(tmp_path):
    first_intent = compact_intent(150, 4)
    extra_lines = [event(151 + i, "-", "VAD", "SPEECH_END", f"sample={i}") for i in range(100)]
    next_intent = compact_intent(550, 4)
    late_reply = event(720, "-", "CLOUD", "RX_RECEIVED",
                       "clientSessionId=session-1 messageType=TaskStatusReport taskStatus=TaskCompleted")
    raw = "\n".join([*first_intent, *extra_lines, *compact_cloud(251), *next_intent, late_reply])
    steps = [voice_step(1, "点击播放", 100, 250), voice_step(2, "点击收藏", 500, 600)]
    voice_line = "AISF_VOICE_TIMING: " + json.dumps({"event": "ASR_FINAL", "observed_at_ms": BASE_MS + 190})
    summary = summarize_voice_secperf(steps, raw, voice_line, enabled=True, window_sec=1)
    assert summary["utterances"][0]["action_ended_at"] is None
    write_utterance_logs(tmp_path, steps, summary, raw, voice_line, text_mode=False, window_sec=1, read_errors=[])

    first = (tmp_path / "utterance_logs" / "step-1.log").read_text(encoding="utf-8").splitlines()
    second = (tmp_path / "utterance_logs" / "step-2.log").read_text(encoding="utf-8").splitlines()
    assert all(line in first for line in [*first_intent, *extra_lines, voice_line, late_reply])
    assert next_intent[0] not in first and next_intent[0] in second
    assert extra_lines[-1] not in second and late_reply not in second


def test_compact_text_log_matches_fast_and_cloud_actions_when_trace_is_absent():
    raw = "\n".join([
        *compact_intent(150, 4, "[sys_volume_up, sys_volume_down]"),
        *compact_operation(172, "plan_is_123_1", "sys_volume_up"),
        *compact_intent(1050, 4),
        *compact_operation(1070, "plan_123_2", "gui_screenshot"),
        *compact_cloud(1200),
        *compact_operation(1720, "cloud_command", "gui_click_by_point"),
    ])
    steps = [text_step(1, "调高音量", 100, 240), text_step(2, "点击播放", 1000, 1140)]
    summary = summarize_secperf(raw, steps, text_mode=True, enabled=True, window_sec=8)

    fast, slow = summary["utterances"]
    assert summary["start_event"] == "text_broadcast_start"
    assert fast["start_event"] == "text_broadcast_start"
    assert fast["status"] == "measured"
    assert fast["start_at"] == "2026-12-02T14:00:00.100000+08:00"
    assert fast["action_started_at"] == "2026-12-02T14:00:00.172000+08:00"
    assert fast["action_ended_at"] == "2026-12-02T14:00:00.180000+08:00"
    assert fast["latency_sec"] == 0.072
    assert slow["status"] == "measured"
    assert slow["action_started_at"] == "2026-12-02T14:00:01.720000+08:00"
    assert slow["action_ended_at"] == "2026-12-02T14:00:01.728000+08:00"
    assert slow["latency_sec"] == 0.72
    assert [fast["actual_path"], slow["actual_path"]] == ["fast", "slow"]
    assert [fast["match_source"], slow["match_source"]] == ["intent_window", "intent_window"]
    assert slow["intent_started_at"] == "2026-12-02T14:00:01.050000+08:00"
    assert "cloud" not in fast
    assert slow["cloud"]["client_session_id"] == "session-1"
    assert slow["cloud"]["screenshot_status"] == "uploaded"
    assert slow["cloud"]["request_status"] == "sent_with_image"
    assert slow["cloud"]["reply_status"] == "received"
    assert slow["cloud"]["execution_status"] == "succeeded"
    assert slow["cloud"]["raw_log_lines"] == [
        *compact_intent(1050, 4),
        *compact_cloud(1200),
        *compact_operation(1720, "cloud_command", "gui_click_by_point"),
    ]


def test_reprocessing_legacy_text_timeline_preserves_broadcast_bracket():
    step = text_step(1, "调高音量", 100, 240)
    step["latency_started_at"] = step.pop("broadcast_returned_at")
    raw = "\n".join([
        *compact_intent(150, 4, "[sys_volume_up]"),
        *compact_operation(172, "plan_is_123_1", "sys_volume_up"),
    ])

    summary = summarize_secperf(raw, [step], text_mode=True, enabled=True, window_sec=8)

    assert summary["utterances"][0]["latency_sec"] == 0.072
    assert summary["utterances"][0]["status"] == "measured"


def test_compact_log_does_not_use_an_ambiguous_intent_or_an_unrelated_cloud_reply():
    raw = "\n".join([
        *compact_intent(150, 4),
        *compact_operation(164, "plan_123_2", "gui_screenshot"),
        *compact_cloud(175, reply_session="other-session"),
        *compact_operation(690, "cloud_unrelated", "gui_click_by_point"),
        *compact_intent(1040, 4, "[sys_volume_down]"),
        *compact_intent(1050, 4, "[sys_volume_up]"),
        *compact_operation(1070, "plan_is_123_3", "sys_volume_up"),
        *compact_intent(2040, 2, "[sys_volume_up]"),
        *compact_operation(2070, "plan_is_123_4", "sys_volume_up"),
    ])
    steps = [
        text_step(1, "点击播放", 100, 250),
        text_step(2, "调高音量", 1000, 1150),
        text_step(3, "调高音量", 2000, 2150),
    ]
    summary = summarize_secperf(raw, steps, text_mode=True, enabled=True, window_sec=8)

    assert [row["status"] for row in summary["utterances"]] == ["no_action", "ambiguous_trace", "no_trace"]
    assert all(row["action_started_at"] is None for row in summary["utterances"])
    assert summary["utterances"][0]["cloud"]["reply_status"] == "not_observed"
    assert summary["utterances"][0]["cloud"]["wss_output_status"] == "no_output"
    assert summary["utterances"][0]["cloud"]["execution_status"] == "not_observed"
    raw_log = "\n".join(summary["utterances"][0]["cloud"]["raw_log_lines"])
    assert "other-session" not in raw_log
    assert "cloud_unrelated" not in raw_log


def test_failed_upload_can_send_without_image_and_run_cloud_action():
    raw = "\n".join([
        *compact_intent(150, 4),
        event(200, "-", "CLOUD", "SCREENSHOT_UPLOAD_FAILED",
              "clientSessionId=slow-1 reason=UPLOAD_TRANSPORT_NETWORK jpegBytes=93634"),
        event(225, "-", "CLOUD", "TX_WRITTEN",
              "clientSessionId=slow-1 messageType=TaskAssignment fileUUID=-"),
        event(400, "-", "CLOUD", "RX_RECEIVED",
              "clientSessionId=slow-1 messageType=UserOutput streamStatus=Running taskId=cloud-1"),
        event(500, "-", "CLOUD", "RX_RECEIVED",
              "clientSessionId=slow-1 messageType=UserOutput streamStatus=Completed taskId=cloud-1"),
        *[line.replace("thread=agent", "thread=cloud-executor")
          for line in compact_operation(530, "cloud_command", "sys_volume_up")],
    ]).replace("plan=cloud_command success=true", "plan=cloud_command success=false")
    [row] = summarize_secperf(
        raw, [text_step(1, "调高音量", 100, 250)], text_mode=True, enabled=True, window_sec=8,
    )["utterances"]

    assert row["actual_path"] == "slow"
    assert row["action_started_at"] == "2026-12-02T14:00:00.530000+08:00"
    assert row["action_ended_at"] == "2026-12-02T14:00:00.538000+08:00"
    cloud = row["cloud"]
    assert cloud["screenshot_status"] == "failed"
    assert cloud["screenshot_reason"] == "UPLOAD_TRANSPORT_NETWORK"
    assert cloud["screenshot_bytes"] == 93634
    assert cloud["request_status"] == "sent_without_image"
    assert cloud["reply_status"] == "received"
    assert cloud["reply_at"] == "2026-12-02T14:00:00.400000+08:00"
    assert cloud["execution_status"] == "failed"


def test_late_business_reply_uses_its_session_without_borrowing_an_older_plan():
    raw = "\n".join([
        *compact_intent(150, 4),
        event(190, "-", "CLOUD", "SCREENSHOT_UPLOAD_NOT_STARTED",
              "clientSessionId=slow-1 reason=CAPTURE_RETURNED_WITHOUT_POST"),
        *compact_operation(200, "cloud_previous", "sys_volume_up"),
        event(225, "-", "CLOUD", "TX_WRITTEN",
              "clientSessionId=slow-1 messageType=TaskAssignment fileUUID=-"),
        *compact_intent(550, 4),
        event(585, "-", "CLOUD", "SESSION_UNAVAILABLE", "thread=agent"),
        event(700, "-", "CLOUD", "RX_RECEIVED",
              "clientSessionId=slow-1 messageType=UserOutput streamStatus=-"),
    ])
    first, second = summarize_secperf(
        raw, [text_step(1, "点击播放", 100, 250), text_step(2, "点击收藏", 500, 600)],
        text_mode=True, enabled=True, window_sec=8,
    )["utterances"]

    assert first["cloud"]["screenshot_status"] == "not_started"
    assert first["cloud"]["request_status"] == "sent_without_image"
    assert first["cloud"]["reply_status"] == "received"
    assert first["cloud"]["wss_first_output_ms"] == 475
    assert first["cloud"]["execution_status"] == "not_observed"
    assert first["action_started_at"] is None
    assert second["cloud"]["session_status"] == "unavailable"
    assert second["cloud"]["reply_status"] == "not_observed"
    first_intent = compact_intent(150, 4)
    assert first["cloud"]["raw_log_lines"] == [
        line for line in raw.splitlines() if line in first_intent or "clientSessionId=slow-1" in line
    ]
    assert "SESSION_UNAVAILABLE" in second["cloud"]["raw_log_lines"][-1]


def test_cloud_task_completion_and_an_unverified_file_reference_are_independent():
    raw = "\n".join([
        *compact_intent(150, 4),
        event(200, "-", "CLOUD", "SCREENSHOT_UPLOAD_OK", "clientSessionId=slow-1 fileUUID=image-1"),
        event(240, "-", "CLOUD", "TX_WRITTEN",
              "clientSessionId=slow-1 messageType=TaskAssignment fileUUID=image-2"),
        event(400, "-", "CLOUD", "RX_RECEIVED",
              "clientSessionId=slow-1 messageType=TaskStatusReport taskStatus=TaskCompleted"),
    ])
    [row] = summarize_secperf(
        raw, [text_step(1, "点击播放", 100, 250)], text_mode=True, enabled=True, window_sec=8,
    )["utterances"]

    assert row["cloud"]["screenshot_status"] == "uploaded"
    assert row["cloud"]["request_status"] == "sent_image_unverified"
    assert row["cloud"]["reply_status"] == "received"
    assert row["cloud"]["wss_output_status"] == "status_only"
    assert "wss_first_output_ms" not in row["cloud"]
    assert row["cloud"]["execution_status"] == "not_observed"
    assert row["actual_path"] == "slow"
    assert row["action_ended_at"] is None


def test_raw_cloud_log_keeps_order_and_bounds_streaming_records():
    intent = compact_intent(150, 4)
    cloud = compact_cloud(200)
    # A device log can contain an original timestamp in a different zone.
    cloud[0] = cloud[0].replace("14:00:00.200000+08:00", "06:00:00.200000+00:00")
    streaming = [
        event(
            ms, "-", "CLOUD", "RX_RECEIVED",
            "clientSessionId=session-1 messageType=UserOutput streamStatus=Running",
        )
        for ms in range(320, 420)
    ]
    actions = compact_operation(750, "cloud_command", "gui_click_by_point")
    other_action = event(751, "-", "ACTION", "END", "thread=other seq=0 action=sys_volume_up")
    all_lines = [*intent, *cloud[:2], *streaming, cloud[-1], *actions[:2], other_action, *actions[2:]]
    [row] = summarize_secperf(
        "\n".join(all_lines), [text_step(1, "点击播放", 100, 250)],
        text_mode=True, enabled=True, window_sec=8,
    )["utterances"]

    evidence = row["cloud"]
    logs = evidence["raw_log_lines"]
    assert logs[:4] == [*intent, *cloud[:2]]
    assert logs[-len(actions):] == actions
    assert other_action not in logs
    assert len(logs) == 64
    assert evidence["raw_log_omitted"] == len(all_lines) - len(logs) - 1
    assert evidence["screenshot_at"] == "2026-12-02T14:00:00.200000+08:00"
