"""把瓶子里的内容发给捡到的人。"""

from __future__ import annotations

import sys
from datetime import tzinfo
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain

from . import texts
from .longtext import fold, split
from .media import MediaFolder
from .store import Attachment, Bottle


async def deliver(
    event: Any, bottle: Bottle, title: str, tz: tzinfo | None, folder: MediaFolder, limit: int, hint: str = ""
) -> None:
    """文字和图片一起发，其他文件逐个发；群里文字超过 limit 字时用合并转发。

    文字都发不出去时抛出异常；只是附件没发出去时提示群友可以重新取。
    """
    present: list[Attachment] = []
    missing: list[Attachment] = []
    for item in bottle.attachments:
        (present if folder.path(item).is_file() else missing).append(item)
    platform = event.get_platform_name()
    # Discord 会截断超过 2000 字的消息，先把前面的部分发出去
    *opening, last = split(texts.card(bottle, title, tz, missing, hint), 1900 if platform == "discord" else sys.maxsize)
    head: list[Any] = [Comp.Plain(last)]
    images = [Comp.Image.fromFileSystem(str(folder.path(a))) for a in present if a.kind == "image"]
    # QQ 官方接口一条消息只能带一张图
    together = 1 if platform.startswith("qq_official") else len(images)
    failed: list[str] = []
    for piece in opening:
        await event.send(_chain([Comp.Plain(piece)]))
    # 依次尝试：合并转发、直接发、只发文字
    attempts = [fold(event, [*head, *images], limit), [*head, *images[:together]], head if images else None]
    attempts = [attempt for attempt in attempts if attempt]
    for index, attempt in enumerate(attempts):
        try:
            await event.send(_chain(attempt))
        except Exception as exc:
            if attempt is attempts[-1]:
                raise
            logger.warning(f"[漂流瓶] {bottle.id} 号瓶子发送失败，换一种方式再发：{exc}")
            continue
        if images and index and attempt is head:
            failed.append("图片")
            images = []
        break
    for image in images[together:]:
        if not await _try_send(event, bottle, image):
            failed.append("图片")
    for item in present:
        if item.kind != "image" and not await _try_send(event, bottle, _component(item, folder)):
            failed.append(item.name)
    if bottle.poke:
        await _poke(event)
    if failed:
        names = "、".join(dict.fromkeys(failed))
        await event.send(_chain([Comp.Plain(f"{names} 没发出来，可以用「我的漂流瓶 {bottle.id}」再取一次")]))


def _chain(components: list[Any]) -> MessageChain:
    # 群友写的内容原样发送，不当成 Markdown
    return MessageChain(components, use_markdown_=False)


def _component(item: Attachment, folder: MediaFolder) -> Any:
    path = str(folder.path(item).resolve())
    if item.kind == "video":
        return Comp.Video.fromFileSystem(path)
    if item.kind == "record":
        return Comp.Record.fromFileSystem(path)
    return Comp.File(name=item.name, file=path)


async def _try_send(event: Any, bottle: Bottle, component: Any) -> bool:
    try:
        await event.send(_chain([component]))
    except Exception as exc:
        logger.warning(f"[漂流瓶] {bottle.id} 号瓶子的附件发送失败：{exc}")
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
