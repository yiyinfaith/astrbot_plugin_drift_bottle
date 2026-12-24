"""解析扔漂流瓶时写在内容末尾的选项：-p 戳一戳，-t 3天 定时。"""

from __future__ import annotations

import re
import time
from datetime import datetime, tzinfo

UNITS = {
    "分钟": 60, "m": 60, "小时": 3600, "h": 3600, "天": 86400, "d": 86400,
    "周": 604800, "个月": 2592000, "月": 2592000, "年": 31536000,
}  # fmt: skip
LONGEST = 10 * 365 * 86400
_DELAY = rf"\d{{1,6}}\s*(?:{'|'.join(UNITS)})"
_DATE = r"\d{4}-\d{1,2}-\d{1,2}(?:\s+\d{1,2}:\d{2})?"
_POKE = re.compile(r"(?:^|\s)-p$")
_TIMER = re.compile(rf"(?:^|\s)-t\s*({_DATE}|{_DELAY})$")
# 写对了但没放在末尾。-t 3d 这样的只看开头，写在中间更可能是命令行
_MISPLACED = re.compile(
    rf"(?:^|\s)-t\s*(?:{_DATE}|\d{{1,6}}\s*(?:分钟|小时|天|周|个月|月|年))(?=\s)|\A-t\s*{_DELAY}(?=\s)"
)
# 末尾像是定时但写得不对：-t 后面最多两段，并且是数字或带时间的说法；或者全是数字和时间单位，例如 1 小时 30 分钟。
# 其他的 -t 是正文，例如命令行
_MISTAKE = re.compile(
    r"(?:^|\s)-t(?:[ \t]*(?=\d|\S*[今明后下年月日号周天时点分])\S+(?:[ \t]+\S+)?"
    r"|[ \t]*\d[\d \t:：/.\-年个月日号周天小时点分钟半后以mhd]*)?$"
)


class TimerError(Exception):
    """时间写得不对，消息直接给群友看"""


def next_new_year(tz: tzinfo | None) -> str:
    """示例里用的日期，保证还没过去"""
    return f"{datetime.now(tz).year + 1}-01-01"


def _example(tz: tzinfo | None) -> str:
    return f"可以写成 -t 3天、-t 12小时 或 -t {next_new_year(tz)}"


def options(text: str, tz: tzinfo | None) -> tuple[str, bool, int]:
    """从末尾取出选项，返回 (内容, 要不要戳一戳, 开放时间戳)；没有定时时时间戳为 0。"""
    text, poke, open_at = text.strip(), False, 0
    while True:
        if match := _POKE.search(text):
            poke = True
        elif not open_at and (match := _TIMER.search(text)):
            open_at = _moment(match[1], tz)
        else:
            break
        text = text[: match.start()].rstrip()
    if not open_at and (_MISPLACED.search(text) or _MISTAKE.search(text)):
        raise TimerError(f"没看懂定时的时间，请写在内容的最后面，{_example(tz)}")
    return text, poke, open_at


def _moment(value: str, tz: tzinfo | None) -> int:
    now = int(time.time())
    if value[:5].endswith("-"):
        try:
            layout = "%Y-%m-%d %H:%M" if ":" in value else "%Y-%m-%d"
            moment = datetime.strptime(re.sub(r"\s+", " ", value), layout)
            open_at = int((moment.replace(tzinfo=tz) if tz else moment).timestamp())
        except (ValueError, OSError, OverflowError):
            raise TimerError(f"没有 {value} 这个日期，{_example(tz)}") from None
    else:
        number = re.match(r"\d+", value)[0]
        open_at = now + int(number) * UNITS[value[len(number) :].strip()]
    if open_at <= now:
        raise TimerError("定时的时间已经过了，请写一个以后的时间")
    if open_at > now + LONGEST:
        raise TimerError("定时太久了，最多 10 年")
    return open_at
