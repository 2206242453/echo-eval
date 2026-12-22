"""Read the cloud stages of one correlated S50 SecPerf utterance."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple

from echo_eval.time_display import beijing_iso


class SecPerfEvent(NamedTuple):
    epoch_ms: int
    fields: dict[str, str]
    line_number: int
    raw_line: str


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MAX_RAW_LOG_LINES = 64
_MAX_RAW_LOG_CHARS = 24_000
_UPLOAD_EVENTS = {
    "SCREENSHOT_UPLOAD_OK": "uploaded",
    "SCREENSHOT_UPLOAD_FAILED": "failed",
    "SCREENSHOT_UPLOAD_NOT_STARTED": "not_started",
}
_BUSINESS_REPLIES = {"UserOutput", "TaskStatusReport"}
LOGCAT_PID = re.compile(r"^\s*\d{2}-\d{2}\s+\S+\s+(\d+)\s+\d+\s+[VDIWEFS]\s+")
_PATHS = {
    "fast": "fast", "local_system": "fast",
    "medium": "slow", "gui_text": "slow",
    "slow": "slow", "gui_vision": "slow",
}


def control_paths(fields: dict[str, str]) -> set[str]:
    return {path for field in ("actualPath", "actual_path", "controlPath", "executionPath", "route", "path")
            if (path := _PATHS.get(fields.get(field, "").casefold()))}


def _time(ms: int) -> str:
    return beijing_iso(_EPOCH + timedelta(milliseconds=ms))


def _identifier(value: str | None) -> str | None:
    return value if value and value != "-" else None


def _task_assignment(fields: dict[str, str]) -> bool:
    return (fields.get("event") == "TX_WRITTEN" and fields.get("messageType") == "TaskAssignment"
            and fields.get("metadata") not in {"OVERSIZE", "INVALID_JSON"})


def _business_reply(fields: dict[str, str]) -> bool:
    return (fields.get("event") == "RX_RECEIVED" and fields.get("messageType") in _BUSINESS_REPLIES
            and fields.get("metadata") not in {"OVERSIZE", "INVALID_JSON"})


def cloud_feedback(fields: dict[str, str]) -> bool:
    return (
        (fields.get("stage"), fields.get("event")) == ("FEEDBACK", "RECEIVED")
        and fields.get("outcome") in {"CLOUD_SUBMITTED", "CLOUD_SUCCESS"}
        and fields.get("success") == "true"
        and _identifier(fields.get("trace")) is not None
        and _identifier(fields.get("clientSessionId")) is not None
    )


def accepted_cloud_assembly(fields: dict[str, str]) -> bool:
    return (
        (fields.get("stage"), fields.get("event")) == ("CLOUD", "ASSEMBLY_END")
        and fields.get("accepted") == "true"
        and _identifier(fields.get("trace")) is not None
        and _identifier(fields.get("clientSessionId")) is not None
    )


def cloud_turn_marker(fields: dict[str, str]) -> bool:
    return cloud_feedback(fields) or accepted_cloud_assembly(fields)


def _window_task_write(
    window: tuple[SecPerfEvent, ...], submissions: list[SecPerfEvent], output: SecPerfEvent,
) -> tuple[SecPerfEvent | None, bool]:
    """Pair one large write within the turn, even if it lacks request metadata."""
    pid = LOGCAT_PID.search(output.raw_line)
    if not pid or not any(entry.line_number == output.line_number for entry in window):
        return None, False
    anchors = [
        entry for entry in submissions if (match := LOGCAT_PID.search(entry.raw_line)) and match[1] == pid[1]
    ]
    if not anchors:
        return None, False
    first = min(anchors, key=lambda entry: (entry.epoch_ms, entry.line_number))
    start = (first.epoch_ms, first.line_number)
    end = (output.epoch_ms, output.line_number)
    session = output.fields.get("clientSessionId")
    writes = []
    for entry in window:
        if not start <= (entry.epoch_ms, entry.line_number) < end:
            continue
        match = LOGCAT_PID.search(entry.raw_line)
        if not match or match[1] != pid[1]:
            continue
        fields = entry.fields
        stage, event = fields.get("stage"), fields.get("event")
        other_submit = cloud_turn_marker(fields) and (
            accepted_cloud_assembly(fields) or fields.get("outcome") == "CLOUD_SUBMITTED"
        ) and (fields.get("clientSessionId") != session or fields.get("trace") != first.fields.get("trace"))
        other_output = (
            (stage, event) == ("CLOUD", "RX_RECEIVED") and fields.get("messageType") == "UserOutput"
            and fields.get("clientSessionId") != session
        )
        if other_submit or other_output:
            return None, True
        if (stage, event) == ("CLOUD", "TX_WRITTEN") and (
            _task_assignment(fields) or (fields.get("metadata") == "LARGE" and
                _identifier(fields.get("messageType")) is None)
        ):
            writes.append(entry)
    if len(writes) != 1:
        return None, len(writes) > 1
    write = writes[0]
    if _identifier(write.fields.get("clientSessionId")) not in (None, session):
        return None, True
    return write, False


def _summary(session_status: str) -> dict[str, Any]:
    return {
        "session_status": session_status,
        "screenshot_status": "not_observed",
        "request_status": "not_observed",
        "reply_status": "not_observed",
        "execution_status": "not_observed",
    }


def attach_raw_logs(evidence: dict[str, Any], events: list[SecPerfEvent]) -> None:
    # Preserve the captured lines exactly. Keep evidence from both ends if
    # repeated streaming replies exceed the storage budget.
    ordered = sorted({event.line_number: event for event in events}.values(),
                     key=lambda event: (event.epoch_ms, event.line_number))
    if not ordered:
        return
    selected = []
    remaining_chars = _MAX_RAW_LOG_CHARS
    left, right = 0, len(ordered) - 1
    take_tail = False
    while left <= right and len(selected) < _MAX_RAW_LOG_LINES:
        if take_tail:
            event = ordered[right]
            right -= 1
        else:
            event = ordered[left]
            left += 1
        take_tail = not take_tail
        size = len(event.raw_line) + 1
        if size <= remaining_chars:
            selected.append(event)
            remaining_chars -= size
    selected.sort(key=lambda event: (event.epoch_ms, event.line_number))
    evidence["raw_log_lines"] = [event.raw_line for event in selected]
    if len(selected) < len(ordered):
        evidence["raw_log_omitted"] = len(ordered) - len(selected)


def plan_log_events(events: list[SecPerfEvent], plan: str) -> list[SecPerfEvent]:
    active_threads: set[str] = set()
    related = []
    for event in events:
        fields = event.fields
        stage = fields.get("stage")
        thread = fields.get("thread", "")
        event_plan = fields.get("plan")
        if stage == "CONTROL":
            if event_plan == plan:
                related.append(event)
            if fields.get("event") == "START":
                if event_plan == plan:
                    active_threads.add(thread)
                else:
                    active_threads.discard(thread)
            elif fields.get("event") == "END" and (event_plan == plan or not event_plan):
                active_threads.discard(thread)
        elif stage == "ACTION" and (event_plan == plan or (not event_plan and thread in active_threads)):
            related.append(event)
    return related


def _cloud_execution(
    events: list[SecPerfEvent],
    plan_events: dict[str, list[int]],
    session: str | None,
    request_index: int | None,
    traced: bool,
) -> tuple[str | None, str | None]:
    explicit = [
        plan for plan, indices in plan_events.items()
        if session and {_identifier(events[i].fields.get("clientSessionId")) for i in indices} - {None} == {session}
    ]
    if len(explicit) == 1:
        return explicit[0], "session_id"
    if len(plan_events) != 1:
        return None, None
    plan, indices = next(iter(plan_events.items()))
    if any(
        (event_session := _identifier(events[i].fields.get("clientSessionId"))) and event_session != session
        for i in indices
    ):
        return None, None
    if traced:
        return plan, "trace"
    if not session or request_index is None:
        return None, None
    start = next((i for i in indices if events[i].fields.get("event") == "START"), None)
    if start is None or start <= request_index:
        return None, None
    # Compact logs do not put the session ID on CONTROL. Only associate a
    # single cloud plan with a single completed reply before its START.
    completed = [
        fields for entry in events[request_index + 1:start]
        if (fields := entry.fields).get("stage") == "CLOUD" and fields.get("event") == "RX_RECEIVED"
        and fields.get("messageType") == "UserOutput" and fields.get("streamStatus") == "Completed"
    ]
    if len(completed) == 1 and completed[0].get("clientSessionId") == session:
        return plan, "window"
    return None, None


def summarize_cloud(
    events: list[SecPerfEvent], *, traced: bool = False, later_replies: tuple[SecPerfEvent, ...] = (),
    input_events: tuple[SecPerfEvent, ...] = (),
    wss_window: tuple[SecPerfEvent, ...] = (),
) -> tuple[dict[str, Any] | None, str | None]:
    """Return evidence and the associated cloud plan, when either is observed."""
    uploads: list[int] = []
    requests: list[int] = []
    feedback: list[int] = []
    assemblies: list[int] = []
    unavailable: int | None = None
    plans: dict[str, list[int]] = {}
    for i, entry in enumerate(events):
        fields = entry.fields
        stage, event, plan = fields.get("stage"), fields.get("event"), fields.get("plan", "")
        if stage == "CLOUD":
            if event in _UPLOAD_EVENTS:
                uploads.append(i)
            elif _task_assignment(fields):
                requests.append(i)
            elif event == "SESSION_UNAVAILABLE":
                unavailable = i
            elif traced and accepted_cloud_assembly(fields):
                assemblies.append(i)
        elif stage == "CONTROL" and plan.startswith("cloud_") and event in ("START", "END"):
            plans.setdefault(plan, []).append(i)
        elif traced and cloud_feedback(fields):
            feedback.append(i)

    seeds = uploads + requests + feedback + assemblies
    sessions = {
        session for i in seeds if (session := _identifier(events[i].fields.get("clientSessionId")))
    }
    related = list(input_events)
    if len(sessions) > 1:
        evidence = _summary("ambiguous")
        attach_raw_logs(evidence, related)
        return evidence, None
    if not sessions and unavailable is not None and not seeds and not (traced and plans):
        evidence = {**_summary("unavailable"), "observed_at": _time(events[unavailable].epoch_ms)}
        attach_raw_logs(evidence, [*related, events[unavailable]])
        return evidence, None
    if not seeds and not (traced and plans):
        return None, None

    session = next(iter(sessions), None)
    evidence = _summary("matched" if session else "unconfirmed")
    request_index = None
    if session:
        evidence["client_session_id"] = session
        session_requests = [i for i in requests if events[i].fields.get("clientSessionId") == session]
        request_index = session_requests[-1] if session_requests else None
        session_uploads = [i for i in uploads if events[i].fields.get("clientSessionId") == session]
        session_feedback = [i for i in feedback if events[i].fields.get("clientSessionId") == session]
        submissions = [i for i in session_feedback if events[i].fields["outcome"] == "CLOUD_SUBMITTED"]
        session_assemblies = [i for i in assemblies if events[i].fields.get("clientSessionId") == session]
        related.extend(events[i] for i in (*session_uploads, *session_requests, *session_feedback, *session_assemblies))
        if session_assemblies:
            evidence["assembly_ended_at"] = _time(events[session_assemblies[0]].epoch_ms)
        if session_feedback or session_assemblies:
            evidence["actual_path"] = "slow"
            if submissions:
                evidence["submitted_at"] = _time(events[submissions[0]].epoch_ms)
            if (submissions or session_assemblies) and request_index is None:
                evidence["request_status"] = "submitted"
            successful = next((events[i] for i in session_feedback if events[i].fields["outcome"] == "CLOUD_SUCCESS"), None)
            if successful is not None:
                evidence.update(execution_status="succeeded", execution_feedback_at=_time(successful.epoch_ms))

        attached = None
        matching_upload = None
        if request_index is not None:
            request = events[request_index].fields
            file_reference = request.get("fileUUID")
            attached = _identifier(file_reference)
            matching_upload = next((
                i for i in reversed(session_uploads) if i < request_index and attached
                and events[i].fields.get("event") == "SCREENSHOT_UPLOAD_OK"
                and events[i].fields.get("fileUUID") == attached
            ), None)
            evidence["request_at"] = _time(events[request_index].epoch_ms)
            evidence["actual_path"] = "slow"
            evidence["request_status"] = (
                "sent_with_image" if matching_upload is not None
                else "sent_without_image" if file_reference == "-" or request.get("hasFileUUID") == "false"
                else "sent_image_unverified"
            )
            if attached:
                evidence["request_file_uuid"] = attached

        if session_uploads:
            preceding_uploads = [i for i in session_uploads if request_index is None or i < request_index]
            upload_index = matching_upload if matching_upload is not None else (
                preceding_uploads[-1] if preceding_uploads else session_uploads[-1]
            )
            upload = events[upload_index].fields
            status = _UPLOAD_EVENTS[upload["event"]]
            if status == "uploaded" and not _identifier(upload.get("fileUUID")) and upload.get("hasFileUUID") != "true":
                status = "not_observed"
            evidence.update(screenshot_status=status, screenshot_at=_time(events[upload_index].epoch_ms))
            for field, key in (("reason", "screenshot_reason"), ("fileUUID", "screenshot_file_uuid")):
                if value := _identifier(upload.get(field)):
                    evidence[key] = value
            if upload.get("jpegBytes", "").isdigit():
                evidence["screenshot_bytes"] = int(upload["jpegBytes"])

        after = request_index if request_index is not None else min(
            [*session_uploads, *submissions, *session_assemblies], default=0,
        )
        # Once a unique session is identified, a reply can still be safely
        # attributed after another utterance starts. Untagged plans cannot.
        replies = [
            entry for entry in (*events[after + 1:], *later_replies)
            if entry.epoch_ms >= events[after].epoch_ms and (fields := entry.fields).get("stage") == "CLOUD"
            and fields.get("clientSessionId") == session and _business_reply(fields)
        ]
        related.extend(replies)
        # The first reply may be a task status. Only the first UserOutput
        # measures WSS latency, including a streaming fragment before Completed.
        if request_index is not None:
            output = next((entry for entry in replies if entry.fields["messageType"] == "UserOutput"), None)
            if len(session_requests) != 1:
                evidence["wss_output_status"] = "ambiguous_request"
            elif output is not None:
                evidence.update(
                    wss_output_status="measured", wss_match="session_id", first_output_at=_time(output.epoch_ms),
                    wss_first_output_ms=output.epoch_ms - events[request_index].epoch_ms,
                )
            else:
                evidence["wss_output_status"] = "status_only" if replies else "no_output"
        elif session_feedback or session_assemblies:
            evidence["wss_output_status"] = "unmatched_request"
            if output := next((entry for entry in replies if entry.fields["messageType"] == "UserOutput"), None):
                evidence["first_output_at"] = _time(output.epoch_ms)
                write, ambiguous = _window_task_write(
                    wss_window, [events[i] for i in (*session_assemblies, *submissions)], output,
                )
                if write:
                    evidence.update(
                        wss_output_status="measured", wss_match="time_window",
                        request_at=_time(write.epoch_ms), wss_first_output_ms=output.epoch_ms - write.epoch_ms,
                    )
                    related.append(write)
                elif ambiguous:
                    evidence["wss_output_status"] = "ambiguous_window"
        if replies:
            reply = replies[0]
            fields = reply.fields
            evidence.update(
                reply_status="received", reply_at=_time(reply.epoch_ms), reply_message_type=fields["messageType"],
            )
            if task_id := _identifier(fields.get("taskId")):
                evidence["reply_task_id"] = task_id

    plan, match = _cloud_execution(events, plans, session, request_index, traced)
    if plan:
        evidence.update(execution_plan=plan, execution_match=match, actual_path="slow")
        related.extend(plan_log_events(events, plan))
        for i in plans[plan]:
            entry = events[i]
            fields = entry.fields
            if fields.get("event") == "START":
                evidence.update(execution_status="started", execution_started_at=_time(entry.epoch_ms))
                continue
            success = fields.get("success")
            if success in ("true", "false"):
                evidence["execution_status"] = "succeeded" if success == "true" else "failed"
            evidence["execution_finished_at"] = _time(entry.epoch_ms)
            actions = fields.get("actions", "").strip("[]")
            if actions:
                evidence["execution_actions"] = [action.strip() for action in actions.split(",") if action.strip()]
    attach_raw_logs(evidence, related)
    return evidence, plan
