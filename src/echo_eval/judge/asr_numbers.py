# 与 VoxTest voxtest/asr_numbers.py 同步，独立部署的现场 Agent 不依赖 VoxTest。
"""只规范识别比对用的数字，保留原始台词、字幕和协议匹配用的文本。"""

import re
import unicodedata


_DIGITS = str.maketrans("零〇一二两三四五六七八九", "001223456789")
_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}
_NUMBER = re.compile(r"负?[0-9零〇一二两三四五六七八九十百千万亿]+(?:[.点][0-9零〇一二两三四五六七八九]+)?%?")


def _integer(text: str) -> str:
    digits = text.translate(_DIGITS)
    if digits.isdecimal():
        return digits  # 保留逐位读出的年份、号码和前导零。
    total = section = 0
    pending = ""
    previous = previous_section = float("inf")
    for char in digits:
        if char.isdecimal():
            pending += char
            continue
        unit = _UNITS[char]
        if len(pending) > 12:
            return text
        if unit >= 10000:
            if unit >= previous_section or not (pending or section):
                return text
            total += (section + int(pending or 0)) * unit
            section, previous, previous_section = 0, float("inf"), unit
        else:
            if unit >= previous or not pending and (unit != 10 or section):
                return text
            section += int(pending or 1) * unit
            previous = unit
        pending = ""
    if len(pending) > 12:
        return text
    # “一百二”等省略读法有歧义，不能直接按“一百零二”处理。
    if len(pending) == 1 and previous > 10 and (section or total):
        return text
    return str(total + section + int(pending or 0))


def _number(match: re.Match) -> str:
    value = match[0]
    whole, _, fraction = value.removeprefix("负").removesuffix("%").replace(".", "点").partition("点")
    result = _integer(whole)
    if not result.isdecimal():
        return value
    if fraction:
        result += "点" + fraction.translate(_DIGITS)
    if value.startswith("负"):
        result = "负" + result
    return "百分之" + result if value.endswith("%") else result


def normalize_numbers(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=[0-9]),(?=[0-9]{3}(?:[^0-9]|$))", "", text)
    text = re.sub(r"(?<![0-9])[-−](?=[0-9])", "负", text)
    return _NUMBER.sub(_number, text)
