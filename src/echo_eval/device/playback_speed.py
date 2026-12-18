"""Read the active Mango TV MediaSession without changing playback."""
from __future__ import annotations

import math
import re
import unicodedata
from typing import Any

from echo_eval.device.adb import AdbClient, AdbError
from echo_eval.device.media_session import media_dump, select_session, timing_fields

MANGO_PACKAGE = "com.mgtv.auto"

# This only decides whether to collect evidence. The expected result may be
# "keep normal speed" even when the utterance explicitly asks for a new rate.
_SPEED_HINT = re.compile(
    r"倍速|倍率|播放速度|播放速率|正常速度|恢复速度|原速|半速|调速|"
    r"[0-9零一二两三四五六七八九十半]倍(?:$|[，。！？,!.?]|放|播|的?速度|半|来播)|[0-9][xX×](?![0-9])"
)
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
    status, fields, _ = select_session(dump, package)
    if status != "playing":
        return _unknown(package, "inactive" if status in ("paused", "buffering") else status)
    try:
        speed = float(fields["speed"])
    except (KeyError, ValueError):
        return _unknown(package, "unavailable")
    if not math.isfinite(speed) or speed <= 0:
        return _unknown(package, "unavailable")
    return {"package": package, "status": "playing", "speed": speed, **timing_fields(fields)}


def read_mango_playback(adb: AdbClient, package: str = MANGO_PACKAGE) -> dict[str, Any]:
    try:
        return parse_mango_playback(media_dump(adb), package)
    except (AdbError, OSError):
        return _unknown(package, "error")
