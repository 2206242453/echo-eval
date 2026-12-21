"""Render turn metrics and one MOS per dialogue session."""
import csv
from contextlib import contextmanager
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile

from echo_eval.file_access import retry_windows_file_access
from echo_eval.judge import dialogue_qa, dialogue_mos_result as speech_mos
from echo_eval.judge.dialogue_evidence import units
from echo_eval.judge.dialogue_wer import edit_distance


METRICS = ("ASR 字符准确率", "端到端首音时延（ms）", "文本回复质量（百分制）",
           "端到端 MOS（每场一次，5 分制）", "TTS 播报 MOS（5 分制）", "ASR 首字时延（ms）")
HEADERS = ("用例 ID", "轮次", *METRICS, "ASR 评分原文", "备注")
SDK_INTERVALS = {"sdk_asr_ms": "上行首包到识别首字", "sdk_output_ms": "首次终稿到首个播放输出"}


def character_counts(record):
    asr = record["asr"]
    if asr["status"] != "scored":
        return 0, 0
    if asr["metric"] == "CER":
        return asr["errors"], asr["reference_units"]
    # The original English / Arabic scorer compares words. Use its normalized
    # transcript, then compare characters for this cross-language display.
    lang = asr["language"]
    reference = "".join(units(record["question"], lang))
    hypothesis = "".join(units(asr["text"], lang))
    return edit_distance(reference, hypothesis), len(reference)


def note_for(record):
    asr, mos, text, timing = (record[name] for name in ("asr", "mos", "text", "timing"))
    notes = []
    for key, label in SDK_INTERVALS.items():
        if timing.get(key) is not None:
            notes.append(f"端侧日志 {label} {timing[key]} ms")
    if asr.get("status")=="scored":
        notes.append("ASR 推定归属" if asr.get("ownership") else "ASR 正文终稿")
    if record.get("reply_anomaly"):
        notes.append("回复异常 · " + record["reply_anomaly"])
    if record.get("reply_basis"):
        notes.append("回复依据 " + record["reply_basis"])
    if timing.get("clock_offset_ms"):
        notes.append(f'设备时钟已校准（估算偏移 {timing["clock_offset_ms"]:+d} ms）')
    if timing.get("question_suffix_ms"):
        notes.append(f'首音搜索排除问句标注后余音 {timing["question_suffix_ms"]} ms，计时起点不变')
    if timing.get("local_drain_quiet_ms"):
        notes.append(f'本轮播放器已排空，录音尾部静音 {timing["local_drain_quiet_ms"]} ms，推定本地播完')
    if timing.get("audio_source"):
        notes.append("首音依据 " + timing["audio_source"])
    if mos.get("end_basis"):
        notes.append("播报切分 " + mos["end_basis"])
    if asr.get("note") or asr.get("reason"):
        notes.append(asr.get("note") or asr["reason"])
    if needs_cer_review(asr):
        notes.append("CER 超过 100%，保留实测值，见 ASR待复核.csv")
    retry = speech_mos.MESSAGES.get(mos.get("mos_retry"))
    if retry:
        outcome = "已补试并取得评分" if mos.get("status") == "scored" else "补试后仍无评分"
        if mos.get("mos_retry") == "null_score":
            retry += "，录音检测到持续声音"
        notes.append(f"播报 MOS 首次返回异常（{retry}），{outcome}")
    if mos.get("status") == "unsupported_audio":
        notes.append("MOS 待补评（模型不支持音频）")
    elif mos.get("status") != "scored":
        notes.append("MOS " + {
            "configuration_error": "缺模型配置", "error": speech_mos.MESSAGES.get(mos.get("error_code"), "评分失败"),
        }.get(mos.get("status"), mos.get("reason") or "待评"))
    if text.get("status") != "scored":
        if mos.get("status") == "skipped" and "字幕" in (mos.get("reason") or "") and "完整回复" in (text.get("reason") or ""):
            notes[-1] = "MOS、文本缺本轮最终回复"
        else:
            reason = {"configuration_error":"缺模型配置", "error":"评分失败"}.get(text.get("status"))
            notes.append("文本 " + (reason or text.get("reason") or "待评"))
    if timing.get("asr_event") == "ASR_FINAL":
        notes.append("ASR 首文本取最早可见终稿")
    if timing.get("asr_high_pass"):
        notes.append("ASR 首文本使用 80 Hz 高通复核的问句起点")
    pickup_failed = (asr.get("note") or "").startswith("拾音失败")
    if timing.get("first_audio_ms") is None and not pickup_failed:
        notes.append("首音缺有效配对")
    if timing.get("asr_first_ms") is None and not pickup_failed:
        notes.append("首文本缺事件或校时")
    session = record.get("e2e_mos")
    if session and session.get("status") != "scored":
        notes.append("端到端 MOS " + (session.get("reason") or "待评"))
    elif session and session.get("early_end"):
        notes.append(f"会话提前结束，实际 {session['actual_rounds']}/{session['planned_rounds']} 轮，{session['stop_reason']}")
    return "；".join(notes)


def cells(record, counts):
    timing = record["timing"]
    errors, size = counts
    return [record["case_id"], record["turn"], f"{1-errors/size:.2%}" if size else None,
            timing.get("first_audio_ms"), record["text"].get("score"), record.get("e2e_mos", {}).get("score"),
            record["mos"].get("score"), timing.get("asr_first_ms"), record["asr"].get("text"), note_for(record)]


def needs_cer_review(asr):
    return asr.get("metric") == "CER" and (asr.get("error_rate") or 0) > 1


@contextmanager
def open_report(target: Path, *, encoding="utf-8", newline=None, binary=False):
    """Close the completed report before retrying only its atomic replacement."""
    tmp = NamedTemporaryFile("wb" if binary else "w", dir=target.parent, delete=False,
                            encoding=None if binary else encoding, newline=None if binary else newline)
    source = Path(tmp.name)
    try:
        with tmp:
            yield tmp
        retry_windows_file_access(lambda: source.replace(target))
    finally:
        source.unlink(missing_ok=True)


def write_asr_review(out, records):
    with open_report(out / "ASR待复核.csv", encoding="utf-8-sig", newline="") as tmp:
        writer = csv.writer(tmp)
        writer.writerow(["用例ID","轮次","参考问句","采集原ASR原文","ASR评分原文","参与统计","中文CER","原因","设备记录序号"])
        for record in records:
            asr = record["asr"]
            ownership = asr.get("ownership", {})
            held = ownership.get("status") == "review"
            if held or needs_cer_review(asr):
                writer.writerow([record["case_id"], record["turn"], record.get("question"), ownership.get("original_text", asr.get("text")),
                                 asr.get("text"), "否" if held else "是", asr.get("error_rate"),
                                 ownership["basis"] if held else "CER 超过 100%，核对插入字符和录音",
                                 ownership.get("evidence", {}).get("record_seq")])


def write_table(out, records, summary):
    write_asr_review(out, records)
    qa = summary.get("qa")
    counts = [character_counts(record) for record in records]
    rows = [cells(record, pair) for record, pair in zip(records, counts)]
    with open_report(out / "turns.csv", encoding="utf-8-sig", newline="") as tmp:
        writer = csv.writer(tmp)
        writer.writerow([*HEADERS, "参考问句", "已归属回复原文", "ASR 中间文本（未评分）", "ASR 归属", "回复归属", "首音定位", "播报切分",
                         *(dialogue_qa.COLUMNS if qa else ()),
                         *(f"端侧日志 {label}（ms）" for label in SDK_INTERVALS.values())])
        for row, record, pair in zip(rows, records, counts):
            asr = record["asr"]
            basis = ("推定·"+asr["ownership"]["basis"] if asr.get("ownership") else "本轮正文终稿") if asr["status"]=="scored" else ""
            writer.writerow([*row, record.get("question"), record.get("reply"), asr.get("interim_text"), basis,
                             record.get("reply_basis"),record["timing"].get("audio_source"),record["mos"].get("end_basis"),
                             *(dialogue_qa.csv_cells(record,pair) if qa else ()),
                             *(record["timing"].get(key) for key in SDK_INTERVALS)])

    def html_row(values, tag="td", row_id=None):
        anchor = f' id="{escape(row_id, quote=True)}"' if row_id else ""
        return f"<tr{anchor}>"+"".join(f"<{tag}>{escape(str(v)) if v not in (None, '') else '—'}</{tag}>" for v in values)+"</tr>"

    def average(name, digits=2):
        value = summary[name+"_mean"]
        n = summary[name+"_count"] if name in ("first_audio_ms","asr_first_ms") else summary[name+"_status"].get("scored", 0)
        unit = "场" if name == "e2e_mos" else "轮"
        return (f"{value:.{digits}f}" if value is not None else "—") + f"（{n} {unit}）"

    reference_chars = sum(size for _, size in counts)
    accuracy = f"{1-sum(n for n, _ in counts)/reference_chars:.2%}" if reference_chars else "—"
    values = [f"{accuracy}（{sum(size > 0 for _, size in counts)} 轮）", average("first_audio_ms",1),
              average("text"), average("e2e_mos"), average("mos"), average("asr_first_ms",1)]
    footer = html_row(["批次汇总", f'{len(rows)}/{summary["planned_rounds"]}', *values, "",
                       f'终稿代理 {summary["asr_final_proxy_count"]} 轮，未计入首字均值' if qa else f'ASR 首字时延含 {summary["asr_final_proxy_count"]} 轮取最早可见终稿'])
    for suffix in ("p50", "p90"):
        first_audio = summary.get("first_audio_ms_" + suffix)
        asr_first = summary.get("asr_first_ms_" + suffix)
        footer += html_row(["时延 " + suffix.upper(), "", "",
                            f"{first_audio:.1f}" if first_audio is not None else None, "", "", "",
                            f"{asr_first:.1f}" if asr_first is not None else None, "", ""])
    diagnostics = []
    for key, label in SDK_INTERVALS.items():
        samples = [r["timing"][key] for r in records if r["timing"].get(key) is not None]
        if samples:
            diagnostics.append(f"{label}平均 {sum(samples)/len(samples):.1f} ms（{len(samples)} 轮）")
    sdk = ("<p>端侧日志校验通过的样本中，" + "，".join(diagnostics)
           + "。首次终稿可能早于后续修订，播放输出时间也可能早于实际可听首音。</p>") if diagnostics else ""
    if qa:
        for row, record in zip(rows, records):
            row[9] = "；".join(filter(None,(record["qa"]["status"],record["qa"]["reason"],row[9])))
        ratio = f'{qa["success"]/qa["planned"]:.2%}' if qa["planned"] else "—"
        acc = f'{qa["asr_success_accuracy"]:.2%}' if qa["asr_success_count"] else "—"
        sdk = (f'<p>问答成功率 {ratio}（{qa["success"]}/{qa["planned"]} 轮） · 问答成功轮 ASR {acc}。'
               '各指标单独统计有效样本，失败和待确认轮保留已有测量值。设备首播与录音首音分开统计。</p>') + sdk
    page = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>S50 主对话逐轮评测</title><style>body{font:15px/1.55 system-ui,'Microsoft YaHei',sans-serif;color:#20313b;margin:2rem 3vw}section{overflow:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{padding:.65em;border-bottom:1px solid #d5dfe3;text-align:left}
th,tfoot{background:#eef4f5}td:first-child{overflow-wrap:anywhere;max-width:17em}td:last-child{min-width:11em}th{min-width:5em}h1{font-size:1.5rem}</style>
<h1>S50 主对话逐轮评测</h1><p>端到端首音时延从录音中的问句尾字算到回复首音。ASR 首字时延从问句首字算到首个可见正文 ASR 文本。</p>
""" + sdk + """<p><a href="ASR待复核.csv">下载 ASR 待复核清单</a></p><section><table><thead>""" + html_row(HEADERS, "th") + "</thead><tbody>" + "".join(
        html_row(row, row_id=f"case-{row[0]}" if i == 0 or rows[i-1][0] != row[0] else None)
        for i, row in enumerate(rows)) + "</tbody><tfoot>"+footer+"</tfoot></table></section></html>"
    with open_report(out / "turns.html") as tmp:
        tmp.write(page)
    return dict(zip(METRICS, values))
