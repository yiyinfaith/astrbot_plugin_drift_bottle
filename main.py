"""漂流瓶：扔出文字、图片和文件，让别的群友随机捡到。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import PluginUploadFile, error_response, file_response, json_response, request
from astrbot.core.star.filter.command import CommandFilter, GreedyStr
from astrbot.core.star.star_handler import star_handlers_registry

from .core import texts
from .core.delivery import deliver
from .core.longtext import fold
from .core.media import MB, MediaError, MediaFolder, collect, kind_of
from .core.store import Attachment, BottleStore, Place, User
from .core.web import Limits, WebApi, WebError

PLUGIN_NAME = "astrbot_plugin_drift_bottle"
THROW = "扔漂流瓶"
MINE_PAGE_SIZE = 5
POKE_FLAG = re.compile(r"(?:^|\s)-p(?=\s|$)")


class DriftBottlePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.isolated = bool(config.get("group_isolation", False))
        self.max_text = _number(config, "max_text_length", 5000, 1)
        self.max_images = _number(config, "max_images", 9, 0)
        self.max_file_mb = _number(config, "max_file_size_mb", 100, 1)
        self.max_storage_mb = _number(config, "max_storage_mb", 2048, 0)
        self.forward_length = _number(config, "forward_length", 500, 0)
        self.help_text = str(config.get("help_text") or "").strip() or _default_help()
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.folder = MediaFolder(data_dir / "files")
        self.store = BottleStore(data_dir / "bottles.db")
        limits = Limits(self.max_text, self.max_images, self.max_file_mb, self.max_storage_mb)
        self.web = WebApi(self.store, self.folder, limits, isolated=self.isolated)
        for path, method in (
            ("bottles", "GET"),
            ("bottle", "GET"),
            ("preview", "GET"),
            ("file", "GET"),
            ("upload", "POST"),
            ("discard", "POST"),
            ("save", "POST"),
            ("release", "POST"),
            ("delete", "POST"),
        ):
            context.register_web_api(
                f"/{PLUGIN_NAME}/{path}", self._web_handler(path, method), [method], f"漂流瓶 {path}"
            )

    async def terminate(self) -> None:
        await asyncio.to_thread(self.store.close)

    # ---------- 指令 ----------

    @filter.command("漂流瓶帮助", alias={"漂流瓶菜单"})
    async def bottle_help(self, event: AstrMessageEvent):
        """查看漂流瓶的玩法和指令"""
        text = texts.usage(
            self.help_text,
            prefix=self._prefix(event),
            isolated=self.isolated,
            max_images=self.max_images,
            max_file_mb=self.max_file_mb,
        )
        yield self._result(event, text)

    @filter.command(THROW)
    async def throw_bottle(self, event: AstrMessageEvent):
        """<内容>，扔出一个漂流瓶，可以带图片；引用图片、视频或文件发送，就把它装进瓶子"""
        yield event.plain_result(await self._throw(event))

    @filter.command("捡漂流瓶")
    async def pick_bottle(self, event: AstrMessageEvent):
        """随机捡一个别人扔的漂流瓶"""
        place = await self._place(event)
        bottle = await asyncio.to_thread(self.store.pick, _user(event), place, self._sea(place))
        if bottle is None:
            yield event.plain_result("海面上没有别人的漂流瓶了，过一会儿再来看看吧")
            return
        try:
            await deliver(event, bottle, "🍾 你捡到了一个漂流瓶！", self._timezone(), self.folder, self.forward_length)
        except Exception as exc:
            await asyncio.to_thread(self.store.release, bottle.id)
            logger.error(f"[漂流瓶] {bottle.id} 号瓶子发送失败，已放回海里：{exc}")
            yield event.plain_result("漂流瓶没能捞上来，已经放回海里了，请稍后再试")

    @filter.command("我的漂流瓶")
    async def my_bottles(self, event: AstrMessageEvent, target: GreedyStr):
        """[编号|第N页]，查看自己扔出和捡到的漂流瓶；填编号看完整内容"""
        user = _user(event)
        # 开了群隔离后，在群里只列这个群的瓶子；私聊只有本人能看到，全部列出
        scope = None if event.is_private_chat() else self._sea(await self._place(event))
        target = str(target).strip()
        if number := re.fullmatch(r"#?(\d{1,18})", target):
            bottle = await asyncio.to_thread(self.store.get, int(number[1]))
            picked_by_me = bottle is not None and bottle.picker is not None and _same(bottle.picker, user)
            place = None
            if bottle is not None and (picked_by_me or _same(bottle.sender, user)):
                place = bottle.picked_place if picked_by_me else bottle.place
            if bottle is None or place is None or scope not in (None, place.scope):
                yield event.plain_result(f"你没有扔过或捡到过 {number[1]} 号漂流瓶")
                return
            title = "🍾 你捡到的漂流瓶" if picked_by_me else "📮 你扔出的漂流瓶"
            bottle.poke = False  # 只在捡到的那一刻戳
            try:
                await deliver(event, bottle, title, self._timezone(), self.folder, self.forward_length)
            except Exception as exc:
                logger.error(f"[漂流瓶] {bottle.id} 号瓶子发送失败：{exc}")
                yield event.plain_result("漂流瓶发送失败，请稍后再试")
            return
        page_match = re.fullmatch(r"第?\s*(\d{1,6})\s*页", target)
        if target and not page_match:
            yield event.plain_result(f"请填漂流瓶的编号或页码，例如 {self._prefix(event)}我的漂流瓶 12")
            return
        page = max(1, int(page_match[1])) if page_match else 1
        thrown, thrown_total = await asyncio.to_thread(self.store.owned, "sender", user, scope, page, MINE_PAGE_SIZE)
        picked, picked_total = await asyncio.to_thread(self.store.owned, "picker", user, scope, page, MINE_PAGE_SIZE)
        if not thrown_total and not picked_total:
            yield event.plain_result(f"你还没有扔过或捡到过漂流瓶，发送 {self._prefix(event)}{THROW} 内容 试试吧")
            return
        pages = -(-max(thrown_total, picked_total) // MINE_PAGE_SIZE)
        if page > pages:
            yield event.plain_result(f"一共只有 {pages} 页")
            return
        text = texts.mine(thrown, thrown_total, picked, picked_total, page, pages, self._prefix(event))
        yield self._result(event, text).use_markdown(False)

    @filter.command("剩余漂流瓶")
    async def remaining_bottles(self, event: AstrMessageEvent):
        """查看还有多少漂流瓶没被捡走"""
        total, own = await asyncio.to_thread(self.store.remaining, _user(event), self._sea(await self._place(event)))
        text = f"🌊 海面上还漂着 {total} 个漂流瓶"
        if own:
            text += f"\n其中 {own} 个是你自己扔的，只能等别人来捡"
        yield event.plain_result(text)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def throw_with_auto_mention(self, event: AstrMessageEvent):
        """引用消息时 QQ 会自动 @ 对方，AstrBot 因此认不出后面的「扔漂流瓶」，在这里补上"""
        if event.is_at_or_wake_command or not any(isinstance(c, Comp.Reply) for c in event.get_messages()):
            return
        if self._typed_text(event, need_prefix=True) is not None:
            yield event.plain_result(await self._throw(event))

    # ---------- 扔 ----------

    async def _throw(self, event: AstrMessageEvent) -> str:
        content = self._typed_text(event)
        if content is None:  # 斜杠指令等场景，消息段里没有指令名
            content = _after_command(event.message_str, self._throw_names()) or ""
        poke = bool(POKE_FLAG.search(content))
        content = POKE_FLAG.sub("", content).strip()
        attachments: list[Attachment] = []
        try:
            media, quoted = await collect(event)
            content = content or quoted
            if not content and not media:
                return (
                    "漂流瓶不能是空的，请写点内容或附上图片\n"
                    f"想装视频或文件，先把它发出来，再引用那条消息发送 {self._prefix(event)}{THROW}"
                )
            if len(content) > self.max_text:
                return f"内容太长了，最多 {self.max_text} 字，现在有 {len(content)} 字"
            if (images := sum(kind_of(c) == "image" for c in media)) > self.max_images:
                return f"图片太多了，每个瓶子最多 {self.max_images} 张，现在有 {images} 张"
            stored = await asyncio.to_thread(self.store.stored_bytes) if media else 0
            for component in media:
                item = await self.folder.save(event, component, self.max_file_mb * MB)
                attachments.append(item)
                stored += item.size
                if self.max_storage_mb and stored > self.max_storage_mb * MB:
                    raise MediaError("漂流瓶的存储空间满了，请联系管理员清理，或者只扔文字")
            place = await self._place(event)
            bottle_id = await asyncio.to_thread(self.store.add, _user(event), place, content, poke, attachments)
        except BaseException as exc:
            await asyncio.to_thread(self.folder.remove, [a.path for a in attachments])
            if isinstance(exc, MediaError):
                return f"漂流瓶没扔出去：{exc}"
            if not isinstance(exc, Exception):
                raise
            logger.exception("[漂流瓶] 扔漂流瓶出错")
            return "漂流瓶没扔出去，请稍后再试"
        packed = f"，里面装了 {inside}" if (inside := texts.contents(attachments)) else ""
        return f"🌊 漂流瓶已经扔进大海，编号是 {bottle_id}{packed}"

    def _throw_names(self) -> list[str]:
        """「扔漂流瓶」现在的指令名，跟随面板里的改名；被停用时为空。"""
        for handler in star_handlers_registry.get_handlers_by_module_name(__name__):
            if handler.handler_name == "throw_bottle" and handler.enabled:
                for item in handler.event_filters:
                    if isinstance(item, CommandFilter):
                        return list(item.get_complete_command_names())
        return []

    def _typed_text(self, event: AstrMessageEvent, *, need_prefix: bool = False) -> str | None:
        """从消息段里取出指令名后面的文字，保留换行；不是「扔漂流瓶」时返回 None。

        不用 message_str，因为它会把 @ 写成带 QQ 号的文字。
        """
        parts: list[str] = []
        for component in event.get_messages():
            if isinstance(component, Comp.Plain):
                parts.append(component.text or "")
            elif isinstance(component, Comp.At) and "".join(parts).strip():
                parts.append(f" @{component.name or component.qq} ")
        text = "".join(parts).strip()
        prefixes = [p for p in self._prefixes(event) if p and text.startswith(p)]
        if prefixes:
            text = text[len(max(prefixes, key=len)) :].strip()
        elif need_prefix:
            return None
        return _after_command(text, self._throw_names())

    # ---------- 会话信息 ----------

    def _result(self, event: AstrMessageEvent, text: str) -> MessageEventResult:
        """可能很长的回复，在群里太长时用合并转发。"""
        folded = fold(event, [Comp.Plain(text)], self.forward_length)
        return event.chain_result(folded) if folded else event.plain_result(text)

    def _prefixes(self, event: AstrMessageEvent) -> list[str]:
        value = self.context.get_config(umo=event.unified_msg_origin).get("wake_prefix") or []
        return [value] if isinstance(value, str) else [str(x) for x in value]

    def _prefix(self, event: AstrMessageEvent) -> str:
        return next(iter(self._prefixes(event)), "")

    def _timezone(self) -> ZoneInfo | None:
        try:
            return ZoneInfo(str(self.context.get_config().get("timezone") or ""))
        except (KeyError, ValueError, OSError):
            return None

    def _sea(self, place: Place) -> str | None:
        return place.scope if self.isolated else None

    async def _place(self, event: AstrMessageEvent) -> Place:
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return Place("private", "私聊")
        platform = event.get_platform_name()
        name = getattr(getattr(event.message_obj, "group", None), "group_name", None)
        if not name and platform == "aiocqhttp":
            try:
                info: Any = await event.bot.call_action("get_group_info", group_id=int(group_id))
                name = info.get("group_name")
            except Exception as exc:
                logger.debug(f"[漂流瓶] 获取群名失败：{exc}")
        return Place(f"{platform}:{group_id}", f"{name}（{group_id}）" if name else group_id)

    # ---------- 面板接口 ----------

    def _web_handler(self, path: str, method: str):
        async def handle():
            try:
                if path == "file":
                    item, location = await self.web.file(request.query)
                    # 一律按附件下载，避免浏览器直接打开群友上传的网页
                    return file_response(location, filename=item.name, content_type="application/octet-stream")
                if path == "upload":
                    upload = (await request.files()).get("file")
                    if not isinstance(upload, PluginUploadFile):
                        raise WebError("没有收到文件")
                    return json_response(await self.web.upload(upload))
                if method == "GET":
                    return json_response(await getattr(self.web, path)(request.query))
                body = await request.json(default={})
                body = body if isinstance(body, dict) else {}
                if path == "save":
                    return json_response(await self.web.save(body, request.username or "admin"))
                return json_response(await getattr(self.web, path)(body))
            except WebError as exc:
                return error_response(str(exc), status_code=exc.status)
            except Exception:
                logger.exception(f"[漂流瓶] 接口 {path} 出错")
                return error_response("处理失败，详情见 AstrBot 日志", status_code=500)

        handle.__name__ = f"web_{path}"
        return handle


def _after_command(text: str, names: list[str]) -> str | None:
    for name in sorted(names, key=len, reverse=True):
        if text == name:
            return ""
        if text.startswith(name) and text[len(name)].isspace():
            return text[len(name) :].strip()
    return None


def _user(event: AstrMessageEvent) -> User:
    user_id = str(event.get_sender_id())
    return User(event.get_platform_name(), user_id, event.get_sender_name() or user_id)


def _same(one: User, other: User) -> bool:
    return (one.platform, one.id) == (other.platform, other.id)


def _default_help() -> str:
    """配置里清空帮助内容时，用配置文件里的默认内容"""
    schema = json.loads(Path(__file__).with_name("_conf_schema.json").read_text(encoding="utf-8"))
    return schema["help_text"]["default"]


def _number(config: AstrBotConfig, key: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(config.get(key, default)))
    except (TypeError, ValueError):
        return default
