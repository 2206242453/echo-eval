"""Append task results to a copy of the original Excel or CSV dataset."""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from collections import Counter, defaultdict, deque
from copy import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Union

from echo_eval.cases.excel_cases import EvalCase, _expected_chunks_from_cell, _rows_from_csv, parse_cases_file
from echo_eval.time_display import beijing_iso


EVIDENCE_HEADERS = ("时延起点", "时延终点", "时延", "实际执行类型", "截图上传", "业务报文", "云侧回包", "云控执行")
HEADERS = ("执行结果", "评判摘要", *EVIDENCE_HEADERS)
STATUS_TEXT = {
    "passed": "通过", "failed": "失败", "error": "错误",
    "skipped": "已跳过", "cancelled": "已停止", "pending": "未执行",
}
CLOUD_STAGE_TEXT = {
    "screenshot_status": {
        "uploaded": "上传成功", "failed": "上传失败", "not_started": "未开始上传",
        "not_observed": "未观察到上传结果",
    },
    "request_status": {
        "sent_with_image": "已发出（带图）", "sent_without_image": "已发出（未带图）",
        "sent_image_unverified": "已发出（图片引用未核对）", "not_observed": "未观察到报文发出",
    },
    "reply_status": {"received": "已收到回包", "not_observed": "未观察到回包"},
    "execution_status": {
        "succeeded": "云控执行成功", "failed": "云控执行失败", "started": "已开始执行",
        "not_observed": "未观察到云控执行",
    },
}
CLOUD_SESSION_TEXT = {
    "unavailable": "云会话不可用", "ambiguous": "云链路归属不明确", "unconfirmed": "云会话未确认",
}
CellValue = Union[str, float, None]


def _read_json(path: Path, root: Path) -> dict[str, Any]:
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            return {}
        data = json.loads(resolved.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _case_evidence(run_dir: str, artifacts_root: Path) -> dict[str, dict]:
    folder = Path(run_dir).resolve() if run_dir else artifacts_root
    if folder == artifacts_root or not folder.is_relative_to(artifacts_root):
        return {}
    return {
        name: _read_json(folder / f"{name}.json", artifacts_root)
        for name in ("evaluation", "timeline", "latency_summary", "run_meta")
    }


def step_judgments(
    case: EvalCase, evaluation: dict, *, keep_partial_rows: set[int] | None = None,
) -> tuple[dict[int, list[dict]], dict]:
    """Use explicit round IDs when unambiguous, then the judged expectation text."""
    parsed = evaluation.get("result_parsed")
    records = [entry for entry in parsed if isinstance(entry, dict)] if isinstance(parsed, list) else []
    overall = next((item for item in records if item.get("final_result") is not None), {})
    items = [item for item in records if item.get("final_result") is None and item.get("result")]
    round_counts = Counter(round_.round_index for round_ in case.rounds)
    remaining = []
    by_round: dict[int, list[dict]] = defaultdict(list)
    for item in items:
        round_id = _integer(item.get("round", item.get("round_index")))
        if round_counts[round_id] == 1:
            by_round[round_id].append(item)
        else:
            remaining.append(item)

    by_expectation = defaultdict(deque)
    for index, item in enumerate(remaining):
        if expected := _normal_expectation(item.get("expectation")):
            by_expectation[expected].append(index)

    by_row: dict[int, list[dict]] = {}
    unmapped = []
    for round_ in case.rounds:
        if explicit := by_round.get(round_.round_index):
            by_row[round_.source_row] = explicit
        else:
            chunks = _expected_chunks_from_cell(round_.expected)
            unmapped.extend((round_.source_row, _normal_expectation(chunk)) for chunk in chunks)

    used: set[int] = set()
    unmatched = []
    for source_row, expected in unmapped:
        matches = by_expectation[expected]
        if matches:
            index = matches.popleft()
            used.add(index)
            by_row.setdefault(source_row, []).append(remaining[index])
        else:
            unmatched.append(source_row)
    # The judge is instructed to output expectations in order. Only match
    # anonymous items by position when the number of entries agrees exactly.
    unassigned = [item for i, item in enumerate(remaining) if i not in used]
    if len(unassigned) == len(unmatched) and all(not item.get("expectation") for item in unassigned):
        for source_row, item in zip(unmatched, unassigned):
            by_row.setdefault(source_row, []).append(item)
        unmatched.clear()
    for source_row in unmatched:
        # Avoid marking a row passed based on only part of its expectations.
        if keep_partial_rows is None or source_row not in keep_partial_rows:
            by_row.pop(source_row, None)
    return by_row, overall


def _normal_expectation(value: Any) -> str:
    value = re.sub(r"^\s*\d+[.、)）]\s*", "", str(value or ""))
    return "".join(value.split()).strip("。．.")


def _integer(value: Any) -> int:
    return int(value) if str(value).isdigit() else 0


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _datetime(value: Any) -> datetime | None:
    try:
        timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=timezone.utc)


def _timestamp(reference: datetime | None, offset: float | None, *, exact: bool = False) -> str | None:
    if reference is None or offset is None:
        return None
    stamp = reference + timedelta(seconds=offset)
    return beijing_iso(stamp, timespec="microseconds" if exact and stamp.microsecond % 1000 else "milliseconds")


def _step_latency(step: dict, fallback: dict, recording_start: datetime | None) -> tuple[CellValue, ...]:
    latency = step.get("latency") or {}
    if latency.get("mode") == "secperf" or fallback.get("mode") == "secperf":
        result = latency if latency.get("mode") == "secperf" else fallback
        end_key = "action_ended_at" if result.get("end_event") == "action_end" else "action_started_at"
        actual_path = result.get("actual_path")
        if str(result.get("plan") or "").startswith("cloud_") or actual_path == "medium":
            actual_path = "slow"
        return (
            _timestamp(_datetime(result.get("start_at")), 0, exact=True),
            _timestamp(_datetime(result.get(end_key)), 0, exact=True),
            _number(result.get("latency_sec")),
            {"fast": "快路径", "slow": "慢路径"}.get(actual_path),
        )
    if latency.get("status") != "measured" and fallback.get("status") == "measured":
        latency = {**latency, **fallback}
    else:
        latency = {**fallback, **latency}
    start_offset = next((value for raw in (
        step.get("latency_start_offset_sec"), step.get("play_end_offset_sec"),
        latency.get("start_offset_sec"), latency.get("latency_start_offset_sec"), latency.get("play_end_offset_sec"),
    ) if (value := _number(raw)) is not None), None)
    start_time = _datetime(step.get("latency_started_at")) or _datetime(step.get("play_ended_at"))
    start = _timestamp(start_time, 0.0) or _timestamp(recording_start, start_offset)
    seconds = _number(latency.get("latency_sec"))
    measured = latency.get("status") in ("measured", None) and seconds is not None
    if not measured:
        return start, None, None, None
    end_offset = _number(latency.get("action_offset_sec"))
    if start_time is not None and start_offset is not None and end_offset is not None:
        # Both offsets use the same rounded video origin. Anchor their delta to
        # the exact device event time so an immediate response keeps start=end.
        end = _timestamp(start_time, end_offset - start_offset)
    else:
        end = _timestamp(recording_start, end_offset)
    return start, end, seconds, None


def _cloud_results(step: dict, fallback: dict) -> tuple[CellValue, ...]:
    cloud = (step.get("latency") or {}).get("cloud") or fallback.get("cloud")
    if not isinstance(cloud, dict):
        return (None,) * len(CLOUD_STAGE_TEXT)

    screenshot, request, reply, execution = (
        labels.get(cloud.get(field)) for field, labels in CLOUD_STAGE_TEXT.items()
    )
    if cloud.get("screenshot_status") in ("failed", "not_started"):
        if isinstance(reason := cloud.get("screenshot_reason"), str) and reason.strip():
            screenshot = f"{screenshot}（{reason.strip()}）"
    elif cloud.get("screenshot_status") in (None, "not_observed"):
        screenshot = CLOUD_SESSION_TEXT.get(cloud.get("session_status"), screenshot)
    return screenshot, request, reply, execution


def _round_evidence(case: EvalCase, timeline: dict, summary: dict) -> dict[int, list[tuple[CellValue, ...]]]:
    expected_rows = [round_.source_row for round_ in case.rounds for _ in round_.utterances]
    source_rows = set(expected_rows)
    recording_start = _datetime(timeline.get("record_started_at"))
    timeline_steps = {
        _integer(item.get("index")) or pos: item
        for pos, item in enumerate(timeline.get("steps") or [], 1) if isinstance(item, dict)
    }
    summary_steps = {
        _integer(item.get("index")) or pos: item
        for pos, item in enumerate(summary.get("utterances") or [], 1) if isinstance(item, dict)
    }
    by_row: dict[int, list[tuple[CellValue, ...]]] = defaultdict(list)
    for index, source_row in enumerate(expected_rows, 1):
        step = timeline_steps.get(index) or {}
        fallback = summary_steps.get(index) or {}
        actual_source_row = _integer(step.get("source_row")) or source_row
        if actual_source_row in source_rows:
            by_row[actual_source_row].append((
                *_step_latency(step, fallback, recording_start),
                *_cloud_results(step, fallback),
            ))
    return by_row


def _combine_evidence(values: list[CellValue]) -> CellValue:
    if not any(value is not None for value in values):
        return None
    if len(values) == 1:
        return values[0]
    return "\n".join("—" if value is None else str(value) for value in values)


def _result_rows(source: Path, cases: list[dict], artifacts_root: Path) -> dict[int, tuple[CellValue, ...]]:
    results = {str(item["case_id"]): item for item in cases}
    rows = {}
    for case in parse_cases_file(source):
        result = results.get(case.case_id) or {}
        status = str(result.get("status") or "pending")
        manual_verdict = result.get("manual_verdict")
        evidence = _case_evidence(result.get("run_dir") or "", artifacts_root)
        meta = evidence.get("run_meta") or {}
        evaluation = evidence.get("evaluation") or meta.get("evaluation") or {}
        judgments, overall = step_judgments(case, evaluation)
        measures = _round_evidence(
            case, evidence.get("timeline") or {}, evidence.get("latency_summary") or meta.get("latency") or {},
        )
        for round_ in case.rounds:
            row = round_.source_row
            items = judgments.get(row) or []
            summary = ""
            row_status = status
            if status in ("error", "skipped", "cancelled"):
                summary = result.get("error") or meta.get("error") or ""
            if not summary:
                summary = "\n".join(dict.fromkeys(str(item["reason"]) for item in items if item.get("reason")))
                if not summary and overall.get("reason"):
                    summary = f"整例：{overall['reason']}"
            if manual_verdict in ("passed", "failed"):
                row_status = manual_verdict
                summary = f"整例手工标记：{STATUS_TEXT[row_status]}"
            elif items and status in ("passed", "failed"):
                row_status = "passed" if all(item.get("result") == "success" for item in items) else "failed"
            measurements = measures.get(row, [])
            evidence_values = (
                _combine_evidence([values[index] for values in measurements])
                for index in range(len(EVIDENCE_HEADERS))
            )
            rows[row] = (STATUS_TEXT.get(row_status, str(row_status)), summary or None, *evidence_values)
    return rows


def _csv_value(value: CellValue) -> str | float:
    if value is None:
        return ""
    if isinstance(value, str) and (value[:1] in ("\t", "\r", "\n") or value.lstrip()[:1] in ("=", "+", "-", "@")):
        return "'" + value
    return value


def _export_csv(source: Path, output: Path, results: dict[int, tuple[CellValue, ...]]) -> None:
    rows = _rows_from_csv(source)
    width = max(map(len, rows), default=0)
    with output.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        for number, row in enumerate(rows, 1):
            suffix = HEADERS if number == 1 else results.get(number, (None,) * len(HEADERS))
            writer.writerow(row + [""] * (width - len(row)) + [_csv_value(value) for value in suffix])


def _export_xlsx(source: Path, output: Path, results: dict[int, tuple[CellValue, ...]]) -> None:
    try:
        from openpyxl import load_workbook
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise RuntimeError("导出 Excel 需要 openpyxl，请安装后重试") from exc

    book = load_workbook(source, keep_vba=source.suffix.lower() == ".xlsm")
    try:
        sheet = book.active
        source_width = sheet.max_column
        for offset, width in enumerate((14, 55, 37, 37, 14, 18, 38, 25, 22, 22), 1):
            column = get_column_letter(source_width + offset)
            sheet.column_dimensions[column].width = width
        for row, values in [(1, HEADERS), *results.items()]:
            template = sheet.cell(row, source_width)
            for offset, value in enumerate(values, 1):
                cell = sheet.cell(row, source_width + offset)
                cell._style = copy(template._style)
                if isinstance(value, str):
                    cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
                    cell.data_type = "s"
                else:
                    cell.value = value
                cell.number_format = '0.0#####" s"' if isinstance(value, float) else "General"
                alignment = copy(cell.alignment)
                alignment.wrap_text = True
                cell.alignment = alignment
        book.save(output)
    finally:
        book.close()


def export_results(source: Path, output: Path, cases: list[dict], artifacts_root: Path) -> None:
    rows = _result_rows(source, cases, artifacts_root.resolve())
    if source.suffix.lower() in (".xlsx", ".xlsm"):
        _export_xlsx(source, output, rows)
    else:
        _export_csv(source, output, rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Copy a dataset and append task results")
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("artifacts_root", type=Path)
    args = parser.parse_args()
    try:
        export_results(args.source, args.output, json.load(sys.stdin), args.artifacts_root)
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
