import json
from urllib.error import URLError

from echo_eval.cloud_agent import case_rows
from echo_eval.dialogue_log import original_lines


def line(event):
    return b"12-17 18:01:02.003  121  242 I AISF_VOICE_TIMING: " + json.dumps(
        event, ensure_ascii=False).encode() + b"\r\n"


def test_main_dialogue_original_lines(tmp_path):
    folder = tmp_path / "captures" / "1"
    d = folder / "turn-2"
    d.mkdir(parents=True)
    final = dict(event="ASR_FINAL", run="a", record_seq=3, session_id="s", request_id="r",
                 generation=2, utterance=1, text="识别内容")
    late = dict(final, event="TTS_TEXT", record_seq=4, text="回答")
    timeline = d / "timeline.json"
    timeline.write_text(json.dumps([dict(final, clock_offset_ms=100)]))
    assert not original_lines(timeline)
    raw = [dict(final, text="错误"), final, final, dict(late, session_id="elsewhere"),
           dict(late, utterance=2), dict(late, token="secret"), dict(late, text={"other": 1}),
           dict(late, event="TTS_TEXT_PROGRESS"), late]
    (d / "s50-timing.log").write_bytes(b"system log\n" + b"".join(map(line, raw)))
    expected = line(final) + line(late)
    assert original_lines(timeline) == expected
    uploaded = {}

    class Client:
        def upload(self, job, case_id, name, file):
            uploaded[name] = file.read_bytes()

    progress = {"cases": [dict(case_id="46", status="passed", run_dir=str(folder))]}
    case_rows(Client(), {"taskType": "wake"}, tmp_path, progress, set())
    assert not uploaded
    job = {"taskType": "dialogue-voice"}
    case_rows(Client(), job, tmp_path, progress, set())
    assert uploaded == {"turn-2/timeline.json": timeline.read_bytes(), "turn-2/s50-events.log": expected}

    class OldServer:
        def upload(self, job, case_id, name, file):
            if name.endswith(".log"):
                raise URLError("unsupported")

    assert case_rows(OldServer(), job, tmp_path, progress, set())[0]["passed"] is True
