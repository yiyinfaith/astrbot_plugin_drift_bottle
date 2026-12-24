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


def card(bottle: Bottle, title: str, tz: tzinfo | None, missing: list[Attachment]) -> str:
    end = bottle.picked_at or int(time.time())
    lines = [
        title,
        f"编号：{bottle.id}",
        f"来自：{bottle.sender.name}",
        f"时间：{when(bottle.thrown_at, tz)}（漂了 {duration(end - bottle.thrown_at)}）",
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
    return "\n".join(lines)


def mine(
    thrown: list[Bottle], thrown_total: int, picked: list[Bottle], picked_total: int, page: int, pages: int, prefix: str
) -> str:
    def rows(items: list[Bottle], line: Callable[[Bottle], str]) -> list[str]:
        return [f"#{b.id} {line(b)}" for b in items]

    def fate(bottle: Bottle) -> str:
        if bottle.picker is None or bottle.picked_at is None:
            return f"{preview(bottle)}\n　还在漂"
        spent = duration(bottle.picked_at - bottle.thrown_at)
        return f"{preview(bottle)}\n　漂了 {spent}，被 {bottle.picker.name} 捡走"

    lines = [f"📮 你扔出的漂流瓶：{thrown_total} 个", *rows(thrown, fate)]
    lines += ["", f"🍾 你捡到的漂流瓶：{picked_total} 个"]
    lines += rows(picked, lambda b: f"{preview(b)}\n　来自 {b.sender.name}")
    lines.append("")
    if pages > 1:
        lines.append(f"第 {page}/{pages} 页，翻页发送 {prefix}我的漂流瓶 第{page % pages + 1}页")
    lines.append(f"发送 {prefix}我的漂流瓶 编号，查看完整内容")
    return "\n".join(lines)


def usage(prefix: str, *, isolated: bool, max_images: int, max_file_mb: int) -> str:
    return "\n".join(
        [
            "🍾 漂流瓶",
            f"{prefix}扔漂流瓶 内容：扔出一个漂流瓶，可以和图片一起发",
            f"{prefix}捡漂流瓶：随机捡一个别人扔的漂流瓶",
            f"{prefix}我的漂流瓶：查看自己扔出和捡到的漂流瓶",
            f"{prefix}我的漂流瓶 编号：查看其中一个的完整内容",
            f"{prefix}剩余漂流瓶：查看还有多少漂流瓶没被捡走",
            "",
            f"想装图片、视频、压缩包等文件，先把它发出来，再引用那条消息发送 {prefix}扔漂流瓶。",
            f"每个瓶子最多 {max_images} 张图片，单个文件最大 {max_file_mb} MB。",
            "内容末尾加上 -p，捡到的人会被戳一戳（仅 QQ）。",
            "漂流瓶只在本群里漂。" if isolated else "漂流瓶在所有群之间漂，捡到的可能来自别的群。",
        ]
    )
