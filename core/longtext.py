"""内容太长时换一种发法，避免在群里刷屏。"""

from __future__ import annotations

from typing import Any

import astrbot.api.message_components as Comp

MAX_LINES = 30
NODE_LENGTH = 2000
NODE_NAME = "漂流瓶"


def split(text: str, length: int) -> list[str]:
    """按长度切开，尽量在换行处断开。"""
    pieces = []
    while len(text) > length:
        cut = text.rfind("\n", length // 2, length) + 1 or length
        pieces.append(text[:cut].rstrip("\n"))
        text = text[cut:]
    return [*pieces, text]


def fold(event: Any, components: list[Any], limit: int) -> list[Any] | None:
    """群聊里的文字超过 limit 字或太多行时，改成合并转发；不需要或平台不支持时返回 None。"""
    text = "".join(c.text for c in components if isinstance(c, Comp.Plain))
    if limit <= 0 or (len(text) <= limit and text.count("\n") < MAX_LINES):
        return None
    if event.get_platform_name() != "aiocqhttp" or not event.get_group_id():
        return None
    contents: list[Any] = []
    for component in components:
        if isinstance(component, Comp.Plain):
            contents += [Comp.Plain(piece) for piece in split(component.text, NODE_LENGTH)]
        else:
            contents.append(component)
    uin = str(event.get_self_id())
    return [Comp.Nodes([Comp.Node(uin=uin, name=NODE_NAME, content=[c]) for c in contents])]
