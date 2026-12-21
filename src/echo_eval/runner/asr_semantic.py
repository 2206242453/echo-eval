"""One cloud-side comparison batch, independent of the GUI and screenshot ASR jobs."""
from __future__ import annotations

import json
import sys
import time

from echo_eval.judge.asr_semantic import classify_pair, judge_pairs


def review_case(pairs: list[dict], *, chat=None, sleep=time.sleep) -> dict:
    # A bad model reply must never undo a numeric or punctuation match in the same case.
    for attempt in range(3):
        try:
            return {"items": judge_pairs(pairs, chat=chat)}
        except Exception as exc:
            failure = type(exc).__name__
            if attempt < 2:
                sleep(2 ** attempt)
    items = []
    for pair in pairs:
        verdict = classify_pair(pair["text"], pair["asr_text"])
        same, reason = verdict or (False, "转写复核未完成，保守判为不同")
        items.append({"index": pair["index"], "same": same, "reason": reason,
                      "source": "rule" if verdict else "fallback"})
    return {"items": items, "failure": failure}


if __name__ == "__main__":
    print(json.dumps(review_case(json.load(sys.stdin.buffer)), ensure_ascii=False))
