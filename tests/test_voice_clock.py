import json
from datetime import datetime

from echo_eval.judge.dialogue_links import device_ms
from echo_eval.runner.dialogue_voice import observation_ms
from echo_eval.runner.voice_capture import timing_event


def wire(run, seq, name, ms=35, day="11-17"):
    row = dict(version=2, run=run, record_seq=seq, event=name, time_basis="monotonic_anchor",
               time=f"2026-{day} 12:10:00.000 +08:00",
               emitted_time=f"2026-12-17 12:10:{ms//1000:02d}.{ms%1000:03d} +08:00")
    return timing_event("AISF_VOICE_TIMING: " + json.dumps(row))


def test_sdk_anchor_jump_preserves_elapsed_time_and_raw_evidence():
    run = "test-s50-reboot"
    wake = wire(run, 1, "WAKE_REQUESTED")
    for _ in range(3):
        assert device_ms(wire(run, 1, "WAKE_REQUESTED")) is None
    assert device_ms(wire(run, 2, "WAKE_ACCEPTED")) is None
    assert device_ms(wake) is None
    audio = wire(run, 3, "AUDIO_FIRST_SENT", 33)
    output = wire(run, 4, "TTS_FIRST_OUTPUT", 1733)
    assert output["time"].startswith("2026-11-17")
    assert output["clock_offset_ms"] == 30*86400000 + 33
    expected = round(datetime.fromisoformat("2026-12-17 12:10:00.033+08:00").timestamp()*1000)
    assert observation_ms(output) == device_ms(output) == device_ms(audio) == expected
    assert device_ms(wire("another-process", 5, "TTS_FIRST_OUTPUT", 200)) is None
    assert device_ms(wire(run, 6, "TTS_TEXT", 38000)) is None
    normal = wire(run, 7, "ASR_FIRST_TEXT", day="12-17")
    assert "clock_offset_ms" not in normal and device_ms(normal) == expected - 33


def test_unreliable_clock_does_not_create_month_long_segments():
    for i, ms in enumerate((50, 1500, 3700)):
        assert device_ms(wire("spread", i, "ASR_FINAL", ms)) is None
    assert device_ms({"time":"bad"}) is None
