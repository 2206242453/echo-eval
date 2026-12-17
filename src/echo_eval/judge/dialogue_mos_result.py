"""Validate single-turn speech MOS without retaining raw provider output."""
import io
import json
import re
import wave

from echo_eval.judge.voice_first_sound import read_levels, quantile

MESSAGES = {
    "empty": "模型返回为空",
    "format": "返回格式不完整或非 JSON 对象",
    "missing_score": "缺少分数",
    "missing_reason": "缺少听感依据",
    "null_score": "模型明确返回空分数",
    "invalid_score": "分数非数字或超出 1–5 范围",
    "duplicate": "返回包含重复字段或多个结果",
}
FORMAT_ERRORS = {"empty", "format", "missing_score", "missing_reason"}
FORMAT_REMINDER = ("请严格只输出一个 JSON 对象，score 为 1 到 5 的数字，"
                   "无法听到时仍填 null，reason 为非空中文听感依据。不要输出代码块或额外文字。")


class MosResponseError(ValueError):
    def __init__(self, code):
        super().__init__(MESSAGES[code])
        self.code = code


def can_recheck(code, audio):
    """Only retry clips with sustained sound, never a numeric or conflicting verdict."""
    if code != "null_score" and code not in FORMAT_ERRORS:
        return False
    if not isinstance(audio, bytes):
        return False
    try:
        levels, _ = read_levels(io.BytesIO(audio))
    except (wave.Error, EOFError, ValueError, OSError):
        return False
    # Same 10 ms activity window and pause tolerance as acoustic_reply_clip.
    gate = max(18., quantile(levels, .15) * 4)
    last = -100
    count = 0
    for i, level in enumerate(levels):
        if level >= gate:
            count = count + 1 if i - last <= 8 else 1
            if count >= 12:
                return True
            last = i
    return False


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise MosResponseError("duplicate")
    return result


def parse(text):
    if not isinstance(text, str) or not text.strip():
        raise MosResponseError("empty")
    text = text.strip().lstrip("\ufeff")
    block = re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```", text, re.S | re.I)
    try:
        value = json.loads(block[1] if block else text, object_pairs_hook=_unique)
    except json.JSONDecodeError as exc:
        if exc.msg == "Extra data" and exc.doc[exc.pos:].startswith("{"):
            raise MosResponseError("duplicate") from None
        raise MosResponseError("format") from None
    if not isinstance(value, dict):
        raise MosResponseError("format")
    if "score" not in value:
        raise MosResponseError("missing_score")
    score = value["score"]
    if score is None:
        raise MosResponseError("null_score")
    if isinstance(score, str) and re.fullmatch(r"[0-9](?:\.[0-9]+)?", score.strip()):
        score = float(score)
    if type(score) not in (int, float) or not 1 <= score <= 5:
        raise MosResponseError("invalid_score")
    reason = value.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise MosResponseError("missing_reason")
    return dict(status="scored", score=score, reason=reason.strip()[:800])
