import csv
import json
from pathlib import Path

import pytest

from echo_eval.runner.run_export import HEADERS, export_results


SOURCE_HEADERS = ("用例 ID", "用例名称", "轮次", "文本语料", "预期结果", "用例分类")


def _write_json(folder: Path, filename: str, data) -> None:
    (folder / filename).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_xlsx_export_preserves_template_and_matches_each_source_row(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    from openpyxl.styles import PatternFill

    source = tmp_path / "评测集.xlsx"
    output = tmp_path / "结果.xlsx"
    book = openpyxl.Workbook()
    notes = book.active
    notes.title = "总览"
    notes["A1"] = "原始说明"
    notes["B1"] = "=1+2"
    notes.merge_cells("A2:B2")
    sheet = book.create_sheet("用例库")
    book.active = sheet
    sheet.append(SOURCE_HEADERS)
    sheet.append(("SYS-1", "多轮样例", 7, "打开设置", "打开设置页", "快路径"))
    sheet.append(("SYS-2", "其它用例", 1, "调低音量", "音量调低", "快路径"))
    sheet.append(("SYS-1", None, 2, "点击显示\n点第二个图标", "打开显示页", "慢路径"))
    sheet.append(("SYS-3", "未执行用例", 1, "打开闹钟", "看到闹钟", "快路径"))
    sheet.freeze_panes = "B2"
    sheet["F4"].fill = PatternFill(fill_type="solid", fgColor="00FF11")
    sheet.row_dimensions[4].height = 42
    book.save(source)
    original = source.read_bytes()

    artifacts = tmp_path / "artifacts"
    capture = artifacts / "capture"
    capture.mkdir(parents=True)
    _write_json(capture, "evaluation.json", {"result_parsed": [
        {"round": 2, "result": "failed", "reason": "未进入显示页"},
        {"round": 7, "result": "success", "reason": "已经进入设置页"},
        {"final_result": "整体", "result": "failed", "reason": "部分完成"},
    ]})
    _write_json(capture, "timeline.json", {
        "record_started_at": "2026-12-01T07:00:00.125Z",
        "steps": [
            {"index": 1, "source_row": 2, "latency_started_at": "2026-12-01T07:00:01.376001Z",
             "latency_start_offset_sec": 1.25,
             "latency": {"status": "measured", "action_offset_sec": 1.25, "latency_sec": 0}},
            {"index": 2, "source_row": 4, "latency_start_offset_sec": 4,
             "latency": {"status": "no_action", "latency_sec": None}},
            {"index": 3, "source_row": 4, "latency_start_offset_sec": 8,
             "latency": {"status": "pending"}},
        ],
    })
    _write_json(capture, "latency_summary.json", {"utterances": [
        {"index": 3, "status": "measured", "latency_sec": 0.5, "action_offset_sec": 8.5},
    ]})

    export_results(source, output, [
        {"case_id": "SYS-1", "status": "failed", "run_dir": str(capture)},
        {"case_id": "SYS-2", "status": "error", "error": "=模型服务不可用"},
    ], artifacts)

    assert source.read_bytes() == original
    result = openpyxl.load_workbook(output)
    try:
        assert result.sheetnames == ["总览", "用例库"]
        assert result["总览"]["B1"].value == "=1+2"
        assert result["总览"].max_column == 2
        assert "A2:B2" in result["总览"].merged_cells
        assert result.active.title == "用例库"
        data = result.active
        assert data.freeze_panes == "B2"
        assert data.row_dimensions[4].height == 42
        assert data["F4"].fill.fgColor.rgb == sheet["F4"].fill.fgColor.rgb
        assert data["G4"].fill.fgColor.rgb == data["F4"].fill.fgColor.rgb
        assert [cell.value for cell in data[1]] == [*SOURCE_HEADERS, *HEADERS]
        assert [cell.value for cell in data[2][6:]] == [
            "通过", "已经进入设置页", "2026-12-01T15:00:01.376+08:00", "2026-12-01T15:00:01.376+08:00", 0, None,
        ] + [None] * (len(HEADERS) - 6)
        assert data["H3"].value == "=模型服务不可用"
        assert data["H3"].data_type == "s"
        assert [cell.value for cell in data[4][6:]] == [
            "失败", "未进入显示页", "2026-12-01T15:00:04.125+08:00\n2026-12-01T15:00:08.125+08:00",
            "—\n2026-12-01T15:00:08.625+08:00", "—\n0.5", None,
        ] + [None] * (len(HEADERS) - 6)
        assert [cell.value for cell in data[5][6:]] == ["未执行"] + [None] * (len(HEADERS) - 1)
    finally:
        result.close()


def test_csv_export_preserves_input_and_protects_generated_text(tmp_path):
    source = tmp_path / "数据.csv"
    output = tmp_path / "结果.csv"
    rows = [
        SOURCE_HEADERS,
        ("VOICE-1", "旧版两句", 1, "1. 打开设置\n2. 点击显示", "1. 打开设置页\n2. 进入显示页", "中路径"),
        ("VOICE-2", "停止用例", 1, "打开闹钟", "显示闹钟页", "快路径"),
    ]
    with source.open("w", encoding="gbk", newline="") as file:
        csv.writer(file).writerows(rows)
    artifacts = tmp_path / "artifacts"
    capture = artifacts / "history"
    capture.mkdir(parents=True)
    _write_json(capture, "run_meta.json", {"evaluation": {"result_parsed": [
        {"expectation": "打开设置页", "result": "success", "reason": "设置页正确"},
        {"expectation": "进入显示页", "result": "success", "reason": "显示页正确"},
    ]}})
    _write_json(capture, "timeline.json", {"steps": [
        {"index": 1, "play_ended_at": "2026-12-01T07:00:02.000+00:00", "play_end_offset_sec": 2,
         "latency": {"status": "measured", "latency_sec": 0.25, "action_offset_sec": 2.25}},
        {"index": 2, "play_ended_at": "2026-12-01T07:00:04.100001+00:00",
         "latency": {"mode": "secperf", "status": "action_before_start", "actual_path": "slow",
                     "start_at": "2026-12-01T07:00:04.100001+00:00", "latency_sec": -0.100001,
                     "action_started_at": "2026-12-01T15:00:04.000+08:00"}},
    ]})

    export_results(source, output, [
        {"case_id": "VOICE-1", "status": "passed", "run_dir": str(capture)},
        {"case_id": "VOICE-2", "status": "cancelled", "error": "  =2+2"},
    ], artifacts)

    with output.open("r", encoding="utf-8-sig", newline="") as f:
        result = list(csv.reader(f))
    assert [row[:6] for row in result] == [[str(value) for value in row] for row in rows]
    assert result[0][6:] == list(HEADERS)
    assert result[1][6:16] == [
        "通过", "设置页正确\n显示页正确", "2026-12-01T15:00:02.000+08:00\n2026-12-01T15:00:04.100001+08:00",
        "2026-12-01T15:00:02.250+08:00\n2026-12-01T15:00:04.000+08:00", "0.25\n-0.100001", "—\n慢路径",
    ] + [""] * 4
    playback = result[0].index("播放结束取时")
    assert result[1][playback] == "2026-12-01T15:00:02.000+08:00\n2026-12-01T15:00:04.100001+08:00"
    assert result[2][6:] == ["已停止", "'  =2+2"] + [""] * (len(HEADERS) - 2)


def test_cloud_stage_export_keeps_utterance_alignment_and_separate_outcomes(tmp_path):
    source = tmp_path / "dataset.csv"
    output = tmp_path / "result.csv"
    with source.open("w", encoding="utf-8", newline="") as file:
        csv.writer(file).writerows([
            SOURCE_HEADERS,
            ("UI-1", "多句用例", 1, "点搜索\n返回\n点历史", "操作完成", "慢路径"),
            ("UI-1", "多句用例", 2, "点推荐", "显示推荐", "慢路径"),
        ])
    artifacts = tmp_path / "artifacts"
    capture = artifacts / "capture"
    capture.mkdir(parents=True)
    _write_json(capture, "timeline.json", {"steps": [
        {"index": 1, "source_row": 2, "latency": {"mode": "secperf", "actual_path": "slow", "cloud": {
            "session_status": "matched", "wss_output_status": "status_only",
            "screenshot_status": "failed", "screenshot_reason": "UPLOAD_TRANSPORT_NETWORK",
            "request_status": "sent_without_image", "reply_status": "received", "execution_status": "not_observed",
        }}},
        {"index": 2, "source_row": 2, "latency": {"mode": "secperf", "actual_path": "fast"}},
    ]})
    _write_json(capture, "latency_summary.json", {"utterances": [
        {"index": 3, "mode": "secperf", "actual_path": "slow", "device_control_ms": 1200, "cloud": {
            "session_status": "matched", "wss_output_status": "measured", "wss_first_output_ms": 1068,
            "screenshot_status": "uploaded", "request_status": "sent_with_image",
            "reply_status": "received", "execution_status": "succeeded",
        }},
        {"index": 4, "mode": "secperf", "actual_path": "slow", "cloud": {
            "session_status": "unconfirmed", "screenshot_status": "not_observed",
            "reply_status": "not_observed", "execution_status": "failed",
        }},
    ]})

    export_results(source, output, [{"case_id": "UI-1", "status": "passed", "run_dir": str(capture)}], artifacts)
    with output.open(encoding="utf-8-sig", newline="") as file:
        result = list(csv.reader(file))

    cloud_columns = slice(result[0].index("截图上传"), result[0].index("云控执行") + 1)
    assert result[0][cloud_columns] == ["截图上传", "业务报文", "云侧回包", "云控执行"]
    assert result[1][cloud_columns] == [
        "上传失败（UPLOAD_TRANSPORT_NETWORK）\n—\n上传成功",
        "已发出（未带图）\n—\n已发出（带图）",
        "仅收到任务状态\n—\n已收到回包",
        "未观察到云控执行\n—\n云控执行成功",
    ]
    assert result[2][cloud_columns] == ["云会话未确认", "", "未观察到回包", "云控执行失败"]
    column = result[0].index("WSS 写出 → 首条业务输出（ms）")
    assert result[1][column] == "—\n—\n1068.0"
    assert result[2][column] == ""


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
def test_wss_export_requires_same_utterance_device_control(tmp_path, extension):
    source = tmp_path / f"dataset.{extension}"
    output = tmp_path / f"result.{extension}"
    rows = [SOURCE_HEADERS, ("MGTV-SCR-019", "切换频道", 1, "点首页\n点顶部的热播\n点推荐", "切换成功", "慢路径")]
    if extension == "xlsx":
        openpyxl = pytest.importorskip("openpyxl")
        book = openpyxl.Workbook()
        for row in rows:
            book.active.append(row)
        book.save(source)
        book.close()
    else:
        with source.open("w", encoding="utf-8", newline="") as file:
            csv.writer(file).writerows(rows)
    capture = tmp_path / "artifacts" / "capture"
    capture.mkdir(parents=True)
    _write_json(capture, "latency_summary.json", {"input_mode": "voice", "utterances": [
        {"index": 1, "actual_path": "slow", "device_control_ms": 0, "device_control_status": "measured",
         "cloud": {"session_status": "matched", "wss_output_status": "measured", "wss_first_output_ms": 0}},
        {"index": 2, "actual_path": "slow", "device_control_ms": None, "device_control_status": "no_action",
         "cloud": {"session_status": "matched", "wss_output_status": "measured", "wss_first_output_ms": 3977}},
        {"index": 3, "actual_path": "slow", "device_control_ms": 150,
         "cloud": {"session_status": "matched", "reply_message_type": "UserOutput",
                   "request_at": "2026-12-01T07:00:02.180Z", "reply_at": "2026-12-01T07:00:02.275Z"}},
    ]})
    export_results(source, output, [
        {"case_id": "MGTV-SCR-019", "status": "passed", "run_dir": str(capture)},
    ], capture.parent)
    if extension == "xlsx":
        book = openpyxl.load_workbook(output)
        result = list(book.active.values)
        book.close()
    else:
        with output.open(encoding="utf-8-sig", newline="") as file:
            result = list(csv.reader(file))
    column = result[0].index("WSS 写出 → 首条业务输出（ms）")
    assert result[1][column] == "0.0\n—\n95"


def test_export_uses_action_end_for_text_latency_without_falling_back_to_action_start(tmp_path):
    source = tmp_path / "dataset.csv"
    output = tmp_path / "result.csv"
    with source.open("w", encoding="utf-8", newline="") as file:
        csv.writer(file).writerows([
            SOURCE_HEADERS,
            ("SYS-1", "静音", 1, "静音", "声音关闭", "快路径"),
            ("SYS-1", None, 2, "取消静音", "恢复声音", "快路径"),
        ])

    artifacts = tmp_path / "artifacts"
    capture = artifacts / "capture"
    capture.mkdir(parents=True)
    _write_json(capture, "timeline.json", {"steps": [
        {"index": 1, "source_row": 2, "latency": {
            "mode": "secperf", "status": "measured", "end_event": "action_end", "actual_path": "fast",
            "start_at": "2026-12-01T07:00:01.100001Z", "action_started_at": "2026-12-01T07:00:01.500Z",
            "action_ended_at": "2026-12-01T07:00:01.900Z", "latency_sec": 0.799999,
        }},
    ]})
    _write_json(capture, "latency_summary.json", {"utterances": [
        {"index": 2, "mode": "secperf", "status": "no_action_end", "end_event": "action_end",
         "start_at": "2026-12-01T07:00:06.000Z", "action_started_at": "2026-12-01T07:00:06.100Z",
         "action_ended_at": None, "latency_sec": None, "actual_path": "fast"},
    ]})

    export_results(source, output, [{"case_id": "SYS-1", "status": "passed", "run_dir": str(capture)}], artifacts)
    with output.open(encoding="utf-8-sig", newline="") as file:
        result = list(csv.reader(file))
    assert result[1][8:12] == [
        "2026-12-01T15:00:01.100001+08:00", "2026-12-01T15:00:01.900+08:00", "0.799999", "快路径",
    ]
    assert result[2][8:12] == ["2026-12-01T15:00:06.000+08:00", "", "", "快路径"]


@pytest.mark.parametrize("extension", ["csv", "xlsx"])
def test_export_secperf_transcript_metrics_and_timestamps_per_utterance(tmp_path, extension):
    source = tmp_path / f"dataset.{extension}"
    output = tmp_path / f"result.{extension}"
    rows = [
        SOURCE_HEADERS,
        ("VOICE-1", "语音", 1, "调高音量\n调低音量", "验证音量", "快路径"),
        ("VOICE-1", None, 2, "调整亮度", "验证亮度", "慢路径"),
        ("TEXT-1", "文字", 1, "返回", "回到上页", "快路径"),
    ]
    if extension == "xlsx":
        openpyxl = pytest.importorskip("openpyxl")
        workbook = openpyxl.Workbook()
        for row in rows:
            workbook.active.append(row)
        workbook.save(source)
        workbook.close()
    else:
        with source.open("w", encoding="utf-8", newline="") as handle:
            csv.writer(handle).writerows(rows)

    artifacts = tmp_path / "artifacts"
    voice = artifacts / "voice"
    text = artifacts / "text"
    voice.mkdir(parents=True)
    text.mkdir()
    _write_json(voice, "timeline.json", {"steps": [
        {"index": 1, "source_row": 2, "play_ended_at": "2026-12-01T07:00:01.100001Z",
         "latency": {"mode": "secperf", "actual_path": None}},
        {"index": 2, "source_row": 2, "play_ended_at": "2026-12-01T07:00:02.100Z"},
    ]})
    _write_json(voice, "latency_summary.json", {
        "input_mode": "voice", "start_event": "voice_playback_end", "end_event": "action_start",
        "device_control_start_event": "asr_final",
        "asr_tail": {"utterances": [
            {"index": 2, "latency_ms": 60, "end_at": "2026-12-01T07:00:02.160Z", "asr_text_length": 5},
            {"index": 1, "latency_ms": -10.001, "end_at": "2026-12-01T07:00:01.090Z", "asr_text": "=调高\n音量"},
        ]},
        "utterances": [
            {"index": 1, "mode": "secperf", "actual_path": "fast", "device_control_ms": 30,
             "cloud": {"session_status": "matched", "wss_output_status": "measured", "wss_first_output_ms": 900},
             "start_at": "2026-12-01T07:00:01.100001Z", "latency_sec": 0.019999,
             "end_to_end_control_ms": 19.999, "action_started_at": "2026-12-01T07:00:01.120Z",
             "action_ended_at": "2026-12-01T07:00:01.140Z"},
            {"index": 2, "mode": "secperf", "plan": "cloud_operation", "action_started_at": "2026-12-01T07:00:02.300Z",
             "cloud": {"session_status": "matched", "reply_message_type": "UserOutput",
                       "request_at": "2026-12-01T07:00:02.180Z", "reply_at": "2026-12-01T07:00:02.275Z"}},
            {"index": 3, "mode": "secperf", "actual_path": "medium", "start_at": "2026-12-01T07:00:03.100Z",
             "cloud": {"session_status": "matched", "wss_output_status": "measured", "wss_first_output_ms": 0},
             "device_control_started_at": "2026-12-01T07:00:03.200Z", "action_started_at": "2026-12-01T07:00:03.220Z",
             "device_control_ms": 20, "end_to_end_control_ms": 120},
        ],
    })
    _write_json(text, "run_meta.json", {"latency": {"input_mode": "text", "utterances": [
        {"index": 1, "mode": "secperf", "actual_path": "fast", "end_event": "action_end", "device_control_ms": 50,
         "start_at": "2026-12-01T07:00:04.100Z", "action_ended_at": "2026-12-01T07:00:04.150Z"},
    ]}})

    export_results(source, output, [
        {"case_id": "VOICE-1", "status": "passed", "run_dir": str(voice)},
        {"case_id": "TEXT-1", "status": "passed", "run_dir": str(text)},
    ], artifacts)
    if extension == "xlsx":
        workbook = openpyxl.load_workbook(output)
        result = list(workbook.active.values)
        assert workbook.active.cell(2, result[0].index("实际ASR转写") + 1).data_type == "s"
        workbook.close()
    else:
        with output.open(encoding="utf-8-sig", newline="") as handle:
            result = list(csv.reader(handle))

    first, second, adb = [dict(zip(result[0], row, strict=True)) for row in result[1:]]
    assert first["实际ASR转写"] == ("'=调高 音量\n—" if extension == "csv" else "=调高 音量\n—")
    assert first["ASR尾字时延（ms）"] == "-10.001\n60.0"
    assert first["端侧操控时延（ms）"] == "30.0\n—"
    assert first["端到端操控时延（ms）"] == "19.999\n—"
    assert first["WSS 写出 → 首条业务输出（ms）"] in (None, "")
    assert float(second["WSS 写出 → 首条业务输出（ms）"]) == 0
    assert adb["WSS 写出 → 首条业务输出（ms）"] in (None, "")
    assert first["播放结束取时"] == "2026-12-01T15:00:01.100001+08:00\n2026-12-01T15:00:02.100+08:00"
    assert first["ASR终稿时间"] == "2026-12-01T15:00:01.090+08:00\n2026-12-01T15:00:02.160+08:00"
    assert first["目标动作开始时间"] == "2026-12-01T15:00:01.120+08:00\n2026-12-01T15:00:02.300+08:00"
    assert first["时延终点"] == first["目标动作开始时间"]
    assert first["目标API返回时间"] == "2026-12-01T15:00:01.140+08:00\n—"
    assert first["实测路径"] == "快路径\n慢路径"
    assert second["实测路径"] == "慢路径"
    assert second["ASR终稿时间"] == "2026-12-01T15:00:03.200+08:00"
    assert float(second["端到端操控时延（ms）"]) == 120
    assert float(adb["端侧操控时延（ms）"]) == 50
    assert adb["时延起点"] == "2026-12-01T15:00:04.100+08:00"
    assert adb["目标API返回时间"] == "2026-12-01T15:00:04.150+08:00"
    for header in ("实际ASR转写", "ASR尾字时延（ms）", "端到端操控时延（ms）", "播放结束取时", "ASR终稿时间"):
        assert adb[header] in (None, "")


@pytest.mark.parametrize(("verdict", "expected"), [("passed", "通过"), ("failed", "失败")])
def test_manual_case_verdict_takes_precedence_over_automatic_round_results(tmp_path, verdict, expected):
    source = tmp_path / "dataset.csv"
    output = tmp_path / "result.csv"
    with source.open("w", encoding="utf-8", newline="") as file:
        csv.writer(file).writerows([
            SOURCE_HEADERS,
            ("SYS-1", "多轮用例", 1, "打开设置", "打开设置页", "快路径"),
            ("SYS-1", "多轮用例", 2, "点击显示", "打开显示页", "慢路径"),
        ])
    artifacts = tmp_path / "artifacts"
    capture = artifacts / "capture"
    capture.mkdir(parents=True)
    _write_json(capture, "evaluation.json", {"result_parsed": [
        {"round": 1, "result": "success", "reason": "已打开设置"},
        {"round": 2, "result": "failed", "reason": "未打开显示页"},
    ]})

    export_results(source, output, [
        {"case_id": "SYS-1", "status": verdict, "manual_verdict": verdict, "run_dir": str(capture)},
    ], artifacts)

    with output.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.reader(file))
    assert [row[6:8] for row in rows[1:]] == [[expected, f"整例手工标记：{expected}"]] * 2
