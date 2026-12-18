"""Canonical task-evaluation utterances from the SecControl SDK 2192f870 rules."""
from __future__ import annotations

import re
import unicodedata


SDK_UTTERANCE_GUIDE = """秒控 SDK 语料规则。每次只下发一个肯定、具体的操作，省略客套词、连接词和无关方位。
· 语料使用日常语音转写的写法。utterance 与 sdkUtterance 的标点只允许使用中文逗号和句号，优先省略标点。删除片名、曲名或控件文字中的其他标点和符号，例如「简.爱」说「点击简爱」。百分比用「百分之」表示，小数倍速用「点」表示，保留原数值。
· 点击：使用「点击」加实际显示文字，例如「点击电影」。图标、图片或同名控件用最短的可见特征定位，例如「点击黄色图标」「点击第一行第三个」。若清理标点后目标不明确，或目标文字含动作词可能被 SDK 截断，请在 utterance 给出最短的可见特征或方位点击语料。
· 滑动：使用「向上滑」「向下滑」「向左滑」「向右滑」。SDK 的滑动轨迹沿屏幕中心线，起点和终点各偏离中心约三分之一屏。只选择能被默认轨迹触及的区域，方位和区域名不拼到指令里。
· 播放控制：当前播放器有对应操作时使用独立的播放器规则。点选片名或曲名时用点击语料。
· 芒果TV和网易云音乐的搜索：当前画面可见搜索入口或输入框时，优先返回一个 action=search 的一句话候选，searchQuery 填一个具体的片名、歌名或歌手名，例如「后会友期」或「周杰伦」。程序下发「搜索」加关键词。这个候选的预期是显示相关搜索结果，单纯打开搜索页的点击仍是另一项操作。
· 网易云音乐：可见当前歌曲的未收藏按钮时，生成一句「收藏」，action=click，sdkUtterance=收藏，expected 写明当前歌曲显示为已收藏。收藏列表入口和已收藏按钮按各自当前状态设计，不能当作收藏当前歌曲。每日推荐入口用「每日推荐」。
· 系统设置：可见的对应控件可用「蓝牙设置」「无线网设置」「查看账号」「静音」「取消静音」「增大音量」「减小音量」「调亮屏幕」「调暗屏幕」「音量调到百分之50」「亮度调到百分之50」「音量调高百分之10」「亮度调低百分之10」「音量调到3档」「亮度调到3档」「开启夜间模式」「关闭夜间模式」。设置百分比与相对增减表达不同。
· 导航：同义的可见返回、桌面或系统设置入口可用「返回」「回到桌面」「打开设置」。在 S50 首页的对应 App 图标可用「打开芒果TV」「打开网易云音乐」。
点击候选只为与可见目标等价的标准动作填写 sdkUtterance，并保留实际显示文字或定位语料。播放器直达操作按独立的播放器规则填写。"""

PLAYER_DISCOVERY_GUIDE = """播放器识别与直达语料：
· 画面确实处于视频播放页或显示当前音乐播放界面/有效迷你播放器时，额外返回 player 对象。视频填 kind=video，音乐填 kind=music。普通节目列表、节目详情和预览卡片不属于当前播放器。
· controlsVisible 表示当前能否看到该播放器的进度、播放或选集控制栏。视频控制栏隐去时，只有屏幕正中央明显位于视频画面内且没有弹窗、广告、会员提示、登录遮挡或可点击按钮，才设 tapCenterSafe=true。由程序点击实际截图中央唤出控制栏，不另造坐标候选。
· 视频可生成「快进10秒」「快退10秒」「二倍速」「半倍速」「原速」，连续剧有相邻剧集时可生成「上一集」「下一集」，已有播放或暂停控件也可用「播放」「暂停」。如需小数倍速，用「倍速调到一点五」这样的说法。
· 芒果TV正在播放视频且支持调整倍速时，生成一项直接设置倍速的 media 候选，例如「二倍速」，已是二倍速时用「原速」。一次语料直接调整，不先点击倍速菜单或再点选数值。
· 音乐可生成「播放」「暂停」「上一首」「下一首」「快进10秒」「快退10秒」。播放、暂停要与当前状态相反，上一首或下一首应符合当前播放列表；快退在进度足够、快进在还剩足够时长时生成。
· 每项播放器直达候选的 action 为 media，sdkUtterance 只包含一条标准指令。用进度跳转、倍速指示、集号、曲名、播放图标等可见变化描述 expected。每种操作列一次，例如同一画面只选一个快进量，不同时列出指令和同义控件点击。"""

PLAYER_VERIFY_GUIDE = """播放器直达验证：
· 快进、快退或定位用前后播放时间或进度条位置判断，正常播放导致的少量进度变化不足以证明跳转。
· 倍速优先按速率指示或选中项判断，切换内容按集号、节目或曲目名称、高亮条目判断，播放暂停按可辨识的状态提示判断。
· 唤出控件需要出现操作栏或进度条，画面内容变化不足以证明。"""

SWIPE_UTTERANCES = {"up": "向上滑", "down": "向下滑", "left": "向左滑", "right": "向右滑"}

_NAVIGATION = {"返回", "回到桌面", "打开设置"}
_PLAY_PAUSE = {"播放", "继续播放", "恢复播放", "接着播放", "继续播", "暂停", "暂停播放", "暂停一下", "先暂停"}
_EPISODES = {"上一集", "下一集"}
_TRACKS = {
    "上一首", "上一曲", "切上一首", "上一首歌", "播放上一首",
    "下一首", "下一曲", "切下一首", "下一首歌", "播放下一首",
}
_SPEED_PRESETS = {"原速", "原速播放", "正常速度", "正常倍速", "恢复正常速度", "恢复速度", "正常播放速度", "半速", "半倍速"}
_SEEK_PRESETS = {"快进", "帮忙快进", "快进一下", "快退", "帮忙快退", "快退一下"}
_MEDIA = _PLAY_PAUSE | _EPISODES | _TRACKS | _SPEED_PRESETS | _SEEK_PRESETS | {"停止播放", "播放暂停切换"}
_SYSTEM_SETTINGS = {
    "蓝牙设置", "无线网设置", "查看账号",
    "静音", "取消静音", "增大音量", "减小音量", "调亮屏幕", "调暗屏幕",
    "开启夜间模式", "关闭夜间模式",
}
_SPOKEN_DIGITS = str.maketrans("0123456789", "零一二三四五六七八九")
_DECIMAL_WHOLE = r"[0-9零一二两三四五六七八九十百千]+"
_DECIMAL_FRACTION = r"[0-9零一二两三四五六七八九]+"
_SPEED = re.compile(
    rf"(?:(?:[1-9]\d*(?:\.\d+)?|0\.\d+|[一二两三四五六七八九])倍速(?:播放)?"
    rf"|倍速调到{_DECIMAL_WHOLE}点{_DECIMAL_FRACTION})"
)
_DECIMAL_SPEED = re.compile(
    r"(?:(?:把|将)?(?P<setting>倍速|播放速度)?(?:调到|调至|设为|设到|调成|设成|调为|改为))?"
    rf"(?P<whole>{_DECIMAL_WHOLE})[.．点](?P<fraction>{_DECIMAL_FRACTION})(?P<unit>倍速(?:播放)?)?"
)
_TIME_NUMBER = r"(?:[0-9]+|[一二三四五六七八九十百两]+|半)"
_DURATION = rf"{_TIME_NUMBER}(?:\s*个)?\s*(?:小时|钟头|分钟|分|秒钟|秒)(?:\s*{_TIME_NUMBER}\s*(?:分钟|分|秒钟|秒))?"
_RELATIVE_SEEK = re.compile(rf"(?:快进|快退)\s*{_DURATION}")
_ABSOLUTE_SEEK = re.compile(rf"(?:跳到|跳转到|快进到|快退到|播放进度调到)\s*{_DURATION}")
_SETTING_LEVEL = re.compile(
    r"(?:音量|亮度)(?:(?:调到|调高|调低)(?:(?:100|\d{1,2})%"
    r"|百分之(?:100|\d{1,2}|[零一二两三四五六七八九十百]+))|调到\d+(?:档|格))"
)
_SETTING_PERCENT = re.compile(
    r"(?P<prefix>(?:把|将)?(?:音量|声音|(?:屏幕)?亮度)(?:调到|调至|设为|设到|调成|设成|调为|改为|"
    r"调高|提高|增加|增大|调大|调亮|调低|降低|减少|减小|调小|调暗))"
    r"(?P<value>[0-9]+(?:[.．][0-9]+)?)[%％]"
)
_COORDINATES = re.compile(r"((?:点击|点一下|点|按)\s*坐标\s*\d{1,4})\s*[，,、\sxX×*]\s*(\d{1,4})")
_COORDINATE_PAIR = re.compile(r"((?:点击|点一下|点)\s*\d{1,4})\s*[，,]\s*(\d{1,4})")
_CLICK_PREFIX = re.compile(r"^(?:点击|点一下|按一下|选择|点开|点)\s*(?P<label>.+)$")
_CLICK_DELIMITERS = re.compile(r"然后|再|接着|并且|之后|以后|[，。、；！？]|点击|点一下|按一下|选择|向[上下左右]|输入|搜索|查找")


def _spoken_speed(match: re.Match[str]) -> str:
    whole = match["whole"]
    fraction = match["fraction"].translate(_SPOKEN_DIGITS)
    if whole in ("0", "零") and fraction.rstrip("零") == "五":
        return "半倍速"
    if len(whole) == 1:
        whole = whole.translate(_SPOKEN_DIGITS)
    # A suffix like 五倍速 can trigger the SDK's integer speed match.
    return f"倍速调到{whole}点{fraction}"


def clean_spoken_text(text: str) -> str:
    """Strip unsupported symbols from speech text or literal labels."""
    text = unicodedata.normalize("NFC", text)
    cleaned = "".join(char for char in text if char.isalnum() or char in "，。" or char.isspace())
    return " ".join(cleaned.split())


def spoken_utterance(text: str) -> str:
    """Keep speech-friendly text while preserving the meaning of SDK numeric commands."""
    command = text.strip().rstrip("，。.")
    coordinate = _COORDINATES.fullmatch(command) or _COORDINATE_PAIR.fullmatch(command)
    if coordinate:
        return f"{coordinate[1]}，{coordinate[2]}"
    speed = _DECIMAL_SPEED.fullmatch(command)
    if speed and (speed["setting"] or speed["unit"]):
        return _spoken_speed(speed)
    percent = _SETTING_PERCENT.fullmatch(command)
    if percent:
        value = percent["value"].replace(".", "点").replace("．", "点")
        return f"{percent['prefix']}百分之{value}"
    return clean_spoken_text(text)


def recognized_sdk_utterance(utterance: str, scope: str) -> bool:
    if utterance in _NAVIGATION:
        return True
    if scope == "S50 首页":
        return utterance in ("打开芒果TV", "打开网易云音乐")
    if scope == "S50 设置":
        return utterance in _SYSTEM_SETTINGS or _SETTING_LEVEL.fullmatch(utterance) is not None
    if scope == "网易云音乐" and utterance in ("收藏", "点击收藏", "帮我点击收藏", "点击一下收藏", "每日推荐"):
        return True
    return scope in ("芒果TV", "网易云音乐") and (
        utterance in _MEDIA or _SPEED.fullmatch(utterance) is not None
        or _RELATIVE_SEEK.fullmatch(utterance) is not None or _ABSOLUTE_SEEK.fullmatch(utterance) is not None
    )


def recognized_player_utterance(utterance: str, kind: str | None) -> bool:
    """Accept one SDK playback instruction appropriate to the current player."""
    if kind not in ("video", "music"):
        return False
    if utterance in _PLAY_PAUSE or utterance in _SEEK_PRESETS or _RELATIVE_SEEK.fullmatch(utterance):
        return True
    if kind == "music":
        return utterance in _TRACKS
    return (
        utterance in _EPISODES or utterance in _SPEED_PRESETS
        or _SPEED.fullmatch(utterance) is not None or _ABSOLUTE_SEEK.fullmatch(utterance) is not None
    )


def sdk_click_utterance(label: str) -> str | None:
    # The SDK consumes at least one character before looking for a delimiter.
    # A delimiter within the target can match a shorter, unintended target.
    if _CLICK_DELIMITERS.search(label, 1):
        return None
    return f"点击{label}"


def sdk_search_utterance(query: str) -> str | None:
    query = clean_spoken_text(query).strip("，。 ")
    # Like the SDK, consume the first character before looking for a boundary.
    if not query or _CLICK_DELIMITERS.search(query, 1):
        return None
    return f"搜索{query}"


def normalize_click_utterance(utterance: str) -> str:
    match = _CLICK_PREFIX.fullmatch(utterance)
    if not match:
        return utterance
    label = match["label"]
    return sdk_click_utterance(label) or f"点{label}"
