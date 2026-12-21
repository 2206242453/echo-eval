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
    for kwargs in ({"length": 127999}, {"sample": 0}):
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
    d.capacity.return_value = 3
    d.identity.return_value = "device"
    d.aliases = ()
    d.enabled = False
    d.cache = set()
    d.steps = []

    def stage(alias, pcm, key=None):
        assert len(pcm) == 320000
        fresh = alias not in d.cache
        d.cache.add(alias)
        return fresh

    def state(action="status"):
        if action.startswith("sets "):
            _, keys, action = action.split(" ", 2)
            assert all(k.startswith("Set") for k in keys.split(","))
        if action.startswith(("activate ", "select ")):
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


@pytest.mark.parametrize("frames", [128000, 143680, 159999, 160000, 168000])
def test_real_duration_is_preserved_up_to_target(tmp_path, frames):
    wav(tmp_path, length=frames)
    alias, pcm = vp.samples(cases("alice"), tmp_path)["alice"]
    assert len(pcm) == min(frames, 160000) * 2
    device = vp.S50(None)
    device.command = "run "
    device.transfer = Mock(return_value="PROFILE SAVED")
    assert device.stage(alias, pcm)
    device.transfer.assert_called_once_with(f"run stage {alias} {len(pcm)}", pcm, timeout=100)


@pytest.mark.parametrize("language,expected", [("en-US", []), ("ar_EG", ["ar-EG", "en-US"])])
def test_site_language_switch_and_restore(tmp_path, fake, language, expected):
    wav(tmp_path)
    rows = cases("alice")
    rows[0].rounds[0].metadata["language"] = language
    fake.check_site.return_value = "en-US"
    marker = tmp_path / "pending"
    report = {}
    with vp.prepare(None, rows, tmp_path, report, marker) as activate:
        activate(rows[0])
        assert json.loads(marker.read_bytes())["locale"] == ("en-US" if expected else None)
    assert [c.args[0] for c in fake.set_locale.call_args_list] == expected
    assert not marker.exists() and report["restored"] and report["language"] == language[:2]


def test_language_recovery_when_registration_fails(tmp_path, fake):
    wav(tmp_path)
    rows = cases("alice")
    rows[0].rounds[0].metadata["language"] = "ar"
    fake.check_site.return_value = "en-US"
    fake.stage.side_effect = RuntimeError("gateway")
    report = {}
    with pytest.raises(RuntimeError, match="gateway"):
        with vp.prepare(None, rows, tmp_path, report):
            pytest.fail()
    assert [c.args[0] for c in fake.set_locale.call_args_list] == ["ar-EG", "en-US"]
    assert report["registration_pending"] and report["restored"]
    assert not fake.enabled and not fake.aliases


def test_english_plan_and_mixed_language_rejection():
    rows = cases(*(f"p{i:03d}" for i in range(17)))
    assert [len(g) for g in vp.plan_groups(rows)] == [17]
    assert [len(g) for g in vp.plan_groups(rows, capacity=3)] == [3, 3, 3, 3, 3, 2]
    for item in rows:
        item.rounds[0].metadata["language"] = "en"
    rows[-1].rounds[0].metadata["language"] = "ar"
    with pytest.raises(ValueError, match="语言"):
        vp.batch_language(rows)


def test_failed_language_restore_still_disables_group_and_keeps_journal(tmp_path, fake):
    marker = tmp_path / "voiceprint.pending"
    marker.write_text(json.dumps(dict(identity="device", aliases=[], enabled=False, locale="en-US")))
    fake.set_locale.side_effect = RuntimeError("locale")
    fake.enabled = True
    with pytest.raises(RuntimeError, match="locale"):
        vp.restore_interrupted(None, marker)
    assert marker.exists() and not fake.enabled


def test_egypt_restart_requires_desktop_and_connection(monkeypatch):
    adb = Mock()
    device = vp.S50(adb)
    device.transfer = Mock()
    device.command = "test "
    device.idle = Mock(side_effect=[False, True])
    monkeypatch.setattr(vp.time, "sleep", Mock())
    monkeypatch.setattr(dialogue_voice, "dialogue_component", lambda _: "test.EgyptUiInstrumentation")
    device.restart()
    assert any("LANUCHER_SHOW" in c.args[0] for c in adb.shell.call_args_list)
    assert device.idle.call_count == 2 and all(c.kwargs["connected"] for c in device.idle.call_args_list)


def test_site_must_match_main_apk_and_instrumentation(monkeypatch):
    adb = Mock()
    adb.shell.return_value.stdout = "versionName=example-egypt"
    device = vp.S50(adb)
    device.locale = Mock(return_value="en-US")
    monkeypatch.setattr(dialogue_voice, "dialogue_component", lambda _: "test.EgyptUiInstrumentation")
    assert device.check_site("ar") == "en-US"
    with pytest.raises(RuntimeError, match="站点"):
        device.check_site("zh")
    adb.shell.return_value.stdout = "versionName=example"
    with pytest.raises(RuntimeError, match="站点"):
        device.check_site("en")


def test_import_selects_only_dedicated_references(tmp_path):
    from echo_eval.cases.voiceprint_import import export
    from zipfile import ZipFile
    dataset, source = tmp_path / "data.zip", tmp_path / "source.zip"
    dest = tmp_path / "out"
    wav(tmp_path, length=143680)
    with ZipFile(dataset, "w") as z:
        z.writestr("cases.csv", "id,turn,expected_text,speaker_id\n1,1,hello,alice\n")
    with ZipFile(source, "w") as z:
        z.write(tmp_path / "alice.wav", "audio/alice.wav")
    with pytest.raises(ValueError, match="参考音"):
        export(dataset, source, dest)
    with ZipFile(source, "a") as z:
        z.write(tmp_path / "alice.wav", "voiceprints/alice_orig_v1.wav")
    assert export(dataset, source, dest) == export(dataset, source, dest) == 1
    assert len(vp.samples(cases("alice"), dest)["alice"][1]) == 287360
    wav(dest, sample=2)
    with pytest.raises(ValueError, match="已有不同"):
        export(dataset, source, dest)


def test_binding_limit_includes_json_delimiters():
    names = [("a", "b", "c")]
    limit = 48 * 1024
    assert vp.binding_groups(names, {"a": 4, "b": limit - 7, "c": 4}) == (
        [("a", "b"), ("c",)], [limit, 6])
    assert vp.binding_groups(names, {"a": 4, "b": limit - 6, "c": 4})[0] == [("a",), ("b",), ("c",)]
    for missing in [0, limit - 1]:
        with pytest.raises(ValueError, match="48 KiB"):
            vp.binding_groups([("a",)], {"a": missing})


@pytest.mark.parametrize("count,size,expected", [
    (4, 5572, [4]), (9, 5572, [8, 1]), (32, 5572, [8] * 4),
    (32, 500, [32]), (33, 500, [17, 16]),
])
def test_native_archive_and_cloud_binding_separate(tmp_path, fake, count, size, expected):
    rows = cases(*(f"voice{i}" for i in range(count)))
    for i in range(count):
        wav(tmp_path, f"voice{i}", sample=i+1)
    fake.capacity.return_value = 32
    fake.sizes.side_effect = lambda key: {name: size for name in fake.cache}
    marker = tmp_path / "voiceprint.pending"
    plan, report = [], {}
    with vp.prepare(None, rows, tmp_path, report, marker, on_plan=plan.extend) as activate:
        assert list(map(len, plan)) == expected
        assert max(report["binding_bytes"]) <= vp.MAX_BINDING_BYTES
        for row in rows:
            activate(row)
        assert [len(g) for g in fake.steps] == expected
        assert len(json.loads(marker.read_text())["archives"]) == (2 if count > 32 else 1)
    assert report["restored"] and not marker.exists() and not fake.enabled
    assert len({c.args[2] for c in fake.stage.call_args_list}) == len(report["archive_sizes"])


def test_malformed_metadata_is_not_treated_as_legacy_or_zero_bytes(tmp_path, fake):
    device = vp.S50(None)
    device.command = "test "
    device.transfer = Mock(return_value="CAPACITY 32\r\n")
    assert device.capacity() == 32
    device.transfer.return_value = "unavailable"
    with pytest.raises(RuntimeError, match="容量"):
        device.capacity()
    fake.capacity.return_value = 32
    fake.sizes.return_value = {}
    wav(tmp_path)
    with pytest.raises(ValueError, match="编码"):
        with vp.prepare(None, cases("alice"), tmp_path, {}):
            pytest.fail()
    fake.restart.assert_not_called()
