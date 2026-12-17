"""Map v2 monotonic-anchor times to the microphone's device wall clock."""
from datetime import datetime
from functools import lru_cache
from threading import Lock

_FORMAT = "%Y-%m-%d %H:%M:%S.%f %z"
_LOCK = Lock()


def _ms(value):
    return round(datetime.strptime(value, _FORMAT).timestamp() * 1000)


@lru_cache(maxsize=16)
def _samples(run):
    # A run is the SDK process UUID. The turn and continuous log readers share it.
    return {}


def observe_clock(event):
    """Preserve the wire time. Only correct a gross, corroborated wall-clock jump.

    Emission can lag observation (especially for playback and buffered captions).
    Freeze the lower envelope of three independent, near-synchronous observations.
    Never replace individual timestamps by the time of log delivery.
    """
    event.pop("clock_offset_ms", None)
    run, seq = event.get("run"), event.get("record_seq")
    if (event.get("version") != 2 or event.get("time_basis") != "monotonic_anchor"
            or not isinstance(run, str) or not run or type(seq) is not int):
        return
    try:
        delta = _ms(event["emitted_time"]) - _ms(event["time"])
    except (TypeError, ValueError, KeyError, OverflowError, OSError):
        return
    if abs(delta) < 60000:
        return
    with _LOCK:
        offsets = _samples(run)
        if "offset" not in offsets and event.get("event") in (
            "WAKE_REQUESTED", "WAKE_ACCEPTED", "AUDIO_FIRST_SENT", "ASR_FIRST_TEXT",
            "ASR_TEXT", "ASR_FINAL", "ASR_TEXT_PROGRESS", "TTS_TEXT_PROGRESS", "TTS_FIRST_AUDIO",
        ):
            offsets.setdefault(seq, delta)
            if len(offsets) > 32:
                offsets.pop(next(iter(offsets)))
            earliest = min(offsets.values())
            if sum(x - earliest <= 100 for x in offsets.values()) >= 3:
                offsets["offset"] = earliest
        offset = offsets.get("offset")
    if offset is not None and -100 <= delta - offset <= 10000:
        event["clock_offset_ms"] = offset


def device_event_ms(event):
    """Read the calibrated timestamp if available without altering original evidence."""
    try:
        value = _ms(event["time"])
        offset = event.get("clock_offset_ms")
        if type(offset) is int:
            return value + offset
        # Historical timelines and initial samples may lack a trusted correction.
        if (event.get("version") == 2 and event.get("time_basis") == "monotonic_anchor"
                and event.get("emitted_time") and abs(_ms(event["emitted_time"]) - value) >= 60000):
            return None
        return value
    except (TypeError, ValueError, KeyError, OverflowError, OSError):
        return None
