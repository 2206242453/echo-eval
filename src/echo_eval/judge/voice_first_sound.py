"""Acoustic first-response candidates and independent listening marks, on the microphone timeline."""
import argparse
from array import array
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import wave

HOP_MS = 10


def read_levels(path, *, high_pass=False):
    """RMS of successive 10 ms PCM windows in 16-bit amplitude units."""
    levels = []
    with wave.open(path if hasattr(path, "read") else str(path), "rb") as stream:
        rate, frames = stream.getframerate(), stream.getnframes()
        width, channels = stream.getsampwidth(), stream.getnchannels()
        if width not in (1, 2, 3, 4) or rate < 100 or not frames:
            raise ValueError("录音没有可分析的 PCM 帧")
        if high_pass:
            from echo_eval.runner.pcm_microphone import ReplyLevels
            if width != 2 or channels != 1:
                raise ValueError("高通定位需要单声道 PCM16")
            meter = ReplyLevels()
        pos = 0
        while pos < frames:
            stop = min(frames, (len(levels) + 1) * rate // 100)
            raw = stream.readframes(stop - pos)
            if len(raw) != (stop - pos) * channels * width:
                raise ValueError("WAV 数据不完整")
            if width == 1:
                samples = (x - 128 for x in raw)
            elif width == 3:
                samples = (int.from_bytes(raw[i:i+3], "little", signed=True) for i in range(0, len(raw), 3))
            else:
                samples = array("h" if width == 2 else "i")
                samples.frombytes(raw)
                if sys.byteorder != "little":
                    samples.byteswap()
            levels.append(meter.activity_rms(samples, rate) if high_pass else
                          math.sqrt(sum(v*v for v in samples) / ((stop - pos) * channels)) * 256**(2-width))
            pos = stop
    return levels, frames * 1000 / rate


def quantile(values, fraction):
    values = sorted(values)
    return values[int((len(values) - 1) * fraction)]


def speech_bounds(levels):
    # Reject isolated impulses; keep the last active frame of the final sustained sound.
    gate = max(12, quantile(levels, .95) * .015)
    active = [i for i, level in enumerate(levels) if level >= gate]
    spans = [(a, b) for a, b in zip(active, active[2:]) if b - a <= 4]
    if not spans or spans[-1][1] - spans[0][0] < 12:
        raise ValueError("问句素材缺少可定位的连续语音")
    return spans[0][0], spans[-1][1] + 1


def align_question(reference, mic, first, last):
    # Match acoustic envelopes at native sample rates. Limit work for long utterances.
    begin = max(0, first - 12)
    end = min(len(reference), last + 12, begin + 500)
    template = [math.log1p(x) for x in reference[begin:end]]
    mean = statistics.mean(template)
    template = [x - mean for x in template]
    norm = sum(x*x for x in template)
    size = len(template)
    signal = [math.log1p(x) for x in mic]
    sums, squares = [0.0], [0.0]
    for value in signal:
        sums.append(sums[-1] + value)
        squares.append(squares[-1] + value * value)
    def score(i):
        var = squares[i+size] - squares[i] - (sums[i+size]-sums[i])**2 / size
        if var < .01 or norm < .01:
            return 0
        return sum(a*b for a, b in zip(template, signal[i:i+size])) / math.sqrt(var * norm)
    limit = len(mic) - size
    if limit < begin:
        raise ValueError("麦克风录音不足以包含问句")
    coarse = [(score(i), i) for i in range(begin, limit+1, 3)]
    best, index = max(coarse)
    best, index = max((score(i), i) for i in range(max(begin, index-3), min(limit, index+3)+1))
    rival = max((s for s, i in coarse if abs(i-index) > 30), default=0)
    if best < .58 or best - rival < .05:
        raise ValueError("问句在录音中的匹配较弱或出现多个相似位置")
    return (index - begin) * HOP_MS, round(best, 3)


def microphone_tail(levels, projected):
    anchor = round(projected / HOP_MS)
    lo, hi = max(0, anchor - 14), min(len(levels), anchor + 24)
    if hi - lo < 12:
        raise ValueError("问句尾字附近录音过短")
    gate = max(12, quantile(levels, .15) * 4, max(levels[lo:anchor+1]) * .012)
    # A local fall to five quiet frames distinguishes the acoustic tail from file padding.
    candidates = [i for i in range(lo, hi-5) if levels[i] >= gate and max(levels[i+1:i+6]) < gate]
    if len(candidates) != 1:
        raise ValueError("问句尾字附近存在重叠声音或多个停顿，请回听确认")
    return (candidates[0] + 1) * HOP_MS


def reply_guide(actions):
    question = next((a for a in actions if a["action"] in ("已确认唤醒，播放问句", "同一会话播放追问")), None)
    observed = next((a for a in actions if a["action"].startswith("已匹配正文首个播报输出")), None)
    if not question or not observed:
        raise ValueError("缺少正文播报的观察窗口，请回听定位")
    key = "pc_monotonic_ms" if "pc_monotonic_ms" in question and "pc_monotonic_ms" in observed else "pc_wall_ms"
    return observed[key] - question[key]


def reply_onset(levels, guide_ms, end_ms):
    # The log only narrows the search. Require a quiet lead-in and sustained energy in the recording.
    lo = max(0, math.floor((guide_ms - 2200) / HOP_MS))
    hi = min(len(levels), math.ceil((guide_ms + 2800) / HOP_MS))
    if hi - lo < 18:
        raise ValueError("播报观察窗口超出录音范围")
    gate = max(18, quantile(levels, .15) * 4, quantile(levels[lo:hi], .12) * 3)
    active = [v >= gate for v in levels]
    # Once question and reply overlap, single-channel energy cannot distinguish their speakers.
    search = max(lo, math.floor(end_ms / HOP_MS))
    for i in range(search, hi-12):
        if active[i] and i >= 15 and not any(active[i-15:i]) and sum(active[i:i+12]) >= 6:
            if i - math.ceil(end_ms/HOP_MS) < 15:
                raise ValueError("问句与随后声音缺少可分辨静音，请回听确认重叠或紧接的首字")
            # Speech already active near the beginning of the guidance window may be the real first word.
            first = max(lo, math.ceil(end_ms / HOP_MS) + 5)
            if any(sum(active[k:k+8]) >= 5 for k in range(first, max(first, i-12))):
                raise ValueError("窗口内有更早的连续声音，无法唯一定位回复首字")
            return i * HOP_MS
    raise ValueError("观察窗内未定位到带静音前沿的回复，可能有重叠、低声或背景声")


def descriptor(directory):
    path = directory / "steps/microphone.wav"
    stat = path.stat()
    with wave.open(str(path), "rb") as mic:
        duration = mic.getnframes() * 1000 / mic.getframerate()
    if duration <= 0:
        raise ValueError("麦克风录音为空")
    return dict(attempt=directory.parent.name + "/" + directory.name, bytes=stat.st_size,
                mtime_s=stat.st_mtime_ns // 1000000000, duration_ms=duration)


def played(result):
    if "question_playback_completed" in result:
        return result["question_playback_completed"] is True
    return any(a.get("action", "").startswith("问句文件播放完毕") for a in result.get("actions", []))


def estimate(directory, result, offset=None):
    finding = dict(status="unavailable", method="envelope_10ms_v1")
    if not played(result):
        return dict(finding, reason="本轮问句未完整播放")
    try:
        recording = descriptor(directory)
        finding.update(recording=recording, status="review")
        mic, _ = read_levels(directory / "steps/microphone.wav")
        ref, duration = read_levels(directory / "steps/question.wav")
        first, last = speech_bounds(ref)
        start, score = align_question(ref, mic, first, last)
        if offset is None or offset == "":
            tail = min(last * HOP_MS, duration)
            method = "素材有声尾界"
        else:
            tail = float(offset)
            if not math.isfinite(tail) or not 0 < tail <= duration:
                raise ValueError("素材 speechOffsetMs 超出问句时长")
            method = "素材 speechOffsetMs"
        end = start + tail
        if end > recording["duration_ms"]:
            raise ValueError("问句尾字超出录音范围")
        finding.update(material_tail_ms=round(end, 2), alignment_score=score, tail_source=method)
        end = microphone_tail(mic, end)
        finding["question_end_ms"] = end
        if not result.get("tts_first_output"):
            raise ValueError("未关联到本轮正文播报，请回听确认声音来源")
        hint = start + reply_guide(result.get("actions", []))
        finding["search_hint_ms"] = round(hint)
        if hint < end:
            raise ValueError("正文播报观察时间与问句重叠，需回听分辨两端声音")
        onset = reply_onset(mic, hint, end)
        finding.update(status="candidate", reply_start_ms=onset, latency_ms=round(onset - end, 2))
        gate = max(18, quantile(mic, .15) * 4)
        for i in range(math.ceil(end / HOP_MS) + 20, onset // HOP_MS - 15):
            if mic[i] >= gate and sum(v >= gate for v in mic[i:i+12]) >= 6:
                finding.update(earlier_sound_ms=i * HOP_MS, reason="两点之间另有持续声音，请回听判定最早的 S50 回复")
                break
    except (OSError, EOFError, ValueError, TypeError, KeyError, wave.Error) as exc:
        finding["reason"] = str(exc)
    return finding


def write_atomic(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf8", delete=False) as out:
        temp = Path(out.name)
        try:
            json.dump(value, out, ensure_ascii=False, allow_nan=False)
        except BaseException:
            out.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def recording_token(directory, recording):
    # Bind a manual judgment to the actual recording and the specific rerun.
    h = hashlib.sha256(recording["attempt"].encode())
    with (directory / "steps/microphone.wav").open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def analyze(directory, result, offset=None):
    finding = estimate(directory, result, offset)
    if "recording" in finding:
        finding["recording"]["token"] = recording_token(directory, finding["recording"])
    write_atomic(directory / "first_sound.json", finding)
    return finding


def confirm(directory, request, result):
    finding = json.loads((directory / "first_sound.json").read_text(encoding="utf8"))
    record = descriptor(directory)
    token = recording_token(directory, record)
    if (not played(result) or request.get("token") != token
            or finding.get("recording", {}).get("token") != token):
        raise ValueError("录音或执行轮次已变化，请重新定位并回听")
    q, r = request.get("question_end_ms"), request.get("reply_start_ms")
    if any(type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= record["duration_ms"] for v in (q, r)):
        raise ValueError("两个时间点须在录音范围内，单位为毫秒")
    review = dict(recording={**record, "token": token}, question_end_ms=q, reply_start_ms=r,
                  latency_ms=round(r-q, 2))
    write_atomic(directory / "first_sound_review.json", review)
    return review


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    request = json.load(sys.stdin)
    result = json.loads((args.directory / "voice.json").read_text(encoding="utf-8-sig"))
    if result.get("case_id") != request.get("case_id"):
        raise ValueError("用例编号与现场记录不一致")
    if request["action"] == "locate":
        value = analyze(args.directory, result, result.get("speech_offset_ms"))
    elif request["action"] == "confirm":
        value = confirm(args.directory, request, result)
    else:
        raise ValueError("未知操作")
    print(json.dumps(value, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, EOFError, wave.Error) as error:
        print(str(error), file=sys.stderr)
        sys.exit(2)
