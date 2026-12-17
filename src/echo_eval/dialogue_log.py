"""Keep original timing lines for this dialogue window. Never send the logcat file."""
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

_TAG = re.compile(rb"^\d\d-\d\d \d\d:\d\d:\d\d\.\d+\s+\d+\s+\d+\s+\w\s+(?:LogService\s*:\s*)?AISF_VOICE_TIM(?:E)?ING\s*:\s*(\{.*\})$")
_EVENTS = frozenset("WAKE_REQUESTED WAKE_ACCEPTED AUDIO_FIRST_SENT ASR_FIRST_TEXT ASR_TEXT ASR_FINAL "
                    "TTS_TEXT TTS_FIRST_AUDIO TTS_FIRST_OUTPUT INTERRUPT_REQUESTED INTERRUPT_STOPPED".split())
_FIELDS = frozenset("""version event origin time timezone time_basis wake_sequence run record_seq emitted_time
wake_source basis status latency_ms reason chain generation request_id session_id media_sequence direction pts_ms
payload_bytes observation scope association wake_requested_at wake_accepted_at first_audio_sent_at first_audio_sent_seq
utterance turn revision complete suppressed interrupted gap text_id part parts text text_length update_count text_status
request_turn output_epoch snapshot_reason interrupt_sequence confirmed user_id userId""".split())
LIMIT = 1024 * 1024


def _scope(e):
    return tuple(e.get(k) for k in ("run", "request_id", "generation", "session_id", "utterance"))


def original_lines(timeline: Path) -> bytes:
    raw = timeline.with_name("s50-timing.log")
    if not raw.is_file() or raw.is_symlink() or timeline.is_symlink():
        return b""
    rows = json.loads(timeline.read_bytes())
    if not isinstance(rows, list):
        return b""
    owned = {(r["run"], r["record_seq"]): r for r in rows if isinstance(r, dict)
             and isinstance(r.get("run"), str) and type(r.get("record_seq")) is int}
    scopes = {_scope(r) for r in owned.values() if r.get("event") in ("ASR_FINAL", "TTS_TEXT")
              and all(_scope(r))}
    result = bytearray()
    seen = set()
    with raw.open("rb") as stream:
        for line in stream:
            match = _TAG.fullmatch(line.rstrip(b"\r\n"))
            if not match:
                continue
            try:
                item = json.loads(match[1])
            except ValueError:
                continue
            if (not isinstance(item, dict) or not item.keys() <= _FIELDS
                    or any(isinstance(v, (list, dict)) for v in item.values())
                    or item.get("event") not in _EVENTS or not isinstance(item.get("run"), str)
                    or type(item.get("record_seq")) is not int):
                continue
            key = item["run"], item["record_seq"]
            source = owned.get(key)
            if source is None:
                # Final captions may flush during teardown after timeline.json closed.
                if item["event"] != "TTS_TEXT" or _scope(item) not in scopes:
                    continue
            elif any(source.get(k) != v for k, v in item.items()):
                continue
            if key in seen:
                continue
            if len(result) + len(line) > LIMIT:
                return b""  # prefer the structured timeline over a truncated original
            seen.add(key)
            result.extend(line)
    return bytes(result)


def upload_original_lines(client, job, case_id, name, timeline):
    try:
        content = original_lines(timeline)
    except (ValueError, OSError, TypeError):
        return
    if content:
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "s50-events.log"
            file.write_bytes(content)
            client.upload(job, case_id, Path(name).with_name(file.name).as_posix(), file)
