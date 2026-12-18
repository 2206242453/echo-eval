"""Read the active Mango TV MediaSession without changing playback."""
from __future__ import annotations

import math
import re
import unicodedata
from typing import Any

from echo_eval.device.adb import AdbClient, AdbError

MANGO_PACKAGE = "com.mgtv.auto"
MEDIA_SESSION_TIMEOUT_SEC = 2.0

# This only decides whether to collect evidence. The expected result may be
# "keep normal speed" even when the utterance explicitly asks for a new rate.
_SPEED_HINT = re.compile(
    r"倍速|倍率|播放速度|播放速率|正常速度|恢复速度|原速|半速|调速|"
    r"[0-9零一二两三四五六七八九十半]倍(?:$|[，。！？,!.?]|放|播|的?速度|半|来播)|[0-9][xX×](?![0-9])"
)
_PACKAGE = re.compile(r"(?m)^[ \t]*package\s*=\s*([^\s,]+)[ \t]*\r?$")
_STATE = re.compile(r"(?m)^[ \t]*(?:state\s*=\s*)?PlaybackState\s*\{([^{}]*?)(?:,\s*actions\s*=|\})")
_PLAYING = re.compile(r"^(?:3|(?:STATE_)?PLAYING(?:\s*\(3\))?)$", re.I)

PLAYBACK_SPEED_GUIDE = """芒果TV播放倍速判定：
- 先看操作后播放器的明确倍率或倍速面板的选中项。截图能确认成功或失败时以截图为准。“倍速”入口、菜单中未选中的数字、助手口头回复和画面在动都不能证明具体倍率。
- 截图无法确认倍率时，才比较本条语料 device_state.before.mango_playback 和 device_state.after.mango_playback。它们来自 ADB dumpsys media_session，仅 status=playing 且 speed 为有效数值时可用。1.0 表示正常，0.5 表示半速。根据预期结果判断，注意否定、保持原速和不支持的档位。
- 设定绝对倍率看执行后读数，要求切换、相对变化或保持不变时须比较同一播放器前后读数。前后已是同一目标值不能证明发生切换。读数缺失、冲突或未更新不能单独证明调速成功。position_ms 和 updated_ms 是播放器上报的位置和更新时间，不是截图时间。
- 读数仅能辅助判断倍率，不能证明打开了倍速面板、切换了节目或满足其他独立要求。理由中注明截图依据或 ADB 前后倍率。"""


def is_playback_speed_step(*texts: str) -> bool:
    return any(_SPEED_HINT.search("".join(unicodedata.normalize("NFKC", text).split())) for text in texts if text)


def _unknown(package: str, status: str) -> dict[str, Any]:
    return {"package": package, "status": status, "speed": None}


def parse_mango_playback(dump: str, package: str = MANGO_PACKAGE) -> dict[str, Any]:
    """Keep fields from one playing session only, never titles or other apps' metadata."""
    packages = list(_PACKAGE.finditer(dump))
    playing = []
    status = "other_app" if packages else "unavailable"
    for index, match in enumerate(packages):
        if match[1] != package:
            continue
        end = packages[index + 1].start() if index + 1 < len(packages) else len(dump)
        block = dump[match.end():end]
        status = "unavailable"
        if re.search(r"(?mi)^\s*active\s*=\s*false\b", block):
            status = "inactive"
            continue
        state = _STATE.search(block)
        if not state:
            continue
        # AOSP writes both 'position' and 'buffered position'. Ignore custom
        # actions, which can contain arbitrary app-provided text.
        fields = {}
        for field in state[1].split(","):
            key, _, value = field.partition("=")
            if key.strip() in ("actions", "custom actions", "error"):
                break
            fields[key.strip()] = value.strip()
        if not _PLAYING.fullmatch(fields.get("state", "")):
            status = "inactive"
            continue
        playing.append(fields)
    if not playing:
        return _unknown(package, status)
    if len(playing) != 1:
        return _unknown(package, "ambiguous")
    fields = playing[0]
    try:
        speed = float(fields["speed"])
    except (KeyError, ValueError):
        return _unknown(package, "unavailable")
    if not math.isfinite(speed) or speed <= 0:
        return _unknown(package, "unavailable")
    result = {"package": package, "status": "playing", "speed": speed}
    for key, output in (("position", "position_ms"), ("updated", "updated_ms")):
        if re.fullmatch(r"[0-9]{1,19}", fields.get(key, "")):
            result[output] = int(fields[key])
    return result


def read_mango_playback(adb: AdbClient, package: str = MANGO_PACKAGE) -> dict[str, Any]:
    try:
        # Media metadata is UTF-8 even on Windows hosts using a different code page.
        proc = adb.run(
            ["-s", adb.serial, "shell", "dumpsys media_session"],
            timeout=MEDIA_SESSION_TIMEOUT_SEC, text=False,
        )
        return parse_mango_playback(proc.stdout.decode("utf-8", errors="replace"), package)
    except (AdbError, OSError):
        return _unknown(package, "error")
