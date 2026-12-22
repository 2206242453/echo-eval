"""Read SDK write-to-first-response timing independently of the gateway WSS metric."""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from echo_eval.device.secperf import _FIELD, _epoch_ms, _read_time
from echo_eval.device.secperf_cloud import LOGCAT_PID
from echo_eval.time_display import beijing_iso


TEXT_TIMING_LOGCAT_TAG = re.compile(r"\bAISF_TEXT_TIMING\s*:[^{]*(\{.*)")
_NODES = ("SDK_SUBMIT", "TX_WRITTEN", "FIRST_RESPONSE")
# The SDK and gateway convert their own monotonic clocks to wall time.
_CORRELATION_TOLERANCE = timedelta(milliseconds=50)


@dataclass(frozen=True)
class _SdkExchange:
    pid: str
    submitted: datetime
    written: datetime
    response: datetime
    duration_ms: int | float
    raw_lines: tuple[str, str, str]


def _sdk_time(value: Any) -> datetime | None:
    return _read_time(value.replace(" +", "+").replace(" -", "-")) if isinstance(value, str) else None


def _exchanges(raw: str) -> list[_SdkExchange]:
    groups: dict[tuple[str, str], dict[str, dict[str, str]]] = defaultdict(lambda: defaultdict(dict))
    decoder = json.JSONDecoder()
    for line in raw.splitlines():
        tag = TEXT_TIMING_LOGCAT_TAG.search(line)
        pid = LOGCAT_PID.search(line) if tag else None
        if not tag or not pid:
            continue
        try:
            fields, _ = decoder.raw_decode(tag[1])
        except ValueError:
            continue
        if not isinstance(fields, dict):
            continue
        trace, node = fields.get("trace_id"), fields.get("node")
        if not isinstance(trace, str) or not trace or node not in _NODES:
            continue
        # The SDK and LogService can mirror the same JSON record.
        groups[pid[1], trace][node].setdefault(json.dumps(fields, sort_keys=True), line)

    result = []
    for (pid, _), nodes in groups.items():
        if any(len(nodes.get(node, ())) != 1 for node in _NODES):
            continue
        records = [next(iter(nodes[node].items())) for node in _NODES]
        submit, tx, rx = (json.loads(payload) for payload, _ in records)
        task_seq = tx.get("task_seq")
        request = tx.get("request_id")
        if (type(task_seq) is not int or task_seq < 0 or rx.get("task_seq") != task_seq
                or not isinstance(request, str) or not request or rx.get("request_id") != request):
            continue
        duration = rx.get("since_ms")
        if (rx.get("since_node") != "TX_WRITTEN" or type(duration) not in (int, float)
                or not math.isfinite(duration) or duration < 0):
            continue
        submitted, written, response = (_sdk_time(event.get("time")) for event in (submit, tx, rx))
        if submitted and written and response and submitted <= written <= response:
            result.append(_SdkExchange(pid, submitted, written, response, duration,
                                       (records[0][1], records[1][1], records[2][1])))
    return result


def _linked_pid(cloud: dict[str, Any], submitted: datetime, output: datetime) -> str | None:
    pid_sets: dict[str, set[str]] = {"submit": set(), "output": set()}
    for line in cloud.get("raw_log_lines", ()):
        pid = LOGCAT_PID.search(line)
        if pid is None:
            continue
        fields = dict(_FIELD.findall(line))
        if fields.get("clientSessionId") != cloud.get("client_session_id"):
            continue
        epoch = fields.get("epochMs", "")
        ts = _read_time(fields.get("ts"))
        at = int(epoch) if epoch.isdecimal() else _epoch_ms(ts) if ts else None
        stage, event = fields.get("stage"), fields.get("event")
        if at == _epoch_ms(submitted) and (
            (stage, event) == ("CLOUD", "ASSEMBLY_END") and fields.get("accepted") == "true"
            or (stage, event) == ("FEEDBACK", "RECEIVED") and fields.get("outcome") == "CLOUD_SUBMITTED"
        ):
            pid_sets["submit"].add(pid[1])
        if (at == _epoch_ms(output) and (stage, event) == ("CLOUD", "RX_RECEIVED")
                and fields.get("messageType") == "UserOutput"):
            pid_sets["output"].add(pid[1])
    candidates = pid_sets["submit"] & pid_sets["output"]
    return next(iter(candidates)) if len(candidates) == 1 else None


def attach_sdk_timing(rows: list[dict[str, Any]], raw: str) -> None:
    """Join only unique same-process exchanges anchored at submission and business reply."""
    exchanges = _exchanges(raw)
    if not exchanges:
        return
    proposals = []
    for row in rows:
        cloud = row.get("cloud") or {}
        if cloud.get("session_status") != "matched":
            continue
        submitted = _read_time(cloud.get("assembly_ended_at") or cloud.get("submitted_at"))
        output = _read_time(cloud.get("first_output_at"))
        if not submitted or not output or output < submitted:
            continue
        pid = _linked_pid(cloud, submitted, output)
        if pid:
            candidates = [
                i for i, entry in enumerate(exchanges) if entry.pid == pid
                and abs(entry.submitted - submitted) <= _CORRELATION_TOLERANCE
                and abs(entry.response - output) <= _CORRELATION_TOLERANCE
            ]
            proposals.append((cloud, candidates))
    owners = Counter(i for _, candidates in proposals for i in candidates)
    for cloud, candidates in proposals:
        if len(candidates) != 1 or owners[candidates[0]] != 1:
            continue
        entry = exchanges[candidates[0]]
        cloud.update(sdk_first_response_ms=entry.duration_ms, sdk_tx_at=beijing_iso(entry.written),
                     sdk_first_response_at=beijing_iso(entry.response), sdk_raw_log_lines=list(entry.raw_lines))
