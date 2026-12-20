from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
import json
import subprocess
import wave

import pytest

from echo_eval.runner import dialogue_voice, voiceprint as vp


def cases(*voices):
    return [SimpleNamespace(case_id=str(n), rounds=[SimpleNamespace(
        turn=1, input_text="测试", source_row=n+1, metadata={"reference_voice": name})])
        for n, name in enumerate(voices, 1)]


def wav(root, name="alice", length=160000, sample=1):
    with wave.open(str(root / (name + ".wav")), "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(bytes([sample, 0])*length)


def test_reference_selection(tmp_path):
    wav(tmp_path)
    rows = cases("alice", "alice")
    rows[1].rounds[0].metadata = {"speaker_id": "alice"}
    profiles = vp.samples(rows, tmp_path)
    assert len(profiles) == 1 and len(next(iter(profiles.values()))[1]) == 320000
    for bad in ("", "absent", "../alice", "C:alice", "foo\\alice"):
        with pytest.raises(ValueError):
            vp.samples(cases(bad), tmp_path)
    wav(tmp_path, "other")
    with pytest.raises(ValueError, match="重复"):
        vp.samples(cases("alice", "other"), tmp_path)
    for kwargs in ({"length": 159999}, {"sample": 0}):
        wav(tmp_path, **kwargs)
        with pytest.raises(ValueError):
            vp.samples(rows, tmp_path)


def test_command_uses_stdin_and_redacts_sdk_details(monkeypatch, capsys):
    run = Mock(return_value=SimpleNamespace(returncode=1, stdout=b"private\nENROLL NONE 201 0\nFAIL ExecutionException\n"))
    monkeypatch.setattr(subprocess, "run", run)
    device = vp.S50(SimpleNamespace(serial="device", adb_bin="adb"))
    with pytest.raises(RuntimeError, match="本机保存") as err:
        device.transfer("test", b"private")
    assert "private" not in str(err.value) + capsys.readouterr().out + str(run.call_args.args)
    assert run.call_args.kwargs["input"].strip() == b"cHJpdmF0ZQ=="


@pytest.fixture
def fake(monkeypatch):
    d = Mock()
    d.idle.return_value = True
    d.identity.return_value = "device"
    d.aliases = ()
    d.enabled = False
    d.cache = set()
    d.steps = []

    def stage(alias, pcm):
        assert len(pcm) == 320000
        fresh = alias not in d.cache
        d.cache.add(alias)
        return fresh

    def state(action="status"):
        if action.startswith("select "):
            _, on, *aliases = action.split()
            d.aliases = tuple(aliases)
            d.steps.append(d.aliases)
            d.enabled = on == "on"
        return vp.State(d.enabled, len(d.aliases), len(d.aliases) if d.enabled else 0, d.aliases)
    d.state.side_effect = state
    d.stage.side_effect = stage
    monkeypatch.setattr(vp.S50, "installed", lambda self: nullcontext(d))
    return d


@pytest.mark.parametrize("strategy,sizes,order", [
    ("balanced", [2, 2], ["1", "2", "4", "6", "3", "5"]),
    ("three-first", [3, 1], ["1", "2", "3", "4", "6", "5"]),
])
def test_group_switch_and_restoration(strategy, sizes, order, tmp_path, fake):
    for n, name in enumerate("abcd", 1):
        wav(tmp_path, name, sample=n)
    rows = cases("a", "b", "c", "a", "d", "b")
    rows[0].rounds.append(rows[0].rounds[0])
    groups = vp.plan_groups(rows, strategy)
    assert list(map(len, groups)) == sizes
    ordered = vp.grouped(rows, groups)
    assert [c.case_id for c in ordered] == order
    marker = tmp_path / "voiceprint.pending"
    report = {}
    initial = ("Echo" + "0" * 16,)
    fake.aliases = initial
    with vp.prepare(None, ordered, tmp_path, report, marker, groups=groups) as activate:
        for case in ordered:
            activate(case)
            assert marker.exists() and fake.enabled
    assert not marker.exists() and report["restored"]
    assert list(map(len, fake.steps)) == sizes + [1]
    assert fake.aliases == initial and not fake.enabled
    assert fake.restart.call_count == 3
    assert report["registered"] == 4 and report["groups"] == 2


def test_enroll_once_and_restore_after_exception(tmp_path, fake):
    wav(tmp_path)
    marker = tmp_path / "voiceprint.pending"
    report = {}
    rows = cases("alice", "alice")
    with pytest.raises(OSError, match="capture"):
        with vp.prepare(None, rows, tmp_path, report, marker) as activate:
            activate(rows[0])
            assert marker.exists() and fake.enabled
            raise OSError("capture")
    assert not fake.enabled and not marker.exists() and report["restored"]
    assert fake.stage.call_count == 1
    assert fake.restart.call_count == 2
    fake.aliases = tuple(fake.cache)
    fake.enabled = True
    with vp.prepare(None, rows, tmp_path, report, marker) as activate:
        activate(rows[0])
    assert fake.enabled and report["reused"] == 1 and report["registered"] == 0


def test_unrelated_member_and_failed_registration_block_capture(tmp_path, fake):
    wav(tmp_path)
    fake.state.side_effect = [vp.State(False, 1, 0, ())]
    with pytest.raises(RuntimeError, match="其他成员"):
        with vp.prepare(None, cases("alice"), tmp_path, {}):
            pytest.fail()
    fake.state.side_effect = [vp.State(False, 0, 0, ())] * 2
    fake.stage.side_effect = RuntimeError("reject")
    with pytest.raises(RuntimeError, match="reject"):
        with vp.prepare(None, cases("alice"), tmp_path, {}):
            pytest.fail()
    fake.restart.assert_not_called()


def test_interruption_recovery_checks_device_identity(tmp_path, fake):
    marker = tmp_path / "voiceprint.pending"
    marker.write_text(json.dumps(dict(identity="wrong")))
    with pytest.raises(RuntimeError, match="不一致"):
        vp.restore_interrupted(None, marker)
    fake.restart.assert_not_called()
    fake.enabled = True
    marker.write_text(json.dumps(dict(identity="device", aliases=[], enabled=False)))
    vp.restore_interrupted(None, marker)
    assert not fake.enabled and not marker.exists()


def test_runner_does_not_wake_on_missing_reference(monkeypatch, tmp_path):
    data = tmp_path / "cases.csv"
    data.write_text("id,turn,expected_text,reference_voice,audio_path\n1,1,hello,alice,input.wav\n")
    wav(tmp_path, "input")
    monkeypatch.setattr(dialogue_voice, "connected_adb", lambda a: None)
    monkeypatch.setattr(dialogue_voice, "check_input_effects", Mock())
    monkeypatch.setattr(dialogue_voice, "capture_case", Mock(side_effect=AssertionError()))
    args = SimpleNamespace(excel=data, audio_dir=tmp_path, output=tmp_path, case_id=None,
                           no_quality=True, voiceprint_dir=tmp_path)
    assert dialogue_voice.run(args) == 2
    result = json.loads(next(tmp_path.glob("voice-*/summary.json")).read_bytes())
    assert result["played_rounds"] == 0 and "声纹" in result["stop_reason"]


@pytest.mark.parametrize("fail_second", [False, True])
def test_batch_switches_only_between_groups(monkeypatch, tmp_path, fake, fail_second):
    data = tmp_path / "cases.csv"
    data.write_text("id,turn,expected_text,reference_voice,audio_path\n" + "".join(
        f"{n},1,hello,{name},input.wav\n" for n, name in enumerate("abcad", 1)))
    wav(tmp_path, "input")
    for n, name in enumerate("abcd", 1):
        wav(tmp_path, name, sample=n)
    monitor = Mock(items=[])
    monitor.mark.return_value = 0
    monitor.wait_ready.return_value = {"status": "已就绪"}
    monkeypatch.setattr(dialogue_voice, "WakeMonitor", lambda *_: nullcontext(monitor))
    monkeypatch.setattr(dialogue_voice, "connected_adb", lambda a: None)
    monkeypatch.setattr(dialogue_voice, "check_input_effects", Mock())
    played = []

    def capture(args, case, index, directory, seen, strict, before_wake, **kw):
        before_wake()
        assert fake.enabled and len(fake.aliases) == 2
        played.append((case.case_id, len(fake.steps)))
        return dict(outcome="reply_output_logged", question_playback_completed=True)

    monkeypatch.setattr(dialogue_voice, "capture_case", capture)
    if fail_second:
        fake.restart.side_effect = [None, RuntimeError("切组失败"), None]
    args = SimpleNamespace(excel=data, audio_dir=tmp_path, output=tmp_path, case_id=None,
                           no_quality=True, voiceprint_dir=tmp_path)
    assert dialogue_voice.run(args) == (2 if fail_second else 0)
    assert played == [("1", 1), ("2", 1), ("4", 1)] + ([] if fail_second else [("3", 2), ("5", 2)])
    assert not fake.enabled and not fake.aliases and fake.restart.call_count == 3
    result = json.loads(next(tmp_path.glob("voice-*/summary.json")).read_bytes())
    if fail_second:
        assert "切组失败" in result["stop_reason"] and result["remaining_case_ids"] == ["3", "5"]
    else:
        assert result["results"][2]["wake_handover"]["voiceprint_group_changed"]
