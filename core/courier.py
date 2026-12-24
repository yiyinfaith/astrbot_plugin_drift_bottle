"""在扔瓶子的人和捡瓶子的人之间传话。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain

from . import texts
from .store import PANEL, Bottle, BottleStore, User

REPLY_LENGTH = 500
MAX_PENDING = 5  # 对方没回时最多连发几条，免得骚扰别的群
MENTIONABLE = ("aiocqhttp", "discord")  # 用 ID 就能 @ 到人的平台


class CourierError(Exception):
    """回应送不了，消息直接给操作的人看"""


class Courier:
    def __init__(self, context: Any, store: BottleStore, prefix: Callable[[str], str]) -> None:
        self._context = context
        self._store = store
        self._prefix = prefix

    async def reply(self, bottle: Bottle, author: User, content: str) -> bool:
        """保存回应并送给对方，返回是否马上送到了。"""
        if bottle.picker is None:
            raise CourierError(f"{bottle.id} 号漂流瓶还没有人捡到，先等等吧")
        if not content:
            raise CourierError("回应不能是空的，请写点文字，图片和文件带不过去")
        if len(content) > REPLY_LENGTH:
            raise CourierError(f"回应太长了，最多 {REPLY_LENGTH} 字，现在有 {len(content)} 字")
        if not await asyncio.to_thread(self._store.add_reply, bottle.id, author, content, MAX_PENDING):
            raise CourierError(f"已经连续回应 {MAX_PENDING} 条了，等对方回复后再说吧")
        by_picker = author.same(bottle.picker)
        target, origin = (bottle.sender, bottle.origin) if by_picker else (bottle.picker, bottle.picked_origin)
        if target.platform == PANEL:
            return True  # 管理员在页面里看
        text = (
            f"💌 {bottle.id} 号漂流瓶有新的回应\n来自：{author.name}\n内容：{content}\n"
            f"引用这条消息发送 {self._prefix(origin)}回漂流瓶 内容，可以接着回"
        )
        return await self._send(target, origin, text)

    async def picked(self, bottle: Bottle, mode: str) -> None:
        """告诉扔瓶子的人瓶子被捡到了。"""
        if bottle.sender.platform == PANEL or not bottle.origin or mode == "关闭":
            return
        if mode != "群里和私聊" and not _is_group(bottle.origin):
            return
        spent = texts.duration((bottle.picked_at or int(time.time())) - bottle.sea_at)
        await self._send(bottle.sender, bottle.origin, f"🍾 你的 {bottle.id} 号漂流瓶漂了 {spent}，被人捡到了")

    async def _send(self, user: User, origin: str, text: str) -> bool:
        if not origin:
            return False
        chain: list[Any] = [Comp.Plain(text)]
        if _is_group(origin):
            if user.platform in MENTIONABLE:
                chain = [Comp.At(qq=user.id, name=user.name), Comp.Plain(f"\n{text}")]
            else:
                chain = [Comp.Plain(f"{user.name}：\n{text}")]
        try:
            # 群友写的内容原样发送，不当成 Markdown
            return bool(await self._context.send_message(origin, MessageChain(chain, use_markdown_=False)))
        except Exception as exc:  # 平台不支持主动消息、机器人已退群等
            logger.warning(f"[漂流瓶] 消息没能送到 {origin}：{exc}")
            return False


def _is_group(origin: str) -> bool:
    return origin.split(":", 2)[1:2] == ["GroupMessage"]
