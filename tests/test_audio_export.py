import json
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
import wave

from echo_eval.runner.audio_export import export_audio


def wav(sample):
    buffer = BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 1, 8000, 0, "NONE", ""))
        stream.writeframes(bytes([sample]) * 80)
    return buffer.getvalue()


def capture(directory, case_id, **data):
    (directory / "steps").mkdir(parents=True)
    row = {"case_id": case_id, "run_dir": str(directory)}
    (directory / "case.json").write_text(json.dumps({"case_id": case_id, **data}), encoding="utf-8")
    return row


def test_export_captured_wavs_by_round_not_step(tmp_path):
    directory = tmp_path / "attempt2"
    row = capture(directory, "秒控-002", steps=[{"round_index": t} for t in [1, 4, 4, 6]])
    for i in [1, 2, 3]:
        (directory / "steps" / f"step_{i:02d}.wav").write_bytes(wav(i))
    for name in ["wake.wav", "wake_1.wav", "microphone.wav", "step_00.wav", "step_04.wav"]:
        (directory / "steps" / name).write_bytes(b"" if name == "step_04.wav" else wav(99))
    (directory / "mos_audio").mkdir()
    (directory / "mos_audio/step_01.wav").write_bytes(wav(98))
    dest = tmp_path / "out.zip"
    assert export_audio([row], tmp_path, dest) == {"count": 3, "missing": 1}
    with ZipFile(dest) as archive:
        assert archive.namelist() == ["秒控-002_1.wav", "秒控-002_4.wav", "同名音频_2/秒控-002_4.wav"]
        assert [archive.read(name) for name in archive.namelist()] == [wav(1), wav(2), wav(3)]


def test_export_legacy_rounds_and_sanitized_ids(tmp_path):
    first = capture(tmp_path / "one", "A/B", steps=[{}, {}])
    (tmp_path / "one/timeline.json").write_text('{"steps":[{"index":2,"round_index":7}]}')
    second = capture(tmp_path / "two", "A:B", rounds=[{"round_index": 7, "utterances": ["x"]}])
    third = capture(tmp_path / "three", "../历史")
    for case, step in [("one", 2), ("two", 1), ("three", 101)]:
        (tmp_path / case / "steps" / f"step_{step:02d}.wav").write_bytes(wav(step))
    dest = tmp_path / "out.zip"
    assert export_audio([first, second, third], tmp_path, dest) == {"count": 3, "missing": 1}
    with ZipFile(dest) as archive:
        assert archive.namelist() == ["A_B_7.wav", "同名音频_2/A_B_7.wav", "_历史_101.wav"]
        assert all(not Path(name).is_absolute() and ".." not in Path(name).parts for name in archive.namelist())


def test_skips_other_jobs_text_mode_mismatched_and_cleaned_captures(tmp_path):
    root = tmp_path / "job"
    cases = [capture(tmp_path / "outside", "outside"), capture(root / "text", "text", input_mode="text"),
             capture(root / "other", "other")]
    for row in cases:
        (Path(row["run_dir"]) / "steps/step_01.wav").write_bytes(wav(7))
    cases[2]["case_id"] = "stale"
    cases.append(capture(root / "cleaned", "cleaned", steps=[{"round_index": 1}]))
    (root / "cleaned/steps").rmdir()
    cases.append({"case_id": "pending"})
    dest = tmp_path / "out.zip"
    assert export_audio(cases, root, dest) == {"count": 0, "missing": 1}
    with ZipFile(dest) as archive:
        assert archive.namelist() == []


def test_dialogue_exports_only_recorded_question_turns_from_snapshot(tmp_path):
    package = tmp_path / "source.zip"
    with ZipFile(package, "w") as source:
        source.writestr("folder/cases.csv", "id,turn,expected_text,audio_path\n"
                        "A,1,first,one.wav\nA,3,next,three.wav\nA,4,not started,four.wav\n"
                        "B,8,single,two.wav\nC,1,unselected,one.wav\nD,1,empty,one.wav\n")
        for i, name in enumerate(["one", "two", "three", "four"], 1):
            source.writestr(f"audio/{name}.wav", wav(i))
    cases = []
    for key, info in [("A", {"rounds": [{"turn": 1}, {"turn": 3}]}), ("B", {"turn": 8}), ("D", {"rounds": []})]:
        cases.append(capture(tmp_path / key, key))
        (tmp_path / key / "voice.json").write_text(json.dumps({"case_id": key, **info}))
        (tmp_path / key / "steps/microphone.wav").write_bytes(wav(99))
    dest = tmp_path / "out.zip"
    assert export_audio(cases, tmp_path, dest, package) == {"count": 3, "missing": 0}
    with ZipFile(dest) as archive:
        assert archive.namelist() == ["A_1.wav", "A_3.wav", "B_8.wav"]
        assert [archive.read(name) for name in archive.namelist()] == [wav(1), wav(3), wav(2)]
