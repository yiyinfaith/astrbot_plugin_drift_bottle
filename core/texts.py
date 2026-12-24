"""发到聊天里的文字。"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import datetime, tzinfo

from .store import Attachment, Bottle
from .timer import next_new_year

# 各平台写在文字里就会 @ 到人的格式：Discord、Slack、QQ 官方、飞书、KOOK 等
MENTION = re.compile(r"@(?=everyone|here|all|channel)|<(?=[@!]|at\b|qqbot)|\((?=(?:met|rol)\))", re.IGNORECASE)

# 适配器收不到「引用了哪条消息」的平台，只能写编号
NO_QUOTE = (
    "kook", "slack", "dingtalk", "mattermost", "wecom",
    "wecom_ai_bot", "weixin_official_account", "line", "misskey",
)  # fmt: skip

LABELS = {"image": "图片", "video": "视频", "record": "语音", "file": "文件"}


def harmless(platform: str, text: str) -> str:
    """让群友写的 @所有人 之类的文字不生效；QQ 个人号的文字本来就不会变成 @，原样返回"""
    return text if platform == "aiocqhttp" else MENTION.sub(lambda match: f"{match[0]}\u200b", text)


# 机器人发过的消息里瓶子编号的位置。只认固定的位置，瓶子正文里也可能提到别的编号
_CARD = re.compile(r"\A(?:.*漂流瓶.*\n)?编号：(\d{1,18})$", re.MULTILINE)
_NOTICE = re.compile(
    r"\A(?:.*\n)??(?:💌|🍾 你的|💌 回应已经\S{2,5}|已经举报|🌊 漂流瓶已经扔进大海，编号是) (\d{1,18})(?= 号漂流瓶|，|$)",
    re.MULTILINE,
)
_REPLIED = re.compile(r"\A(?:.*\n)??💌 \d+ 号漂流瓶有新的回应\n来自：(.*)$", re.MULTILINE)
_PICKED = re.compile(r"\A(?:.*\n)??🍾 你的 \d+ 号漂流瓶漂了 (.+)，被人捡到了\Z")
_TAKEN = re.compile(r"\A📮 你扔出的漂流瓶，(\d{4}-\d\d-\d\d \d\d:\d\d) 被 .* 捡走$", re.MULTILINE)
_SENT = re.compile(r"\A(?:.*\n)??💌 回应已经\S{2,5} \d+ 号漂流瓶")
_LOGGED = re.compile(r"^💌 回应（\d+ 条）\n(.*?)（\d{4}-\d\d-\d\d \d\d:\d\d）：", re.MULTILINE)
_HINT = re.compile(r"不方便引用就写上编号 (\d{1,18})\Z")


def bottle_number(text: str) -> int | None:
    """从机器人发过的消息里认出瓶子编号；拆成几条的长瓶子看最后一条末尾的提示。"""
    text = text.strip()
    match = _CARD.search(text) or _HINT.search(text) or _NOTICE.search(text)
    return int(match[1]) if match else None


def outdated(quoted: str, bottle: Bottle, tz: tzinfo | None) -> bool:
    """扔瓶子的人引用的是不是瓶子放回海里以前的消息，那时捡到的可能是另一个人。

    放回时回应会清空，消息里写回应的人就对不上了；再被捡到时，漂了多久也对不上。
    """

    def plain(name: str) -> str:
        return re.sub(r"[\W_]", "", name)  # Telegram 会去掉 Markdown 记号，只比较文字

    quoted = quoted.strip()
    if match := _PICKED.search(quoted):
        return bottle.picked_at is not None and match[1] != duration(bottle.picked_at - bottle.sea_at)
    if match := _TAKEN.search(quoted):
        return bottle.picked_at is not None and match[1] != when(bottle.picked_at, tz)
    if _SENT.search(quoted):
        return not any(bottle.sender.same(note.author) for note in bottle.replies)
    match = _REPLIED.search(quoted) or _LOGGED.search(quoted)
    return match is not None and plain(match[1]) not in {plain(note.author.name) for note in bottle.replies}


def duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86400
    if minutes < 60:
        return f"{minutes} 分钟"
    if hours < 24:
        return f"{hours} 小时 {minutes % 60} 分钟" if minutes % 60 else f"{hours} 小时"
    return f"{days} 天 {hours % 24} 小时" if hours % 24 else f"{days} 天"


def size(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.2f} GB"


def contents(attachments: list[Attachment]) -> str:
    counts = {kind: sum(a.kind == kind for a in attachments) for kind in LABELS}
    units = {"image": "张", "video": "个", "record": "条", "file": "个"}
    return "、".join(f"{count} {units[kind]}{LABELS[kind]}" for kind, count in counts.items() if count)


def preview(bottle: Bottle, limit: int = 20) -> str:
    text = re.sub(r"\s+", " ", bottle.content).strip()
    text = f"{text[:limit]}…" if len(text) > limit else text
    marks = []
    for kind, label in LABELS.items():
        if count := sum(a.kind == kind for a in bottle.attachments):
            marks.append(f"[{label}×{count}]" if count > 1 else f"[{label}]")
    return " ".join(filter(None, [text, "".join(marks)]))


def when(timestamp: int, tz: tzinfo | None) -> str:
    return datetime.fromtimestamp(timestamp, tz).strftime("%Y-%m-%d %H:%M")


def card(bottle: Bottle, title: str, tz: tzinfo | None, missing: list[Attachment], hint: str = "") -> str:
    end = bottle.picked_at or int(time.time())
    drift = f"{when(bottle.open_at, tz)} 以后才能被捡到" if bottle.sealed else f"漂了 {duration(end - bottle.sea_at)}"
    lines = [
        title,
        f"编号：{bottle.id}",
        f"来自：{bottle.sender.name}",
        f"时间：{when(bottle.thrown_at, tz)}（{drift}）",
    ]
    if bottle.content:
        lines.append(f"内容：{bottle.content}")
    for item in bottle.attachments:
        if item.kind != "image":
            lines.append(f"{LABELS[item.kind]}：{item.name}（{size(item.size)}）")
    if bottle.poke:
        lines.append("👉 还戳了戳你")
    if missing:
        lines.append(f"（有 {len(missing)} 个附件已经丢失）")
    if bottle.cleaned:
        lines.append(f"（有 {bottle.cleaned} 个附件保存到期，已经清理）")
    if bottle.replies:
        lines += ["", f"💌 回应（{len(bottle.replies)} 条）"]
        lines += [f"{note.author.name}（{when(note.at, tz)}）：{note.content}" for note in bottle.replies[-20:]]
    if hint:
        lines += ["", hint]
    return "\n".join(lines)


def mine(
    thrown: list[Bottle],
    thrown_total: int,
    picked: list[Bottle],
    picked_total: int,
    page: int,
    pages: int,
    command: str,
    tz: tzinfo | None,
) -> str:
    def rows(items: list[Bottle], line: Callable[[Bottle], str]) -> list[str]:
        return [f"#{b.id} {line(b)}" for b in items]

    def fate(bottle: Bottle) -> str:
        if bottle.picker is None or bottle.picked_at is None:
            state = f"{when(bottle.open_at, tz)} 以后才能被捡到" if bottle.sealed else "还在漂"
            return f"{preview(bottle)}\n　{state}"
        spent = duration(bottle.picked_at - bottle.sea_at)
        return f"{preview(bottle)}\n　漂了 {spent}，被 {bottle.picker.name} 捡走{echo(bottle)}"

    def echo(bottle: Bottle) -> str:
        return f"，{len(bottle.replies)} 条回应" if bottle.replies else ""

    lines = [f"📮 你扔出的漂流瓶：{thrown_total} 个", *rows(thrown, fate)]
    lines += ["", f"🍾 你捡到的漂流瓶：{picked_total} 个"]
    lines += rows(picked, lambda b: f"{preview(b)}\n　来自 {b.sender.name}{echo(b)}")
    lines.append("")
    if pages > 1:
        lines.append(f"第 {page}/{pages} 页，翻页发送 {command} 第{page % pages + 1}页")
    lines.append(f"发送 {command} 编号，查看完整内容")
    return "\n".join(lines)


def ranking(
    throwers: list[tuple[str, int]], pickers: list[tuple[str, int]], longest: list[Bottle], isolated: bool
) -> str:
    lines = ["🏆 本群漂流瓶排行榜" if isolated else "🏆 漂流瓶排行榜"]
    for title, people in (("📮 扔得最多", throwers), ("🍾 捡得最多", pickers)):
        if people:
            lines += ["", title, *(f"{i}. {name}：{count} 个" for i, (name, count) in enumerate(people, 1))]
    lines += ["", "🌊 漂得最久"]
    for i, bottle in enumerate(longest, 1):
        spent = duration((bottle.picked_at or int(time.time())) - bottle.sea_at)
        fate = "已经被捡走" if bottle.picked_at else "还没人捡到"
        lines.append(f"{i}. {bottle.id} 号，{bottle.sender.name} 扔的，漂了 {spent}，{fate}")
    return "\n".join(lines)


def allowance(throws: int, picks: int) -> str:
    parts = [f"{verb} {count} 个" if count else f"{verb}不限" for verb, count in (("扔", throws), ("捡", picks))]
    return f"每人每天最多{'、'.join(parts)}" if throws or picks else "扔和捡的次数不限"


def usage(
    template: str, *, prefix: str, isolated: bool, max_images: int, max_file_mb: int, limits: str, tz: tzinfo | None
) -> str:
    """把帮助内容里的占位符换成实际的值；其他花括号原样保留"""
    values = {
        "{prefix}": prefix,
        "{max_images}": str(max_images),
        "{max_file_size}": str(max_file_mb),
        "{limits}": limits,
        "{date}": next_new_year(tz),
        "{sea}": "漂流瓶只在本群里漂" if isolated else "漂流瓶在所有群之间漂，捡到的可能来自别的群",
    }
    return re.sub("|".join(map(re.escape, values)), lambda match: values[match[0]], template)
