"""漂流瓶：扔出文字、图片和文件，让别的群友随机捡到。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import time
from collections.abc import Awaitable, Callable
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
from astrbot.core.star.filter.permission import PermissionTypeFilter
from astrbot.core.star.star_handler import star_handlers_registry

from .core import texts
from .core.bucket import BucketError, BucketSettings
from .core.courier import Courier, CourierError
from .core.delivery import deliver
from .core.longtext import fold
from .core.media import MB, MediaError, MediaFolder, collect, kind_of, plain_text, words
from .core.places import Places
from .core.store import Attachment, Bottle, BottleStore, Place, User, settle
from .core.timer import TimerError, options
from .core.vault import Vault
from .core.web import Limits, WebApi, WebError

PLUGIN_NAME = "astrbot_plugin_drift_bottle"
MAINTAIN_INTERVAL = 3600
GATHER_SECONDS = 5  # 有改动后稍等一下，连续的改动一起上传
REPORT_LENGTH = 200
STOP_TIMEOUT = 5
FULL = "漂流瓶的存储空间满了，请联系管理员清理，或者只扔文字"
# 以前版本的默认帮助内容，没改过的自动换成新的
OLD_HELP = {
    "ab3b8a7fbaefe588b28734d1041f1058eea0baf86ca670bf76a296eca0766c5c",
    "0c28395724466da4b7ff891b478bfc8fc300b85127428c2861c172c9e03907a5",
    "687b800d078a6b3db5bc193d240b2af1feed7a75ffbba30e34d7d77e3cfbaf98",
}
MINE_PAGE_SIZE = 5


class MissedCommand(filter.CustomFilter):
    """只在真的是漏掉的指令时才激活，其他消息直接略过。"""

    find: Callable[[AstrMessageEvent], Any] | None = None  # 插件启动后设置

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        find = type(self).find
        return find is not None and find(event) is not None


class DriftBottlePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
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
        self.junk_probability = _probability(config.get("junk_probability", 0.1))
        self.junk_messages = [text for x in config.get("junk_messages") or [] if (text := str(x).strip())]
        self.help_text = _help_text(config)
        self._adding = asyncio.Lock()
        self._running: set[asyncio.Task[Any]] = set()
        MissedCommand.find = self._missed
        self._maintainer: asyncio.Task[None] | None = None
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.folder = MediaFolder(data_dir / "files")
        places = Places(data_dir / "buckets.json")
        self.store = BottleStore(data_dir / "bottles.db", local=not places.home)
        limits = Limits(self.max_text, self.max_images, self.max_file_mb, self.max_storage_mb)
        bucket = config.get("bucket") or {}
        settings, enabled = BucketSettings.read(bucket), bool(bucket.get("enabled"))
        self.vault = Vault(self.store, self.folder, places, settings, enabled=enabled)
        self.courier = Courier(context, self.store, lambda origin: self._command(origin, "reply_bottle"))
        self.web = WebApi(self.store, self.folder, limits, self.courier, self.vault, isolated=self.isolated)
        for path, method in (
            ("bottles", "GET"),
            ("bottle", "GET"),
            ("preview", "GET"),
            ("file", "GET"),
            ("bans", "GET"),
            ("storage", "GET"),
            ("upload", "POST"),
            ("discard", "POST"),
            ("save", "POST"),
            ("release", "POST"),
            ("delete", "POST"),
            ("reply", "POST"),
            ("dismiss", "POST"),
            ("ban", "POST"),
            ("leave", "POST"),
            ("clear_local", "POST"),
            ("bring_home", "POST"),
            ("send_out", "POST"),
        ):
            context.register_web_api(
                f"/{PLUGIN_NAME}/{path}", self._web_handler(path, method), [method], f"漂流瓶 {path}"
            )

    async def initialize(self) -> None:
        self.vault.watch()
        self._maintainer = asyncio.create_task(self._maintain())

    async def _maintain(self) -> None:
        """定期清理附件、同步存储桶；有改动时马上同步"""
        cleaned = float("-inf")
        while True:
            self.vault.changed.clear()
            self.vault.urgent.clear()
            try:
                await self.vault.sync()
                if time.monotonic() - cleaned >= MAINTAIN_INTERVAL and not await self.vault.busy():
                    await self.clean()
                    cleaned = time.monotonic()
            except Exception:
                logger.exception("[漂流瓶] 整理数据出错")
            try:
                async with asyncio.timeout(self.vault.nap()):
                    await self.vault.changed.wait()
                async with asyncio.timeout(GATHER_SECONDS):
                    await self.vault.urgent.wait()
            except TimeoutError:
                pass

    async def clean(self) -> None:
        """删掉早就被捡走的瓶子的附件，以及以前没删掉的文件"""
        paths: list[str] = []
        if self.keep_days:
            paths = await settle(self.store.expire, int(time.time()) - self.keep_days * 86400)
        if paths:
            await settle(self.folder.remove, paths)
            logger.info(f"[漂流瓶] 清理了 {len(paths)} 个到期的附件")
        files = await asyncio.to_thread(self.folder.abandoned)
        if leftover := await asyncio.to_thread(self.store.unknown, files):
            await settle(self.folder.remove, leftover)

    async def terminate(self) -> None:
        if self._maintainer:
            self._maintainer.cancel()
            await asyncio.gather(self._maintainer, return_exceptions=True)
        if self._running:  # 等正在扔和捡的做完，太久的取消，让它们把瓶子和次数还回去
            _, pending = await asyncio.wait(self._running, timeout=STOP_TIMEOUT)
            for task in pending & self._running:
                task.cancel()
            if self._running:
                await asyncio.wait(self._running, timeout=STOP_TIMEOUT)
        try:
            await self.vault.close()
        finally:
            await settle(self.store.close)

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
            tz=self._timezone(),
        )
        yield self._result(event, text)

    @filter.command("扔漂流瓶")
    async def throw_bottle(self, event: AstrMessageEvent):
        """<内容> [-t 3天]，扔出一个漂流瓶，可以带图片，-t 定时开放；引用图片、视频或文件发送，就把它装进瓶子"""
        yield self._result(event, await self._run(self._throw, event))

    @filter.command("捡漂流瓶")
    async def pick_bottle(self, event: AstrMessageEvent):
        """随机捡一个别人扔的漂流瓶"""
        if text := await self._run(self._pick, event):
            yield event.plain_result(text)

    @filter.command("回漂流瓶")
    async def reply_bottle(self, event: AstrMessageEvent):
        """[编号] <内容>，引用捡到的漂流瓶发送，回应扔它的人，对方也能接着回；不引用时回应最近的一个"""
        yield self._result(event, await self._run(self._reply, event))

    @filter.command("举报漂流瓶")
    async def report_bottle(self, event: AstrMessageEvent):
        """[编号] [原因]，引用不合适的漂流瓶或回应发送，交给管理员处理；不引用时举报最近的一个"""
        yield self._result(event, await self._run(self._report, event))

    @filter.command("我的漂流瓶")
    async def my_bottles(self, event: AstrMessageEvent, target: GreedyStr):
        """[编号|第N页]，查看自己扔出和捡到的漂流瓶；填编号看完整内容"""
        if refusal := await self.vault.busy():
            yield event.plain_result(refusal)
            return
        user = _user(event)
        command = self._command(event.unified_msg_origin, "my_bottles")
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
            if not picked_by_me and bottle.picker and bottle.picked_at:
                title += f"，{texts.when(bottle.picked_at, self._timezone())} 被 {bottle.picker.name} 捡走"
            bottle.poke = False  # 只在捡到的那一刻戳
            try:
                await self._deliver(event, bottle, title)
            except Exception as exc:
                logger.error(f"[漂流瓶] {bottle.id} 号瓶子发送失败：{exc}")
                yield event.plain_result("漂流瓶发送失败，请稍后再试")
            return
        page_match = re.fullmatch(r"第?\s*(\d{1,6})\s*页", target)
        if target and not page_match:
            yield event.plain_result(f"请填漂流瓶的编号或页码，例如 {command} 12")
            return
        page = max(1, int(page_match[1])) if page_match else 1
        thrown, thrown_total = await asyncio.to_thread(self.store.owned, "sender", user, scope, page, MINE_PAGE_SIZE)
        picked, picked_total = await asyncio.to_thread(self.store.owned, "picker", user, scope, page, MINE_PAGE_SIZE)
        if not thrown_total and not picked_total:
            throw = self._command(event.unified_msg_origin, "throw_bottle")
            yield event.plain_result("你还没有扔过或捡到过漂流瓶" + (f"，发送 {throw} 内容 试试吧" if throw else ""))
            return
        pages = -(-max(thrown_total, picked_total) // MINE_PAGE_SIZE)
        if page > pages:
            yield event.plain_result(f"一共只有 {pages} 页")
            return
        text = texts.mine(thrown, thrown_total, picked, picked_total, page, pages, command, self._timezone())
        yield self._result(event, text).use_markdown(False)

    @filter.command("剩余漂流瓶")
    async def remaining_bottles(self, event: AstrMessageEvent):
        """查看还有多少漂流瓶没被捡走"""
        if refusal := await self.vault.busy():
            yield event.plain_result(refusal)
            return
        total, own, sealed = await asyncio.to_thread(
            self.store.remaining, _user(event), self._sea(await self._place(event))
        )
        text = f"🌊 海面上还漂着 {total} 个漂流瓶"
        if own:
            text += f"\n其中 {own} 个是你自己扔的，只能等别人来捡"
        if sealed:
            text += f"\n另有 {sealed} 个定时漂流瓶还没到时间"
        yield event.plain_result(text)

    @filter.command("漂流瓶排行榜", alias={"漂流瓶排行"})
    async def bottle_ranking(self, event: AstrMessageEvent):
        """查看谁扔得最多、谁捡得最多、哪个瓶子漂得最久"""
        if refusal := await self.vault.busy():
            yield event.plain_result(refusal)
            return
        throwers, pickers, longest = await asyncio.to_thread(self.store.ranking, self._sea(await self._place(event)))
        if not throwers and not pickers and not longest:
            yield event.plain_result("还没有人扔过漂流瓶，快来扔第一个吧")
            return
        yield self._result(event, texts.ranking(throwers, pickers, longest, self.isolated)).use_markdown(False)

    @filter.custom_filter(MissedCommand)
    async def missed_command(self, event: AstrMessageEvent):
        """补上 AstrBot 认不出的扔、回应和举报指令，例如引用时自动 @ 了对方、指令后面紧跟图片或表情"""
        if run := self._missed(event):
            yield self._result(event, await self._run(run, event))

    def _missed(self, event: AstrMessageEvent) -> Callable[[AstrMessageEvent], Awaitable[str]] | None:
        """AstrBot 认不出、但其实是扔、回应或举报的消息，返回要执行的操作。

        引用时 QQ 会自动 @ 对方，Telegram 会多一个前缀；QQ 的图片和表情会让前后两段文字连在一起。
        """
        woken = event.is_at_or_wake_command
        if not woken and not any(isinstance(c, Comp.Reply) for c in event.get_messages()):
            return None
        for handler, run in (
            ("throw_bottle", self._throw),
            ("reply_bottle", self._reply),
            ("report_bottle", self._report),
        ):
            if self._typed_text(event, handler, need_prefix=not woken) is not None:
                # 已经唤醒、文字又以指令开头的，AstrBot 自己会执行
                recognized = woken and _starts_with(event.message_str, self._names(handler))
                return run if not recognized and self._permitted(event, handler) else None
        return None

    async def _run(self, action: Callable[[AstrMessageEvent], Awaitable[str]], event: AstrMessageEvent) -> str:
        """执行会改数据的指令；停用插件时要等它们做完再关数据库。"""
        task = asyncio.current_task()
        assert task
        self._running.add(task)
        try:
            return await self.vault.busy() or await action(event)
        finally:
            self._running.discard(task)

    # ---------- 捡 ----------

    async def _pick(self, event: AstrMessageEvent) -> str:
        user = _user(event)
        if refusal := await self._use(user, "pick"):
            return refusal
        if self.junk_messages and random.random() < self.junk_probability:
            return random.choice(self.junk_messages)
        bottle: Bottle | None = None
        shown = asyncio.Event()
        try:
            place = await self._place(event)
            bottle = await settle(self.store.pick, user, place, self._sea(place), event.unified_msg_origin)
            if bottle is None:
                await asyncio.to_thread(self.store.refund, user, "pick")
                return "海面上没有别人的漂流瓶了，过一会儿再来看看吧"
            hint = ""
            if command := self._command(event.unified_msg_origin, "reply_bottle"):
                hint = f"引用这条消息发送 {command} 内容，可以回应扔瓶子的人；不方便引用就写上编号 {bottle.id}"
                if event.get_platform_name() in texts.NO_QUOTE:
                    hint = f"发送 {command} {bottle.id} 内容，可以回应扔瓶子的人"
            await self._deliver(event, bottle, "🍾 你捡到了一个漂流瓶！", hint, shown)
        except BaseException as exc:
            returned = bottle is None or (not shown.is_set() and await settle(self.store.unpick, bottle))
            if returned:
                await settle(self.store.refund, user, "pick")
            if not isinstance(exc, Exception):  # AstrBot 正在重启或停用平台
                raise
            logger.error(f"[漂流瓶] 捡漂流瓶出错：{exc}")
            if not returned:  # 平台报了错，其实已经看到并回应了
                return ""
            return "漂流瓶没能捞上来，已经放回海里了，请稍后再试"
        await self.courier.picked(bottle, self.pick_notice)
        return ""

    # ---------- 扔 ----------

    async def _throw(self, event: AstrMessageEvent) -> str:
        content = self._argument(event, "throw_bottle")
        user = _user(event)
        if await asyncio.to_thread(self.store.banned, user):
            return "管理员已经禁止你扔漂流瓶"
        try:
            content, poke, open_at = options(content, self._timezone())
        except TimerError as exc:
            return str(exc)
        attachments: list[Attachment] = []
        used = False
        try:
            media, quoted = await collect(event, transcribed=self._transcribing(event))
            content = content or quoted
            if not content and not media:
                return (
                    "漂流瓶不能是空的，请写点内容或附上图片\n"
                    "想装视频或文件，先把它发出来，再引用那条消息发送 "
                    f"{self._command(event.unified_msg_origin, 'throw_bottle')}"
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
                    raise MediaError(FULL)
            place = await self._place(event)
            async with self._adding:  # 下载期间别人可能也装了附件，入库前再核对一次
                if attachments and self.max_storage_mb:
                    stored = await asyncio.to_thread(self.store.stored_bytes) + sum(a.size for a in attachments)
                    if stored > self.max_storage_mb * MB:
                        raise MediaError(FULL)
                bottle_id = await settle(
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
        if attachments:
            self.vault.changed.set()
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
        if any(kind_of(c) for c in event.get_messages()):
            return "回应只能是文字，图片和文件带不过去"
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
        mine = self._command(event.unified_msg_origin, "my_bottles")
        seen = f"，发送 {mine} {bottle.id} 时能看到" if mine else ""
        return f"💌 回应已经装进 {bottle.id} 号漂流瓶，对方不一定会收到提醒{seen}"

    async def _report(self, event: AstrMessageEvent) -> str:
        bottle, reason = await self._target(event, "report_bottle")
        if bottle is None:
            return reason
        if bottle.picker is None:
            return f"{bottle.id} 号漂流瓶还没有人捡到，不用举报"
        if not await asyncio.to_thread(self.store.report, bottle.id, _user(event), reason[:REPORT_LENGTH]):
            return f"{bottle.id} 号漂流瓶已经被管理员删掉了"
        return f"已经举报 {bottle.id} 号漂流瓶，管理员会在管理页面处理"

    async def _target(self, event: AstrMessageEvent, handler: str) -> tuple[Bottle | None, str]:
        """找出要回应或举报的瓶子，返回 (瓶子, 剩下的文字)；找不到时文字是原因。

        依次看被引用的消息、开头的编号，都没有就用最近捡到或收到回应的那个。
        """
        user = _user(event)
        text = self._argument(event, handler)
        reply = next((c for c in event.get_messages() if isinstance(c, Comp.Reply)), None)
        quoted = (plain_text(list(reply.chain or [])) or reply.message_str or "") if reply else ""
        rest = text
        if found := texts.bottle_number(quoted):
            number = str(found)
        elif match := re.match(r"#?(\d{1,18})(?:\s+|$)", text):
            number, rest = match[1], text[match.end() :]
        elif event.get_platform_name() in texts.NO_QUOTE:  # 可能引用了，但看不到
            command = self._command(event.unified_msg_origin, handler)
            return None, f"请写上漂流瓶的编号，例如 {command} 12 内容"
        elif reply:  # 引用了转发消息、图片等看不出编号的，不能猜，免得发给别人
            command = self._command(event.unified_msg_origin, handler)
            return None, f"看不出引用的是哪个漂流瓶，请写上编号，例如 {command} 12 内容"
        else:
            number = ""
        if number:
            bottle = await asyncio.to_thread(self.store.get, int(number))
            # 瓶子放回海里又被别人捡到后，以前的通知不能再用来回应，免得把话说给不相干的人
            if bottle and user.same(bottle.sender) and texts.outdated(quoted, bottle, self._timezone()):
                return None, f"这条是以前的通知，{number} 号漂流瓶后来已经放回海里了"
            if bottle and (user.same(bottle.sender) or user.same(bottle.picker)):
                return bottle, rest
            reason = f"你没有扔过或捡到过 {number} 号漂流瓶"
            if rest != text and (latest := await asyncio.to_thread(self.store.latest, user)):
                command = self._command(event.unified_msg_origin, handler)
                reason += f"\n开头的数字会当成编号，如果是内容，请发送 {command} {latest} {text[:50]}"
            return None, reason
        latest = await asyncio.to_thread(self.store.latest, user)
        bottle = await asyncio.to_thread(self.store.get, latest) if latest else None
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

    def _permitted(self, event: AstrMessageEvent, name: str) -> bool:
        """面板里可以把指令设成仅管理员可用，绕过唤醒执行时也要遵守。"""
        config = self.context.get_config(umo=event.unified_msg_origin)
        return all(
            item.filter(event, config)
            for handler in star_handlers_registry.get_handlers_by_module_name(__name__)
            if handler.handler_name == name
            for item in handler.event_filters
            if isinstance(item, PermissionTypeFilter)
        )

    def _names(self, name: str) -> list[str]:
        """一条指令现在的名字，跟随面板里的改名；被停用时为空。"""
        for handler in star_handlers_registry.get_handlers_by_module_name(__name__):
            if handler.handler_name == name and handler.enabled:
                for item in handler.event_filters:
                    if isinstance(item, CommandFilter):
                        return list(item.get_complete_command_names())
        return []

    def _command(self, origin: str, handler: str) -> str:
        """提示里写的指令，带前缀，跟随面板里的改名；被停用时为空。"""
        names = self._names(handler)
        return f"{self._prefix(origin)}{names[0]}" if names else ""

    def _typed_text(self, event: AstrMessageEvent, handler: str, *, need_prefix: bool = False) -> str | None:
        """从消息段里取出指令名后面的文字，保留换行；不是这条指令时返回 None。

        不用 message_str，因为它会把 @ 写成带 QQ 号的文字。
        """
        parts: list[str] = []
        previous: Any = None
        for component in event.get_messages():
            if text := words(component):
                # QQ 的适配器会去掉每段文字两头的空格，图片和表情后面的要补上，免得和选项连在一起
                if parts and isinstance(component, Comp.Plain) and not isinstance(previous, Comp.Plain):
                    parts.append(" ")
                parts.append(text)
            elif isinstance(component, Comp.At) and "".join(parts).strip():
                parts.append(f" @{component.name or component.qq}")
            previous = component
        text = "".join(parts).strip()
        if event.get_platform_name() == "telegram":  # 引用机器人的消息时，适配器会在最前面多加一个
            text = text.removeprefix("/ ").strip()
        prefixes = [p for p in self._prefixes(event.unified_msg_origin) if p and text.startswith(p)]
        if prefixes:
            text = text[len(max(prefixes, key=len)) :].strip()
        elif need_prefix:
            return None
        return _after_command(text, self._names(handler))

    # ---------- 会话信息 ----------

    def _result(self, event: AstrMessageEvent, text: str) -> MessageEventResult:
        """带有群友所写内容的回复，在群里太长时用合并转发。"""
        text = texts.harmless(event.get_platform_name(), text)
        folded = fold(event, [Comp.Plain(text)], self.forward_length)
        return event.chain_result(folded) if folded else event.plain_result(text)

    async def _deliver(
        self, event: AstrMessageEvent, bottle: Bottle, title: str, hint: str = "", shown: asyncio.Event | None = None
    ) -> None:
        zone, again = self._timezone(), self._command(event.unified_msg_origin, "my_bottles")
        await deliver(event, bottle, title, zone, self.vault, self.forward_length, hint=hint, again=again, shown=shown)

    def _transcribing(self, event: AstrMessageEvent) -> bool:
        config = self.context.get_config(umo=event.unified_msg_origin)
        return bool((config.get("provider_stt_settings") or {}).get("enable"))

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

    def _relocate(self, *, remote: bool) -> dict[str, Any]:
        """移到存储桶或移回本地，配置里的开关跟着改，免得重启后又移回去。"""
        try:
            self.vault.send_out() if remote else self.vault.bring_home()
        except BucketError as exc:
            raise WebError(str(exc)) from exc
        bucket = self.config.setdefault("bucket", {})
        if bool(bucket.get("enabled")) != remote:
            bucket["enabled"] = remote
            self.config.save_config()
        return {}

    def _web_handler(self, path: str, method: str):
        async def handle():
            try:
                if await self.vault.busy():
                    raise WebError(self.vault.error or "漂流瓶还在准备，请稍后刷新", 503)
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
                if path in ("bring_home", "send_out"):
                    return json_response(self._relocate(remote=path == "send_out"))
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


def _starts_with(text: str, names: list[str]) -> bool:
    """和 AstrBot 匹配指令的规则一样：空白合并成一个空格，指令名后面是空格或结尾；改过的名字里可以有空格。"""
    text = " ".join(text.split())
    return any(text == name or text.startswith(f"{name} ") for name in names)


def _after_command(text: str, names: list[str]) -> str | None:
    text = text.strip()  # 飞书的富文本消息前面会留有空格，AstrBot 匹配指令时也会去掉
    for name in sorted(names, key=len, reverse=True):
        if text == name:
            return ""
        if not text.startswith(name):
            continue
        rest = text[len(name) :]
        if rest[0].isspace() or rest.startswith("[表情"):  # 指令后面可以紧跟表情，有的平台写成 [表情:名字]
            return rest.strip()
    return None


def _user(event: AstrMessageEvent) -> User:
    user_id = str(event.get_sender_id())
    return User(event.get_platform_name(), user_id, " ".join((event.get_sender_name() or "").split()) or user_id)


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


def _probability(value: Any) -> float:
    try:
        return min(1.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _number(config: AstrBotConfig, key: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(config.get(key, default)))
    except (TypeError, ValueError):
        return default
