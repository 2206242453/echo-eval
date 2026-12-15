import csv
import json

from echo_eval.judge.dialogue_evidence import asr_score
from echo_eval.judge.dialogue_quality import publish


def test_six_metrics_agree_across_summary_html_and_csv(tmp_path):
    def turn(index, language, question, transcript):
        asr = asr_score(dict(language=language, expected_text=question, asr_text=transcript,
                             question_playback_completed=True), [])
        return dict(case_id="2", turn=index, question=question, asr=asr,
                    mos=dict(status="scored", score=4), text=dict(status="scored", score=80),
                    timing=dict(first_audio_ms=1200, asr_first_ms=0, asr_event="ASR_FINAL"))

    chinese = turn(1, "zh", "你好", "你好")
    chinese["reply"] = '你好，今天想聊什么？\n也可以说 "再见"。'
    english = turn(2, "en", "hello", "hallo")
    missing = turn(3, "zh", "天气", None)
    missing["timing"] = {}
    chinese["e2e_mos"] = dict(status="scored", score=3.5)
    publish(tmp_path, [chinese, english, missing], 3, "completed")
    metrics = json.loads((tmp_path/"summary.json").read_text(encoding="utf8"))["display_metrics"]
    assert list(metrics.values()) == ["85.71%（2 轮）", "1200.0（2 轮）", "80.00（3 轮）",
                                      "3.50（1 场）", "4.00（3 轮）", "0.0（2 轮）"]
    with (tmp_path/"turns.csv").open(encoding="utf-8-sig", newline="") as stream:
        headers, first, second, third = csv.reader(stream)
    assert headers == ["用例 ID", "轮次", "ASR 字符准确率", "端到端首音时延（ms）", "文本回复质量（百分制）",
                       "端到端 MOS（每场一次，5 分制）", "TTS 播报 MOS（5 分制）", "ASR 首字时延（ms）", "ASR 评分原文", "备注",
                       "参考问句", "已归属回复原文", "ASR 中间文本（未评分）", "ASR 归属", "回复归属", "首音定位", "播报切分"]
    assert list(metrics) == headers[2:8]
    assert first[2:8] == ["100.00%", "1200", "80", "3.5", "4", "0"]
    assert first[10:12] == ["你好", chinese["reply"]] and third[11] == ""
    assert second[2] == "80.00%" and second[5] == ""
    assert third[2:4] == ["", ""] and third[7] == ""
    html = (tmp_path/"turns.html").read_text(encoding="utf8")
    assert all(f"<th>{label}</th>" in html for label in metrics)
    assert "问句首字算到首个可见正文 ASR 文本" in html
    assert html.count('id="case-2"') == 1
    assert "时延 P50" in html and "时延 P90" in html


def test_dialogue_timing_percentiles_use_valid_rounds_per_metric(tmp_path):
    rows = [
        dict(case_id="a", turn=index, question="你好",
             asr=asr_score(dict(language="zh", expected_text="你好", asr_text="你好",
                                question_playback_completed=True), []),
             text=dict(status="scored", score=80), mos=dict(status="scored", score=4),
             timing=dict(first_audio_ms=audio, asr_first_ms=asr))
        for index, (asr, audio) in enumerate([(0, 1300), (60, None), (240, 1500)], 1)
    ]
    result = publish(tmp_path, rows, 3, "completed")
    assert result["asr_first_ms_mean"] == 100
    assert result["asr_first_ms_p50"] == 60
    assert result["asr_first_ms_p90"] == 204
    assert result["first_audio_ms_count"] == 2
    assert result["first_audio_ms_p50"] == 1400
    assert result["first_audio_ms_p90"] == 1480
    single = publish(tmp_path, rows[1:2], 3, "running")
    assert single["asr_first_ms_p50"] == single["asr_first_ms_p90"] == 60
    assert single["first_audio_ms_p50"] is single["first_audio_ms_p90"] is None
