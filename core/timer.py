"""解析「扔漂流瓶 内容 -t 3天」里的时间。"""

from __future__ import annotations

import re
import time
from datetime import datetime, tzinfo

UNITS = {
    "分钟": 60, "m": 60, "小时": 3600, "h": 3600, "天": 86400, "d": 86400,
    "周": 604800, "个月": 2592000, "月": 2592000, "年": 31536000,
}  # fmt: skip
LONGEST = 10 * 365 * 86400
EXAMPLE = "可以写成 -t 3天、-t 12小时 或 -t 2027-01-01"
_DELAY = rf"\d{{1,6}}\s*(?:{'|'.join(UNITS)})"
_DATE = r"\d{4}-\d{1,2}-\d{1,2}(?:\s+\d{1,2}:\d{2})?"
_FLAG = re.compile(rf"(?:^|\s)-t\s*({_DATE}|{_DELAY})(?=\s|$)")
_UNKNOWN = re.compile(r"(?:^|\s)-t(?:\s+\S+)?$")


class TimerError(Exception):
    """时间写得不对，消息直接给群友看"""


def take(text: str, tz: tzinfo | None) -> tuple[str, int]:
    """取出定时，返回 (去掉定时后的内容, 开放时间戳)；没有定时时时间戳为 0。"""
    match = _FLAG.search(text)
    if match is None:
        if _UNKNOWN.search(text):
            raise TimerError(f"没看懂定时的时间，{EXAMPLE}")
        return text, 0
    now = int(time.time())
    value = match[1]
    if value[:5].endswith("-"):
        try:
            layout = "%Y-%m-%d %H:%M" if ":" in value else "%Y-%m-%d"
            moment = datetime.strptime(re.sub(r"\s+", " ", value), layout)
            open_at = int((moment.replace(tzinfo=tz) if tz else moment).timestamp())
        except (ValueError, OSError, OverflowError):
            raise TimerError(f"没有 {value} 这个日期，{EXAMPLE}") from None
    else:
        number = re.match(r"\d+", value)[0]
        open_at = now + int(number) * UNITS[value[len(number) :].strip()]
    if open_at <= now:
        raise TimerError("定时的时间已经过了，请写一个以后的时间")
    if open_at > now + LONGEST:
        raise TimerError("定时太久了，最多 10 年")
    return f"{text[: match.start()]}{text[match.end() :]}".strip(), open_at
