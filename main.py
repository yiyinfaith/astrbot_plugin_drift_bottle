"""漂流瓶：扔出文字、图片和文件，让别的群友随机捡到。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import time
from datetime import datetime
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
from .core.courier import Courier, CourierError
from .core.delivery import deliver
from .core.longtext import fold
from .core.media import MB, MediaError, MediaFolder, collect, kind_of, plain_text
from .core.store import Attachment, Bottle, BottleStore, Place, User
from .core.timer import TimerError, take
from .core.web import Limits, WebApi, WebError

PLUGIN_NAME = "astrbot_plugin_drift_bottle"
THROW = "扔漂流瓶"
REPLY = "回漂流瓶"
CLEAN_INTERVAL = 3600
REPORT_LENGTH = 200
# 以前版本的默认帮助内容，没改过的自动换成新的
OLD_HELP = {"0c28395724466da4b7ff891b478bfc8fc300b85127428c2861c172c9e03907a5"}
# 从被引用的机器人消息里认出瓶子编号
QUOTED_NUMBER = re.compile(r"编号(?:：|是 )(\d{1,18})|(\d{1,18}) 号漂流瓶")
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
        self.daily = {
            "throw": _number(config, "daily_throws", 10, 0),
            "pick": _number(config, "daily_picks", 10, 0),
        }
        self.cooldown = _number(config, "cooldown_seconds", 5, 0)
        self.pick_notice = str(config.get("pick_notice") or "只在群里")
        self.keep_days = _number(config, "attachment_keep_days", 30, 0)
        self.junk_chance = _number(config, "junk_chance", 0, 0)
        self.junk_texts = [text for x in config.get("junk_texts") or [] if (text := str(x).strip())]
        self.help_text = _help_text(config)
        self._cleaner: asyncio.Task[None] | None = None
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.folder = MediaFolder(data_dir / "files")
        self.store = BottleStore(data_dir / "bottles.db")
        limits = Limits(self.max_text, self.max_images, self.max_file_mb, self.max_storage_mb)
        self.courier = Courier(context, self.store, self._prefix)
        self.web = WebApi(self.store, self.folder, limits, self.courier, isolated=self.isolated)
        for path, method in (
            ("bottles", "GET"),
            ("bottle", "GET"),
            ("preview", "GET"),
            ("file", "GET"),
            ("bans", "GET"),
            ("upload", "POST"),
            ("discard", "POST"),
            ("save", "POST"),
            ("release", "POST"),
            ("delete", "POST"),
            ("reply", "POST"),
            ("dismiss", "POST"),
            ("ban", "POST"),
        ):
            context.register_web_api(
                f"/{PLUGIN_NAME}/{path}", self._web_handler(path, method), [method], f"漂流瓶 {path}"
            )

    async def initialize(self) -> None:
        if self.keep_days:
            self._cleaner = asyncio.create_task(self._clean_regularly())

    async def _clean_regularly(self) -> None:
        while True:
            try:
                await self.clean()
            except Exception:
                logger.exception("[漂流瓶] 清理附件出错")
            await asyncio.sleep(CLEAN_INTERVAL)

    async def clean(self) -> None:
        """删掉早就被捡走的瓶子的附件"""
        paths = await asyncio.to_thread(self.store.expire, int(time.time()) - self.keep_days * 86400)
        if paths:
            await asyncio.to_thread(self.folder.remove, paths)
            logger.info(f"[漂流瓶] 清理了 {len(paths)} 个到期的附件")

    async def terminate(self) -> None:
        if self._cleaner:
            self._cleaner.cancel()
            await asyncio.gather(self._cleaner, return_exceptions=True)
        await asyncio.to_thread(self.store.close)

    # ---------- 指令 ----------

    @filter.command("漂流瓶帮助", alias={"漂流瓶菜单"})
    async def bottle_help(self, event: AstrMessageEvent):
        """查看漂流瓶的玩法和指令"""
        text = texts.usage(
            self.help_text,
            prefix=self._prefix(event.unified_msg_origin),
            isolated=self.isolated,
            max_images=self.max_images,
            max_file_mb=self.max_file_mb,
            limits=texts.allowance(self.daily["throw"], self.daily["pick"]),
        )
        yield self._result(event, text)

    @filter.command(THROW)
    async def throw_bottle(self, event: AstrMessageEvent):
        """<内容> [-t 3天]，扔出一个漂流瓶，可以带图片，-t 定时开放；引用图片、视频或文件发送，就把它装进瓶子"""
        yield event.plain_result(await self._throw(event))

    @filter.command("捡漂流瓶")
    async def pick_bottle(self, event: AstrMessageEvent):
        """随机捡一个别人扔的漂流瓶"""
        user = _user(event)
        if refusal := await self._use(user, "pick"):
            yield event.plain_result(refusal)
            return
        if self.junk_texts and random.random() * 100 < self.junk_chance:
            yield event.plain_result(random.choice(self.junk_texts))
            return
        place = await self._place(event)
        bottle = await asyncio.to_thread(self.store.pick, user, place, self._sea(place), event.unified_msg_origin)
        if bottle is None:
            await asyncio.to_thread(self.store.refund, user, "pick")
            yield event.plain_result("海面上没有别人的漂流瓶了，过一会儿再来看看吧")
            return
        title = "🍾 你捡到了一个漂流瓶！"
        hint = f"引用这条消息发送 {self._prefix(event.unified_msg_origin)}{REPLY} 内容，可以回应扔瓶子的人"
        try:
            await deliver(event, bottle, title, self._timezone(), self.folder, self.forward_length, hint)
        except Exception as exc:
            await asyncio.to_thread(self.store.release, bottle.id)
            await asyncio.to_thread(self.store.refund, user, "pick")
            logger.error(f"[漂流瓶] {bottle.id} 号瓶子发送失败，已放回海里：{exc}")
            yield event.plain_result("漂流瓶没能捞上来，已经放回海里了，请稍后再试")
            return
        await self.courier.picked(bottle, self.pick_notice)

    @filter.command(REPLY)
    async def reply_bottle(self, event: AstrMessageEvent):
        """[编号] <内容>，引用捡到的漂流瓶发送，回应扔它的人，对方也能接着回；不引用时回应最近的一个"""
        yield event.plain_result(await self._reply(event))

    @filter.command("举报漂流瓶")
    async def report_bottle(self, event: AstrMessageEvent):
        """[编号] [原因]，引用不合适的漂流瓶或回应发送，交给管理员处理；不引用时举报最近的一个"""
        yield event.plain_result(await self._report(event))

    @filter.command("我的漂流瓶")
    async def my_bottles(self, event: AstrMessageEvent, target: GreedyStr):
        """[编号|第N页]，查看自己扔出和捡到的漂流瓶；填编号看完整内容"""
        user = _user(event)
        # 开了群隔离后，在群里只列这个群的瓶子；私聊只有本人能看到，全部列出
        scope = None if event.is_private_chat() else self._sea(await self._place(event))
        target = str(target).strip()
        if number := re.fullmatch(r"#?(\d{1,18})", target):
            bottle = await asyncio.to_thread(self.store.get, int(number[1]))
            picked_by_me = bottle is not None and user.same(bottle.picker)
            place = None
            if bottle is not None and (picked_by_me or user.same(bottle.sender)):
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
            yield event.plain_result(
                f"请填漂流瓶的编号或页码，例如 {self._prefix(event.unified_msg_origin)}我的漂流瓶 12"
            )
            return
        page = max(1, int(page_match[1])) if page_match else 1
        prefix = self._prefix(event.unified_msg_origin)
        thrown, thrown_total = await asyncio.to_thread(self.store.owned, "sender", user, scope, page, MINE_PAGE_SIZE)
        picked, picked_total = await asyncio.to_thread(self.store.owned, "picker", user, scope, page, MINE_PAGE_SIZE)
        if not thrown_total and not picked_total:
            yield event.plain_result(f"你还没有扔过或捡到过漂流瓶，发送 {prefix}{THROW} 内容 试试吧")
            return
        pages = -(-max(thrown_total, picked_total) // MINE_PAGE_SIZE)
        if page > pages:
            yield event.plain_result(f"一共只有 {pages} 页")
            return
        text = texts.mine(thrown, thrown_total, picked, picked_total, page, pages, prefix, self._timezone())
        yield self._result(event, text).use_markdown(False)

    @filter.command("剩余漂流瓶")
    async def remaining_bottles(self, event: AstrMessageEvent):
        """查看还有多少漂流瓶没被捡走"""
        total, own, sealed = await asyncio.to_thread(
            self.store.remaining, _user(event), self._sea(await self._place(event))
        )
        text = f"🌊 海面上还漂着 {total} 个漂流瓶"
        if own:
            text += f"\n其中 {own} 个是你自己扔的，只能等别人来捡"
        if sealed:
            text += f"\n另有 {sealed} 个定时漂流瓶还没到时间"
        yield event.plain_result(text)

    @filter.command("漂流瓶排行")
    async def bottle_ranking(self, event: AstrMessageEvent):
        """查看谁扔得最多、谁捡得最多、哪个瓶子漂得最久"""
        throwers, pickers, longest = await asyncio.to_thread(self.store.ranking, self._sea(await self._place(event)))
        if not throwers and not pickers and not longest:
            yield event.plain_result("还没有人扔过漂流瓶，快来扔第一个吧")
            return
        yield self._result(event, texts.ranking(throwers, pickers, longest, self.isolated)).use_markdown(False)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def quote_with_auto_mention(self, event: AstrMessageEvent):
        """引用消息时 QQ 会自动 @ 对方，AstrBot 因此认不出后面的指令，在这里补上"""
        if event.is_at_or_wake_command or not any(isinstance(c, Comp.Reply) for c in event.get_messages()):
            return
        for handler, run in (
            ("throw_bottle", self._throw),
            ("reply_bottle", self._reply),
            ("report_bottle", self._report),
        ):
            if self._typed_text(event, handler, need_prefix=True) is not None:
                yield event.plain_result(await run(event))
                return

    # ---------- 扔 ----------

    async def _throw(self, event: AstrMessageEvent) -> str:
        content = self._argument(event, "throw_bottle")
        user = _user(event)
        if await asyncio.to_thread(self.store.banned, user):
            return "管理员已经禁止你扔漂流瓶"
        poke = bool(POKE_FLAG.search(content))
        content = POKE_FLAG.sub("", content).strip()
        try:
            content, open_at = take(content, self._timezone())
        except TimerError as exc:
            return str(exc)
        attachments: list[Attachment] = []
        used = False
        try:
            media, quoted = await collect(event)
            content = content or quoted
            if not content and not media:
                return (
                    "漂流瓶不能是空的，请写点内容或附上图片\n"
                    f"想装视频或文件，先把它发出来，再引用那条消息发送 {self._prefix(event.unified_msg_origin)}{THROW}"
                )
            if len(content) > self.max_text:
                return f"内容太长了，最多 {self.max_text} 字，现在有 {len(content)} 字"
            if (images := sum(kind_of(c) == "image" for c in media)) > self.max_images:
                return f"图片太多了，每个瓶子最多 {self.max_images} 张，现在有 {images} 张"
            if refusal := await self._use(user, "throw"):
                return refusal
            used = True
            stored = await asyncio.to_thread(self.store.stored_bytes) if media else 0
            for component in media:
                item = await self.folder.save(event, component, self.max_file_mb * MB)
                attachments.append(item)
                stored += item.size
                if self.max_storage_mb and stored > self.max_storage_mb * MB:
                    raise MediaError("漂流瓶的存储空间满了，请联系管理员清理，或者只扔文字")
            place = await self._place(event)
            bottle_id = await asyncio.to_thread(
                self.store.add,
                user,
                place,
                content,
                poke,
                attachments,
                origin=event.unified_msg_origin,
                open_at=open_at,
            )
        except BaseException as exc:
            await asyncio.to_thread(self.folder.remove, [a.path for a in attachments])
            if used:
                await asyncio.to_thread(self.store.refund, user, "throw")
            if isinstance(exc, MediaError):
                return f"漂流瓶没扔出去：{exc}"
            if not isinstance(exc, Exception):
                raise
            logger.exception("[漂流瓶] 扔漂流瓶出错")
            return "漂流瓶没扔出去，请稍后再试"
        packed = f"，里面装了 {inside}" if (inside := texts.contents(attachments)) else ""
        timed = f"，{texts.when(open_at, self._timezone())} 以后才能被捡到" if open_at else ""
        return f"🌊 漂流瓶已经扔进大海，编号是 {bottle_id}{packed}{timed}"

    async def _use(self, user: User, action: str) -> str:
        """检查并记下一次操作，不能操作时返回原因。"""
        day = datetime.now(self._timezone()).strftime("%Y-%m-%d")
        limit = self.daily.get(action, 0)
        wait = await asyncio.to_thread(self.store.use, user, action, day, limit, self.cooldown)
        if wait is None:
            return ""
        if wait:
            return f"太快了，过 {wait} 秒再来吧"
        return f"今天已经{'扔' if action == 'throw' else '捡'}了 {limit} 个漂流瓶，明天再来吧"

    # ---------- 回应和举报 ----------

    async def _reply(self, event: AstrMessageEvent) -> str:
        user = _user(event)
        if await asyncio.to_thread(self.store.banned, user):
            return "管理员已经禁止你回应漂流瓶"
        bottle, content = await self._target(event, "reply_bottle")
        if bottle is None:
            return content
        if refusal := await self._use(user, "reply"):
            return refusal
        try:
            sent = await self.courier.reply(bottle, user, content)
        except CourierError as exc:
            await asyncio.to_thread(self.store.refund, user, "reply")
            return str(exc)
        receiver = "扔" if user.same(bottle.picker) else "捡到"
        if sent:
            return f"💌 回应已经送给{receiver} {bottle.id} 号漂流瓶的人"
        return f"💌 回应已经装进 {bottle.id} 号漂流瓶，但没能马上送到，对方查看「我的漂流瓶 {bottle.id}」时能看到"

    async def _report(self, event: AstrMessageEvent) -> str:
        bottle, reason = await self._target(event, "report_bottle")
        if bottle is None:
            return reason
        if bottle.picker is None:
            return f"{bottle.id} 号漂流瓶还没有人捡到，不用举报"
        await asyncio.to_thread(self.store.report, bottle.id, _user(event), reason[:REPORT_LENGTH])
        return f"已经举报 {bottle.id} 号漂流瓶，管理员会在管理页面处理"

    async def _target(self, event: AstrMessageEvent, handler: str) -> tuple[Bottle | None, str]:
        """找出要回应或举报的瓶子，返回 (瓶子, 剩下的文字)；找不到时文字是原因。

        依次看被引用的消息、开头的编号，都没有就用最近捡到或收到回应的那个。
        """
        user = _user(event)
        text = self._argument(event, handler)
        reply = next((c for c in event.get_messages() if isinstance(c, Comp.Reply)), None)
        quoted = (plain_text(list(reply.chain or [])) or reply.message_str or "") if reply else ""
        if match := QUOTED_NUMBER.search(quoted):
            bottle = await asyncio.to_thread(self.store.get, int(match[1] or match[2]))
            if bottle and (user.same(bottle.sender) or user.same(bottle.picker)):
                return bottle, text
        if match := re.match(r"#?(\d{1,18})(?:\s+|$)", text):
            bottle = await asyncio.to_thread(self.store.get, int(match[1]))
            if bottle and (user.same(bottle.sender) or user.same(bottle.picker)):
                return bottle, text[match.end() :]
            return None, f"你没有扔过或捡到过 {match[1]} 号漂流瓶"
        number = await asyncio.to_thread(self.store.latest, user)
        bottle = await asyncio.to_thread(self.store.get, number) if number else None
        if bottle is None:
            return None, "你还没有捡到过漂流瓶，也没有收到过回应"
        return bottle, text

    # ---------- 解析指令 ----------

    def _argument(self, event: AstrMessageEvent, handler: str) -> str:
        """指令名后面的文字。"""
        text = self._typed_text(event, handler)
        if text is None:  # 斜杠指令等场景，消息段里没有指令名
            text = _after_command(event.message_str, self._names(handler)) or ""
        return text

    def _names(self, name: str) -> list[str]:
        """一条指令现在的名字，跟随面板里的改名；被停用时为空。"""
        for handler in star_handlers_registry.get_handlers_by_module_name(__name__):
            if handler.handler_name == name and handler.enabled:
                for item in handler.event_filters:
                    if isinstance(item, CommandFilter):
                        return list(item.get_complete_command_names())
        return []

    def _typed_text(self, event: AstrMessageEvent, handler: str, *, need_prefix: bool = False) -> str | None:
        """从消息段里取出指令名后面的文字，保留换行；不是这条指令时返回 None。

        不用 message_str，因为它会把 @ 写成带 QQ 号的文字。
        """
        parts: list[str] = []
        for component in event.get_messages():
            if isinstance(component, Comp.Plain):
                parts.append(component.text or "")
            elif isinstance(component, Comp.At) and "".join(parts).strip():
                parts.append(f" @{component.name or component.qq} ")
        text = "".join(parts).strip()
        prefixes = [p for p in self._prefixes(event.unified_msg_origin) if p and text.startswith(p)]
        if prefixes:
            text = text[len(max(prefixes, key=len)) :].strip()
        elif need_prefix:
            return None
        return _after_command(text, self._names(handler))

    # ---------- 会话信息 ----------

    def _result(self, event: AstrMessageEvent, text: str) -> MessageEventResult:
        """可能很长的回复，在群里太长时用合并转发。"""
        folded = fold(event, [Comp.Plain(text)], self.forward_length)
        return event.chain_result(folded) if folded else event.plain_result(text)

    def _prefixes(self, origin: str) -> list[str]:
        value = self.context.get_config(umo=origin).get("wake_prefix") or []
        return [value] if isinstance(value, str) else [str(x) for x in value]

    def _prefix(self, origin: str) -> str:
        return next(iter(self._prefixes(origin)), "")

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


def _help_text(config: AstrBotConfig) -> str:
    """配置里的帮助内容；清空时用默认内容，没改过的旧默认内容自动换成新的。"""
    text = str(config.get("help_text") or "").strip()
    outdated = hashlib.sha256(text.encode()).hexdigest() in OLD_HELP
    if text and not outdated:
        return text
    schema = json.loads(Path(__file__).with_name("_conf_schema.json").read_text(encoding="utf-8"))
    default = schema["help_text"]["default"]
    if outdated:
        config["help_text"] = default
        config.save_config()
    return default


def _number(config: AstrBotConfig, key: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(config.get(key, default)))
    except (TypeError, ValueError):
        return default
