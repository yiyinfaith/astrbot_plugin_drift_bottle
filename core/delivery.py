"""把瓶子里的内容发给捡到的人。"""

from __future__ import annotations

import asyncio
import sys
from datetime import tzinfo
from pathlib import Path
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain

from . import texts
from .longtext import fold, split
from .store import Attachment, Bottle
from .vault import Vault

MB = 1024 * 1024
TELEGRAM_LIMIT = 50 * MB  # 官方接口的上限，自建接口可以更大
# 适配器会悄悄跳过的附件类型，改成文件发送
AS_FILE = {"slack": ("video",), "webchat": ("video",), "misskey": ("video", "record"), "weixin_oc": ("record",)}


async def deliver(
    event: Any,
    bottle: Bottle,
    title: str,
    tz: tzinfo | None,
    vault: Vault,
    limit: int,
    *,
    hint: str = "",
    again: str = "",
    shown: asyncio.Event | None = None,
) -> None:
    """文字和图片一起发，其他文件逐个发；群里文字超过 limit 字时用合并转发。

    要从存储桶下载的附件在文字之后再发，不让人干等。文字都发不出去时抛出异常；
    文字发出后不再抛异常，附件没发出去时提示群友可以用 again 指令重新取。
    shown 在文字发出后置位，中途被取消时可以知道对方看到了没有。
    """
    platform = event.get_platform_name()
    max_size = _discord_limit(event) if platform == "discord" else sys.maxsize
    # 太大的 Discord 发不出去，适配器也不会报错，只能先挑出来
    oversized = [item.name for item in bottle.attachments if item.size > max_size]
    sendable = [item for item in bottle.attachments if item.size <= max_size]
    ready = [item for item in sendable if vault.local(item)]
    remote = [item for item in sendable if item.remote and item not in ready]
    missing = [item for item in sendable if item not in ready and item not in remote]
    images = [item for item in ready if item.kind == "image"]
    # QQ 能把文字和图片放在一条消息里，官方接口一条只能带一张图；其他平台分开发，图片出问题时文字不会丢，也不会重复
    together = len(images) if platform == "aiocqhttp" else 1 if platform.startswith("qq_official") else 0
    attached: list[Any] = []
    for item in images[:together]:
        if path := await vault.fetch(item):
            attached.append(_component(item, path, platform))
    # Discord 会截断超过 2000 字的消息，先把前面的部分发出去
    text = texts.harmless(platform, texts.card(bottle, title, tz, missing, hint))
    *opening, last = split(text, 1900 if platform == "discord" else sys.maxsize)
    head: list[Any] = [Comp.Plain(last)]
    for piece in opening:
        await event.send(_chain([Comp.Plain(piece)]))
    # 依次尝试：合并转发、直接发、只发文字
    attempts = [fold(event, [*head, *attached], limit), [*head, *attached], head if attached else None]
    attempts = [attempt for attempt in attempts if attempt]
    failed: list[str] = []
    for attempt in attempts:
        try:
            await event.send(_chain(attempt))
        except Exception as exc:
            if attempt is attempts[-1]:
                raise
            logger.warning(f"[漂流瓶] {bottle.id} 号瓶子发送失败，换一种方式再发：{exc}")
            continue
        if attached and attempt is head:
            failed.append("图片")
        break
    if shown:
        shown.set()
    lost: list[str] = []
    for item in [*images[together:], *(item for item in ready if item.kind != "image"), *remote]:
        label = "图片" if item.kind == "image" else item.name
        try:
            path = await vault.fetch(item)
        except Exception as exc:  # 文字已经发出去了，不能再让整个瓶子算失败
            logger.warning(f"[漂流瓶] {bottle.id} 号瓶子的附件取不出来：{exc}")
            failed.append(label)
            continue
        if path is None:
            lost.append(label)
        elif await _try_send(event, bottle, _component(item, path, platform)):
            continue
        elif platform != "telegram":
            failed.append(label)
        elif item.size > TELEGRAM_LIMIT:
            oversized.append(item.name)
        # 照片最大 10 MB，对长宽也有限制，发不出去时改成文件
        elif item.kind != "image" or not await _try_send(event, bottle, Comp.File(name=item.name, file=str(path))):
            failed.append(label)
    if bottle.poke:
        await _poke(event)
    notes = []
    if oversized:
        service, most = ("Discord", max_size) if platform == "discord" else ("Telegram", TELEGRAM_LIMIT)
        notes.append(f"{_names(oversized)} 超过了 {service} 的 {most // MB} MB 上限，发不出来")
    if lost:
        notes.append(f"{_names(lost)} 已经丢失")
    if failed:
        notes.append(f"{_names(failed)} 没发出来" + (f"，发送 {again} {bottle.id} 可以再取一次" if again else ""))
    if notes:
        await _try_send(event, bottle, Comp.Plain(texts.harmless(platform, "\n".join(notes))))


def _names(names: list[str]) -> str:
    return "、".join(dict.fromkeys(names))


def _chain(components: list[Any]) -> MessageChain:
    # 群友写的内容原样发送，不当成 Markdown
    return MessageChain(components, use_markdown_=False)


def _component(item: Attachment, location: Path, platform: str) -> Any:
    path = str(location.resolve())
    if item.kind in AS_FILE.get(platform, ()):
        return Comp.File(name=item.name, file=path)
    if item.kind == "image":
        return Comp.Image.fromFileSystem(path)
    if item.kind == "video":
        return Comp.Video.fromFileSystem(path)
    if item.kind == "record":
        return Comp.Record.fromFileSystem(path)
    return Comp.File(name=item.name, file=path)


def _discord_limit(event: Any) -> int:
    guild = getattr(getattr(event.message_obj, "raw_message", None), "guild", None)
    limit = getattr(guild, "filesize_limit", None)
    return limit if isinstance(limit, int) else 10 * MB


async def _try_send(event: Any, bottle: Bottle, component: Any) -> bool:
    try:
        await event.send(_chain([component]))
    except Exception as exc:
        logger.warning(f"[漂流瓶] {bottle.id} 号瓶子的部分内容发送失败：{exc}")
        return False
    return True


async def _poke(event: Any) -> None:
    if event.get_platform_name() != "aiocqhttp":
        return
    user_id, group_id = int(event.get_sender_id()), event.get_group_id()
    self_id = str(event.get_self_id())
    params = {"self_id": int(self_id)} if self_id.isdigit() else {}
    try:
        if group_id:
            await event.bot.call_action("group_poke", group_id=int(group_id), user_id=user_id, **params)
        else:
            await event.bot.call_action("friend_poke", user_id=user_id, **params)
    except Exception as exc:  # 协议端可能没有这个扩展接口
        logger.debug(f"[漂流瓶] 戳一戳失败：{exc}")
