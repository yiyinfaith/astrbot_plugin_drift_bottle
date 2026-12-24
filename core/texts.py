"""发到聊天里的文字。"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import datetime, tzinfo

from .store import Attachment, Bottle

LABELS = {"image": "图片", "video": "视频", "record": "语音", "file": "文件"}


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
    prefix: str,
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
        lines.append(f"第 {page}/{pages} 页，翻页发送 {prefix}我的漂流瓶 第{page % pages + 1}页")
    lines.append(f"发送 {prefix}我的漂流瓶 编号，查看完整内容")
    return "\n".join(lines)


def ranking(
    throwers: list[tuple[str, int]], pickers: list[tuple[str, int]], longest: list[Bottle], isolated: bool
) -> str:
    lines = ["🏆 本群漂流瓶排行" if isolated else "🏆 漂流瓶排行"]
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


def usage(template: str, *, prefix: str, isolated: bool, max_images: int, max_file_mb: int, limits: str) -> str:
    """把帮助内容里的占位符换成实际的值；其他花括号原样保留"""
    values = {
        "{prefix}": prefix,
        "{max_images}": str(max_images),
        "{max_file_size}": str(max_file_mb),
        "{limits}": limits,
        "{sea}": "漂流瓶只在本群里漂" if isolated else "漂流瓶在所有群之间漂，捡到的可能来自别的群",
    }
    return re.sub("|".join(map(re.escape, values)), lambda match: values[match[0]], template)
