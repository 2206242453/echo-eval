import csv
import json
from pathlib import Path

import pytest

from echo_eval.runner.path_success import job_path_success


EMPTY_ASR_MATCH = {path: {"passed": 0, "count": 0} for path in ("overall", "fast", "medium", "slow")}
EMPTY_DIAGNOSTICS = {
    "asr_accuracy": {"passed": 0, "count": 0},
    "judge_errors": dict.fromkeys(EMPTY_ASR_MATCH, 0),
}


def _write_json(folder: Path, filename: str, data) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_counts_each_mixed_path_round_by_its_own_judgment(tmp_path):
    capture = tmp_path / "capture"
    _write_json(capture, "case.json", {"case_id": "MIX", "rounds": [
        {"round_index": 1, "source_row": 2, "category": "快路径 ", "utterances": ["调高音量"], "expected": "音量提高"},
        {"round_index": 2, "source_row": 3, "category": "中路径", "utterances": ["点击设置"], "expected": "打开设置页"},
        {"round_index": 2, "source_row": 4, "category": "慢路径", "utterances": ["点左上角", "点第二个图标"], "expected": "显示详情"},
    ]})
    _write_json(capture, "evaluation.json", {"result_parsed": [
        {"round": 2, "expectation": "打开设置页", "result": "failed"},
        {"round": 1, "result": "success"},
        {"final_result": "整体", "result": "failed"},
    ]})
    result = {"case_id": "MIX", "status": "failed", "run_dir": str(capture)}
    counts = job_path_success({
        "auto": {"cases": [result]},
        "manual_pass": {"cases": [{**result, "manual_verdict": "passed"}]},
        "manual_fail": {"cases": [{**result, "manual_verdict": "failed"}]},
    }, tmp_path)

    assert counts["auto"] == {
        "overall": {"passed": 1, "count": 2},
        "fast": {"passed": 1, "count": 1},
        "medium": {"passed": 0, "count": 1},
        "slow": {"passed": 0, "count": 0},
        "asr_match": EMPTY_ASR_MATCH,
        **EMPTY_DIAGNOSTICS,
    }
    for verdict in ("manual_pass", "manual_fail"):
        expected = {
            path: {"passed": count if verdict == "manual_pass" else 0, "count": count}
            for path, count in {"overall": 4, "fast": 1, "medium": 1, "slow": 2}.items()
        }
        assert counts[verdict] == {**expected, "asr_match": EMPTY_ASR_MATCH, **EMPTY_DIAGNOSTICS}

    evidence = job_path_success({
        key: {"cases": [{**result, "manual_verdict": value}]}
        for key, value in (("auto", None), ("pass", "passed"), ("fail", "failed"))
    }, tmp_path, include_verdicts=True)
    assert evidence["auto"]["verdicts"]["MIX"] == ["passed", "failed", None, None]
    assert evidence["pass"]["verdicts"]["MIX"] == ["passed"] * 4
    assert evidence["fail"]["verdicts"]["MIX"] == ["failed"] * 4


def test_resolves_legacy_categories_and_keeps_unclassified_utterances_in_overall(tmp_path):
    source = tmp_path / "snapshot.csv"
    with source.open("w", encoding="utf-8", newline="") as file:
        csv.writer(file).writerows([
            ("用例 ID", "用例名称", "轮次", "文本语料", "预期结果", "用例分类"),
            ("LEGACY", "旧样例", 1, "调高音量", "音量提高", "快路径"),
            ("LEGACY", "旧样例", 2, "点击设置", "打开设置页", "中路径"),
            ("ERROR", "异常样例", 1, "点上方图标", "进入节目页", "慢路径"),
            ("SKIP", "跳过样例", 1, "调低音量", "音量降低", "快路径"),
        ])
    capture = tmp_path / "capture"
    _write_json(capture, "case.json", {"case_id": "LEGACY", "rounds": [
        {"round_index": 1, "source_row": 2, "utterances": ["调高音量"], "expected": "音量提高"},
        {"round_index": 2, "source_row": 3, "category": "", "utterances": ["点击设置"], "expected": "打开设置页"},
    ]})
    _write_json(capture, "run_meta.json", {"evaluation": {"result_parsed": [
        {"expectation": "音量提高", "result": "success"},
        {"expectation": "打开设置页", "result": "failed"},
    ]}})
    counts = job_path_success({"job": {"source": str(source), "cases": [
        {"case_id": "LEGACY", "status": "failed", "run_dir": str(capture)},
        {"case_id": "ERROR", "status": "error"},
        {"case_id": "SKIP", "status": "skipped"},
    ]}}, tmp_path)

    assert counts["job"] == {
        "overall": {"passed": 1, "count": 2},
        "fast": {"passed": 1, "count": 1},
        "medium": {"passed": 0, "count": 0},
        "slow": {"passed": 0, "count": 0},
        "asr_match": EMPTY_ASR_MATCH,
        **EMPTY_DIAGNOSTICS,
    }


def test_separates_numbered_results_and_keeps_compound_failures_unscored(tmp_path):
    capture = tmp_path / "capture"
    _write_json(capture, "case.json", {"case_id": "MULTI", "rounds": [
        {"round_index": 1, "source_row": 2, "category": "快路径", "utterances": ["声音大一点", "屏幕暗一点"],
         "expected": "1. 音量提高\n2. 亮度下降"},
        {"round_index": 2, "source_row": 3, "category": "中路径", "utterances": ["点击设置", "点击通知"],
         "expected": "1. 打开设置页\n2. 显示通知设置"},
        {"round_index": 3, "source_row": 4, "category": "慢路径", "utterances": ["点上方图标", "点右侧按钮"],
         "expected": "打开节目详情"},
        {"round_index": 4, "source_row": 5, "category": "慢路径", "utterances": ["点圆形按钮", "点绿色图标"],
         "expected": "节目开始播放"},
        {"round_index": 5, "source_row": 6, "category": "中路径", "utterances": ["点击字幕", "点击播放"],
         "expected": "1. 显示字幕\n2. 开始播放"},
    ]})
    _write_json(capture, "evaluation.json", {"result_parsed": [
        {"expectation": "亮度下降", "result": "failed"},
        {"expectation": "音量提高", "result": "success"},
        {"round": 2, "result": "success"},
        {"round": 2, "result": "failed"},
        {"expectation": "打开节目详情", "result": "failed"},
        {"expectation": "节目开始播放", "result": "success"},
        {"expectation": "显示字幕", "result": "success"},
        {"final_result": "整体", "result": "failed"},
    ]})
    counts = job_path_success({"job": {"cases": [{
        "case_id": "MULTI", "status": "failed", "run_dir": str(capture),
    }]}}, tmp_path, include_verdicts=True)

    assert counts["job"]["verdicts"]["MULTI"] == [
        "passed", "failed", "passed", "failed", None, None, "passed", "passed", "passed", None,
    ]
    assert {key: counts["job"][key] for key in EMPTY_ASR_MATCH} == {
        "overall": {"passed": 2, "count": 4},
        "fast": {"passed": 1, "count": 2},
        "medium": {"passed": 1, "count": 2},
        "slow": {"passed": 0, "count": 0},
    }


def test_error_counts_only_confirmed_command_prefix(tmp_path):
    capture = tmp_path / "capture"
    _write_json(capture, "case.json", {"case_id": "ERROR", "rounds": [
        {"round_index": 1, "source_row": 2, "category": "快路径", "utterances": ["声音大一点"]},
        {"round_index": 2, "source_row": 3, "category": "中路径", "utterances": ["点击设置", "点击通知"]},
        {"round_index": 3, "source_row": 4, "category": "慢路径", "utterances": ["点右边的图标"]},
    ]})
    _write_json(capture, "timeline.json", {"wake": {"text": "唤醒设备"}, "steps": [
        {"index": 1, "source_row": 2, "round_index": 1, "text": "声音大一点"},
        {"index": 2, "source_row": 3, "round_index": 2, "text": "点击设置"},
        {"index": 2, "source_row": 3, "round_index": 2, "text": "点击通知"},
    ]})
    counts = job_path_success({"job": {"cases": [{
        "case_id": "ERROR", "status": "error", "run_dir": str(capture),
    }]}}, tmp_path)

    assert counts["job"] == {
        "overall": {"passed": 0, "count": 2},
        "fast": {"passed": 0, "count": 1},
        "medium": {"passed": 0, "count": 1},
        "slow": {"passed": 0, "count": 0},
        "asr_match": EMPTY_ASR_MATCH,
        **EMPTY_DIAGNOSTICS,
    }


def test_legacy_single_utterance_counts_without_a_path_or_round(tmp_path):
    capture = tmp_path / "capture"
    _write_json(capture, "case.json", {"case_id": "DEMO", "steps": [{"text": "点击设置"}]})
    result = {"case_id": "DEMO", "run_dir": str(capture)}
    counts = job_path_success({
        "passed": {"cases": [{**result, "status": "passed"}]},
        "failed": {"cases": [{**result, "status": "failed"}]},
    }, tmp_path)

    for verdict in ("passed", "failed"):
        assert counts[verdict] == {
            "overall": {"passed": int(verdict == "passed"), "count": 1},
            "fast": {"passed": 0, "count": 0},
            "medium": {"passed": 0, "count": 0},
            "slow": {"passed": 0, "count": 0},
            "asr_match": EMPTY_ASR_MATCH,
            **EMPTY_DIAGNOSTICS,
        }


def test_matches_asr_and_gui_verdicts_per_utterance(tmp_path):
    capture = tmp_path / "mixed"
    _write_json(capture, "case.json", {"case_id": "MIX", "rounds": [
        {"round_index": 1, "source_row": 2, "category": "快路径", "utterances": ["声音大一点", "屏幕暗一点"],
         "expected": "1. 音量提高\n2. 亮度下降"},
        {"round_index": 2, "source_row": 3, "category": "慢路径", "utterances": ["点上方图标", "点右侧按钮"],
         "expected": "1. 打开节目详情\n2. 开始播放"},
        {"round_index": 3, "source_row": 4, "category": "慢路径", "utterances": ["点绿色按钮"],
         "expected": "进入新页面"},
    ]})
    _write_json(capture, "evaluation.json", {"result_parsed": [
        {"expectation": "亮度下降", "result": "failed"},
        {"expectation": "音量提高", "result": "success"},
        {"expectation": "打开节目详情", "result": "failed"},
        {"expectation": "开始播放", "result": "success"},
    ]})
    _write_json(capture, "latency_summary.json", {"asr_tail": {"utterances": [
        {"index": 3, "text": "点上方图标", "text_differs": False},
        {"index": 2, "text": "屏幕暗一点", "text_differs": True},
        {"index": 1, "text": "声音大一点", "text_differs": False},
        {"index": 4, "text": "点右侧按钮", "text_differs": None},
        {"index": 5, "text": "点绿色按钮", "text_differs": False},
    ]}})
    result = {"case_id": "MIX", "status": "failed", "run_dir": str(capture)}
    metrics = job_path_success({
        "auto": {"cases": [result]},
        "manual_fail": {"cases": [{**result, "manual_verdict": "failed"}]},
    }, tmp_path)

    assert metrics["auto"]["fast"] == {"passed": 1, "count": 2}
    assert metrics["auto"]["slow"] == {"passed": 0, "count": 1}
    assert metrics["auto"]["asr_accuracy"] == {"passed": 3, "count": 4}
    assert metrics["auto"]["asr_match"]["fast"] == {"passed": 1, "count": 1}
    assert metrics["auto"]["asr_match"]["slow"] == {"passed": 0, "count": 1}
    assert metrics["manual_fail"]["asr_match"]["fast"] == {"passed": 0, "count": 1}
    assert metrics["manual_fail"]["asr_match"]["slow"] == {"passed": 0, "count": 2}


def test_matching_asr_execution_errors_require_a_confirmed_utterance(tmp_path):
    capture = tmp_path / "partial"
    _write_json(capture, "case.json", {"case_id": "PARTIAL", "rounds": [
        {"round_index": 1, "source_row": 2, "category": "快路径", "utterances": ["调高音量"]},
        {"round_index": 2, "source_row": 3, "category": "慢路径", "utterances": ["点黄色图标"]},
    ]})
    _write_json(capture, "timeline.json", {"steps": [{"index": 1, "text": "调高音量"}]})
    _write_json(capture, "run_meta.json", {"latency": {"asr_tail": {"utterances": [
        {"index": 1, "text": "调高音量", "text_differs": False},
        {"index": 2, "text": "点黄色图标", "text_differs": False},
    ]}}})
    counts = job_path_success({"job": {"cases": [
        {"case_id": "PARTIAL", "status": "error", "run_dir": str(capture)},
    ]}}, tmp_path, include_verdicts=True)["job"]

    assert counts["verdicts"]["PARTIAL"] == ["error", None]
    assert counts["asr_match"]["fast"] == {"passed": 0, "count": 1}
    assert counts["asr_match"]["slow"] == {"passed": 0, "count": 0}


def _rate_case(tmp_path, steps, *, status="failed", manual=None, obj="系统操控"):
    folder = tmp_path / "sample"
    _write_json(folder, "case.json", {"case_id": "C", "object": obj, "rounds": [
        {"round_index": i, "source_row": i + 1, "category": category,
         "utterances": [text], "expected": f"结果{i}"}
        for i, (text, category, _, _) in enumerate(steps, 1)
    ]})
    _write_json(folder, "evaluation.json", {"result_parsed": [
        {"round": i, "result": outcome}
        for i, (_, _, outcome, _) in enumerate(steps, 1) if outcome
    ]})
    _write_json(folder, "latency_summary.json", {"asr_tail": {"utterances": [
        {"index": i, "text": text, "text_differs": not matched}
        for i, (text, _, _, matched) in enumerate(steps, 1)
    ]}})
    _write_json(folder, "timeline.json", {"steps": [
        {"index": i, "text": text} for i, (text, *_) in enumerate(steps, 1)
    ]})
    case = {"case_id": "C", "status": status, "manual_verdict": manual, "run_dir": str(folder)}
    return job_path_success({"job": {"cases": [case]}}, tmp_path, include_verdicts=True)["job"]


def test_standalone_wake_is_not_scored_or_renumbered(tmp_path):
    metrics = _rate_case(tmp_path, [
        ("打开芒果TV", "快路径", "success", False),
        (" 小翼 管家！", "慢路径", "success", True),
        ("小翼管家", "中路径", "failed", True),
        ("打开小翼管家", "慢路径", "success", True),
        ("小翼管家，返回桌面", "快路径", "failed", True),
    ])
    assert metrics["overall"] == {"passed": 2, "count": 3}
    assert metrics["medium"]["count"] == 0
    assert metrics["asr_match"]["overall"] == {"passed": 1, "count": 2}
    assert metrics["asr_match"]["fast"] == {"passed": 0, "count": 1}
    assert metrics["verdicts"]["C"] == ["passed", "passed", "failed", "passed", "failed"]


@pytest.mark.parametrize("opening", ["打开芒果TV", "打开设置", "请帮我打开一下网易云音乐。", "启动【哔哩哔哩】", "打开自定义播放器"])
def test_failed_app_launch_counts_itself_but_not_later_success_or_failure(tmp_path, opening):
    steps = [
        (opening, "快路径", "failed", False),
        ("点推荐", "慢路径", "success", True),
        ("返回", "快路径", "failed", True),
    ]
    stats = _rate_case(tmp_path, steps, obj="自定义播放器")
    assert stats["overall"] == stats["fast"] == {"passed": 0, "count": 1}
    assert stats["slow"]["count"] == 0
    assert stats["asr_match"] == EMPTY_ASR_MATCH
    assert stats["verdicts"]["C"] == ["failed", "passed", "failed"]
    reviewed = _rate_case(tmp_path, steps, obj="自定义播放器", manual="passed")
    assert reviewed["overall"] == {"passed": 3, "count": 3}


def test_first_command_after_a_wake_and_manual_review(tmp_path):
    steps = [
        ("小翼管家", "慢路径", "success", True),
        ("打开爱奇艺", "慢路径", "success", True),
        ("点搜索", "慢路径", "failed", True),
    ]
    stats = _rate_case(tmp_path, steps)
    assert stats["overall"] == {"passed": 1, "count": 2}
    reviewed = _rate_case(tmp_path, steps, manual="failed")
    assert reviewed["asr_match"]["slow"] == reviewed["overall"] == {"passed": 0, "count": 1}


@pytest.mark.parametrize("opening", ["打开声音", "打开蓝牙", "打开无线局域网", "点击播放"])
def test_app_launch_after_another_failure_starts_a_new_chain(tmp_path, opening):
    metrics = _rate_case(tmp_path, [
        (opening, "快路径", "failed", True),
        ("打开芒果TV", "快路径", "success", True),
        ("点击播放", "慢路径", "success", True),
    ])
    assert metrics["overall"] == metrics["asr_match"]["overall"] == {"passed": 2, "count": 3}


def test_failed_screen_chain_does_not_block_direct_settings_or_new_app(tmp_path):
    metrics = _rate_case(tmp_path, [
        ("打开芒果TV", "快路径", "success", True),
        ("点顶部的电视剧", "慢路径", "failed", True),
        ("点第一个视频", "慢路径", "success", False),
        ("音量调到50%", "快路径", "success", True),
        ("点暂停图标", "慢路径", "failed", True),
        ("打开网易云音乐", "快路径", "success", True),
        ("点推荐", "慢路径", "success", True),
    ])
    assert metrics["overall"] == {"passed": 4, "count": 5}
    assert metrics["slow"] == {"passed": 1, "count": 2}
    assert metrics["asr_accuracy"] == {"passed": 6, "count": 7}
    assert metrics["control_excluded"] == {"C": [3, 5]}
    assert metrics["verdicts"]["C"][2] == "passed"


def test_legacy_judge_errors_keep_asr_evidence_but_leave_gui_denominator(tmp_path):
    _rate_case(tmp_path, [
        ("打开芒果TV", "快路径", None, True),
        ("小翼管家", "慢路径", None, True),
        ("点画面中间", "慢路径", None, False),
    ], status="error")
    folder = tmp_path / "sample"
    _write_json(folder, "evaluation.json", {"backend": "vl", "result_parsed": None})
    case = {"case_id": "C", "status": "error", "run_dir": str(folder)}
    rates = job_path_success({
        "voice": {"cases": [case]},
        "text": {"cases": [case], "input_mode": "text"},
    }, tmp_path, include_verdicts=True)
    assert rates["voice"]["overall"]["count"] == 0
    assert rates["voice"]["asr_match"]["overall"]["count"] == 0
    assert rates["voice"]["judge_errors"] == {"overall": 2, "fast": 1, "medium": 0, "slow": 1}
    assert rates["voice"]["asr_accuracy"] == {"passed": 1, "count": 2}
    assert rates["text"]["asr_accuracy"]["count"] == 0
    assert rates["voice"]["verdicts"]["C"] == ["error", "error", "error"]


def test_no_launch_verdict_or_recording_error_does_not_prove_a_failed_launch(tmp_path):
    steps = [("打开网易云音乐", "快路径", None, True), ("点发现", "慢路径", "success", True)]
    partial = _rate_case(tmp_path, steps)
    assert partial["overall"] == {"passed": 1, "count": 1}
    assert partial["verdicts"]["C"] == [None, "passed"]
    error = _rate_case(tmp_path, steps, status="error")
    assert error["overall"] == {"passed": 0, "count": 2}
    assert error["verdicts"]["C"] == ["error", "error"]
