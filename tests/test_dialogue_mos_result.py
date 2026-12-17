import io
import json
import wave

import pytest

from echo_eval.judge import dialogue_quality as quality
from echo_eval.judge.dialogue_mos_gateway import response_text
from echo_eval.judge.dialogue_mos_result import FORMAT_REMINDER
from echo_eval.judge.dialogue_table import note_for


MODEL = dict(api_format="dashscope", model_id="test")
VALID = '{"score":4.5,"reason":"清晰自然"}'


def clip(active=20):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", ""))
        out.writeframes(bytes(3200) + b"\x00\x02\x00\xfe" * (80 * active) + bytes(3200))
    return buf.getvalue()


AUDIO = clip()
NULL = '{"score":null,"reason":"private"}'


def run(monkeypatch, *responses, wav=AUDIO):
    calls = []

    def submit(model, prompt, audio):
        calls.append((prompt, audio))
        return responses[len(calls)-1]

    monkeypatch.setattr(quality, "submit_audio", submit)
    result = quality.evaluate("mos", MODEL, {}, {}, wav)
    assert result["attempts"] == len(calls) == len(responses)
    assert all(audio == wav for prompt, audio in calls)
    assert FORMAT_REMINDER not in calls[0][0]
    if len(calls) > 1:
        if responses[0] == NULL:
            assert calls[0] == calls[1]
        else:
            assert FORMAT_REMINDER in calls[1][0]
    note = note_for(dict(asr={}, mos=result, timing={}, text={"status":"scored"}))
    assert "private" not in json.dumps(result) + note
    return result, note


@pytest.mark.parametrize("response", [VALID, '\ufeff```JSON\n{"score":" 4.5 ","reason":"清晰自然"}\n```'])
def test_score_with_numeric_string_or_number(monkeypatch, response):
    for content in (response, [{"text":response[:4]}, {"text":response[4:]}]):
        text = response_text({"output":{"choices":[{"message":{"content":content}}]}})
        result, note = run(monkeypatch, text)
        assert result["score"] == 4.5 and "补试" not in note


@pytest.mark.parametrize("bad,code", [
    ("", "empty"), ('{"private":', "format"), ('{"reason":"private"}', "missing_score"),
    ('{"score":4,"reason":"  "}', "missing_reason")
])
def test_retry_only_format_then_cache(monkeypatch, bad, code):
    result, note = run(monkeypatch, bad, VALID)
    assert result["score"] == 4.5 and result["mos_retry"] == code
    assert "已补试并取得评分" in note
    assert quality.evaluate("mos", MODEL, {}, result, AUDIO) == result


def test_mos_retry_stops_and_preserves_both_causes(monkeypatch):
    result, note = run(monkeypatch, "private", '{"score":5}')
    assert result["status"] == "error" and "score" not in result
    assert result["error_code"] == "missing_reason" and result["mos_retry"] == "format"
    assert "格式" in note and "缺少听感依据" in note


@pytest.mark.parametrize("token", ["true", "0", "6", "NaN", "Infinity", '"5分"', '"4/5"'])
def test_no_regrade_of_explicit_rejection_or_invalid_score(monkeypatch, token):
    r, note = run(monkeypatch, '{"score":'+token+',"reason":"private"}')
    assert r["error_code"] == "invalid_score"
    assert "score" not in r and r["reason"] in note


@pytest.mark.parametrize("text", ['{"score":5,"score":1,"reason":"private"}', VALID+VALID])
def test_ambiguous_results_not_accepted(monkeypatch, text):
    r, _ = run(monkeypatch, text)
    assert "score" not in r and r["error_code"] == "duplicate"


def test_network_and_format_share_attempt_limit(monkeypatch):
    calls = []
    def submit(*args):
        calls.append(args)
        if len(calls) < 3:
            raise quality.JudgeClientError("network") from TimeoutError()
        return ""
    monkeypatch.setattr(quality, "submit_audio", submit)
    monkeypatch.setattr(quality.time, "sleep", lambda _: None)
    r = quality.evaluate("mos", MODEL, {}, {}, b"RIFF")
    assert r["error_code"] == "empty" and r["attempts"] == len(calls) == 3
    assert "mos_retry" not in r


def test_session_format_unchanged(monkeypatch):
    monkeypatch.setattr(quality, "submit_audio", lambda *args: VALID)
    result = quality.evaluate("e2e_mos", MODEL, {}, {}, (b"RIFF",))
    assert result["status"] == "error" and result["attempts"] == 1

@pytest.mark.parametrize("audio", [b"RIFF", clip(0), clip(2), AUDIO[:-123]])
@pytest.mark.parametrize("first", [NULL, ""])
def test_no_retry_for_silence_click_or_broken_recording(monkeypatch, audio, first):
    r, note = run(monkeypatch, first, wav=audio)
    assert r["status"] == "error" and "补试" not in note


@pytest.mark.parametrize("second", [VALID, NULL, '{"score":1,"reason":"不清晰"}'])
def test_null_with_sustained_sound_rechecked_once_without_changing_prompt(monkeypatch, second):
    r, note = run(monkeypatch, NULL, second)
    assert r["mos_retry"] == "null_score"
    assert "持续声音" in note
    if second == NULL:
        assert "score" not in r and "仍无评分" in note
    else:
        assert r["score"] == json.loads(second)["score"] and "取得评分" in note


def test_single_budget_for_format_and_null(monkeypatch):
    r, _ = run(monkeypatch, "", NULL)
    assert r["error_code"] == "null_score" and r["mos_retry"] == "empty"
