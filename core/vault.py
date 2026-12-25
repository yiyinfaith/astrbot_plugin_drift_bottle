"""漂流瓶的数据放在哪里。

默认全部在本地。打开存储桶后，瓶子的文字、状态和附件都移进桶里，核对无误后删掉本地的；
换桶或关掉存储桶时，再从原来的地方移过去。移动的过程可以随时中断，下次接着移。
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import logger

from .bucket import TIDY_SECONDS, Bucket, BucketError, BucketSettings, connect, digest_of
from .media import MediaFolder, drop
from .places import LOCAL, Places
from .store import UNNAMED, Attachment, BottleStore, settle

DATABASE = "bottles.db"  # 瓶子的文字和状态在桶里的文件名
KEEP_SECONDS = 600  # 捡瓶子时下载的附件留多久，协议端可能过一会儿才来取
DIFFERENT = "桶里的文件和上传的不一样，请检查接口地址"  # 例如填成了控制台网址，对什么请求都返回网页
SETTLE_SECONDS = 3  # 移动附件时，隔多久暂存一次进度并删掉已经移走的本地文件
FORGOTTEN = "附件在以前的存储桶里，但那个桶的连接信息已经没有了"
MAX_FAILURES = 2  # 连续失败几个就先停下，等下次再试
RETRY_FIRST = 240
RETRY_LONGEST = 6 * 3600
FIRST_PAUSES = (2, 5)  # 本地是空的、桶里可能有数据时，连不上先隔几秒重试，再让人扔新的
DEAD_SECONDS = 600  # 旧桶连不上多久以后，才能放弃里面的附件
SAMPLES = 5  # 看旧桶还能不能用时，最多抽查几个附件
LOOKUPS = 8  # 放弃附件之前，同时查几个
WAIT_SECONDS = 10  # 刚启动时，指令最多等数据多久
CLOSE_SECONDS = 10
LOCK_SECONDS = 30


class Vault:
    def __init__(
        self, store: BottleStore, folder: MediaFolder, places: Places, settings: BucketSettings, *, enabled: bool
    ) -> None:
        self._store = store
        self._folder = folder
        self._places = places
        self._settings = None if settings.problem() else settings
        self._buckets: dict[str, Bucket] = {}
        for item in (*places.buckets.values(), *([self._settings] if self._settings else [])):
            self._buckets[item.key] = connect(item)
        self._problem = settings.problem() if enabled else ""
        # 配置没填完整时先留在原来的地方
        self.target = places.home if self._problem else settings.key if enabled else LOCAL
        self.error = ""
        self.moving: tuple[int, int] | None = None  # 正在移动附件：(已经移完的, 一共要移动的)
        self.changed = asyncio.Event()
        self.urgent = asyncio.Event()  # 管理员在页面上操作了，不用等更多改动凑在一起
        self._ready = asyncio.Event()  # 数据读好了，可以扔和捡
        self._loaded = False
        self._syncing = asyncio.Lock()
        self._used: dict[str, float] = {}  # 本地还不能删的附件：最近一次用到的时间
        self._troubled: dict[str, tuple[int, float, str]] = {}  # 处理失败的：(次数, 什么时候重试, 原因)
        self._aim = self.target  # 这一次同步要移到哪
        self._arrived: list[str] = []  # 已经传到桶里、进度还没暂存的附件，本地的先留着
        self._settled_at = 0.0
        self._silent: dict[str, float] = {}  # 连不上的旧桶：什么时候再试
        self._silent_reason = ""
        self._silent_since: dict[str, float] = {}  # 从什么时候开始一直连不上
        self._unsure: dict[str, float] = {}  # 到别处找附件时没有回应的桶：什么时候再找
        self._looked: set[tuple[str, str]] = set()  # 已经在 home 里找过的旧附件：(home, 路径)
        self._settle_in()

    @property
    def home(self) -> str:
        return self._places.home

    def watch(self) -> None:
        """数据存在桶里时，每次改动后马上安排上传。"""
        loop = asyncio.get_running_loop()

        def wake() -> None:
            with contextlib.suppress(RuntimeError):  # 正在退出
                loop.call_soon_threadsafe(self.changed.set)

        self._store.changed = wake

    async def close(self) -> None:
        """停用前把没上传的改动传完；传不完的留在本地，下次启动接着传。"""
        try:
            if self._loaded and self._store.dirty:
                # 单独一个任务，取消它时不会影响停用的其余步骤
                push = asyncio.create_task(self._push())
                try:
                    await asyncio.wait([push], timeout=CLOSE_SECONDS)
                finally:
                    push.cancel()
                    [result] = await asyncio.gather(push, return_exceptions=True)
                if result is not None:
                    reason = "连接超时" if isinstance(result, asyncio.CancelledError) else result
                    logger.warning(f"[漂流瓶] 停用前没能把最后的改动传到存储桶，下次启动时再传：{reason}")
        finally:
            for bucket in self._buckets.values():
                await bucket.close()

    # ---------- 给指令和页面用 ----------

    async def busy(self) -> str:
        """数据还没读好时稍等一会儿，仍然不能用就返回原因。"""
        if not self._ready.is_set() and not self.error:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(WAIT_SECONDS):
                    await self._ready.wait()
        if self._ready.is_set():
            return ""
        return "漂流瓶的数据暂时读不出来，请联系管理员" if self.error else "漂流瓶还在准备，请稍后再试"

    async def fetch(self, item: Attachment) -> Path | None:
        """返回附件的本地路径，不在本地时从存储桶下载；文件已经丢失时返回 None。"""
        path = self._folder.path(item)
        if self.local(item):
            self._used[item.path] = time.monotonic()  # 刚用过，晚点再删
            return path
        home = await asyncio.to_thread(self._store.home_of, item.path)
        if not home:
            return path if path.is_file() else None  # 可能刚好移回本地
        if not await self._retrieve(item, home):
            return None
        self._used[item.path] = time.monotonic()
        if await asyncio.to_thread(self._store.home_of, item.path) is None:  # 下载期间瓶子被删了
            self._folder.remove([item.path])
            return None
        return path

    async def remove(self, paths: list[str]) -> None:
        """删掉不再需要的附件；桶里的由后台删除。"""
        await settle(self._folder.remove, paths)
        self.changed.set()

    def local(self, item: Attachment) -> bool:
        """本地有没有能用的；桶里也有时，大小对不上的是断电留下的半个文件，不能用。"""
        try:
            size = self._folder.path(item).stat().st_size
        except OSError:
            return False
        return size == item.size or not item.home

    def lost(self, item: Attachment) -> bool:
        """本地的文件不见了，并且没有存到过桶里。"""
        return not item.home and self.home == LOCAL and not self.local(item)

    def bring_home(self) -> None:
        """移回本地。"""
        self.target, self._problem = LOCAL, ""
        self._hurry()

    def send_out(self) -> None:
        """移到配置里的存储桶；已经在桶里时马上同步一次，之前失败的也重试。"""
        if self._settings is None:
            raise BucketError("还没有配置存储桶，请先在插件配置里填写")
        self.target = self._settings.key
        self._hurry()

    def _hurry(self) -> None:
        self._troubled.clear()
        self._looked.clear()
        self._silent.clear()
        self._unsure.clear()
        self.urgent.set()
        self.changed.set()

    @contextlib.asynccontextmanager
    async def _paused(self) -> AsyncIterator[None]:
        """等后台这一轮同步做完，期间不让它再开始。"""
        try:
            async with asyncio.timeout(LOCK_SECONDS):
                await self._syncing.acquire()
        except TimeoutError as exc:
            raise BucketError("正在移动数据，请稍后再试") from exc
        try:
            yield
        finally:
            self._syncing.release()

    async def clear_local(self, *, everything: bool) -> int:
        """删除本地数据，返回删了几个漂流瓶。

        everything 是管理员看到的情况：True 为数据只存在本地，全部清空；False 为数据在桶里，只清临时附件。
        """
        async with self._paused():
            if everything != (self.home == LOCAL):
                raise BucketError("数据存储的位置刚刚变了，请刷新后再试")
            if everything:
                count, paths = await settle(self._store.wipe)
            elif self.target == LOCAL:
                raise BucketError("正在移回本地，不能删除本地数据")
            elif self._store.dirty or await asyncio.to_thread(self._waiting_here):
                raise BucketError("还有改动没同步到存储桶，请先点「移到存储桶」")
            else:
                count, paths = 0, await asyncio.to_thread(self._spare)
            for path in paths:
                self._used.pop(path, None)
            await settle(self._folder.remove, paths)
        self._hurry()
        return count

    async def leave(self, key: str, *, delete: bool, abandon: bool = False) -> None:
        """处理旧桶：删掉里面的文件，或留着文件只忘掉连接信息。

        还有附件没移完时，abandon 表示放弃它们，用于旧桶已经连不上的情况。
        """
        left = [x for x in await asyncio.to_thread(self._store.elsewhere, self.home) if x.home == key]
        if not (left or key in self._places.buckets) or key in (LOCAL, self.home, self.target):
            raise BucketError("找不到这个旧存储桶，请刷新后再试")
        if left and (delete or not abandon):
            raise BucketError("里面的附件还没移完，请稍后再试")
        if left:
            async with self._paused():  # 找到的附件不能同时又被后台删掉
                if await self._reachable(key):
                    self._hurry()
                    raise BucketError("这个旧存储桶还能连上，会接着移。有的附件读不出来时，请看页面上的出错原因")
                if key in self._buckets and self._fresh(key):
                    raise BucketError("这个旧存储桶刚连不上不久，可能会恢复，请过 10 分钟再试")
                found = await self._locate(left)
                if key in (self.home, self.target):  # 查找期间又要移到这个桶
                    raise BucketError("数据存储的位置刚刚变了，请刷新后再试")
                if self._settings and self._settings.key in found.values():
                    await settle(self._places.add, self._settings)
                await settle(self._store.abandon, key, found)
                self._silent_since.pop(key, None)
            self._hurry()
        if delete:
            await settle(self._places.purge, key)
            self._hurry()
        else:
            await settle(self._store.forget, key)
            await settle(self._places.forget, key)

    def status(self) -> dict[str, Any]:
        """在线程里调用。"""
        moving = self.moving
        old = [
            {
                "key": key,
                "name": self._label(key) or "连接信息已丢失的存储桶",
                "left": len(self._store.stored(key)),
                "purging": key in self._places.purging,
            }
            for key in dict.fromkeys([*self._places.buckets, *sorted(self._store.homes())])
            if key not in (self.home, self.target)
        ]
        return {
            "configured": self._settings is not None,
            "home": self._label(self.home),
            "target": self._label(self.target),
            "switching": self.home != self.target,
            "moving": {"done": moving[0], "total": moving[1]} if moving else None,
            "syncing": self.urgent.is_set() or self._syncing.locked(),
            "synced": not self._store.dirty and not self._waiting_here(),
            "old": old,
            "error": self.error,
        }

    def nap(self) -> int:
        """没有新的改动时，隔多久再同步一次。"""
        if not self._ready.is_set():
            return 60
        return 300 if self.error else KEEP_SECONDS if self._used else 3600

    # ---------- 同步 ----------

    async def sync(self) -> None:
        """把数据移到该在的地方，上传改动，清理不要的。失败的留到以后再试。"""
        async with self._syncing:
            error = await self._sync()
            if error and error != self.error:
                logger.warning(f"[漂流瓶] 存储桶出错，稍后自动重试：{error}")
            self.error = error

    async def _sync(self) -> str:
        if not self._loaded:
            name = self._label(self.home)
            if error := await self._each(["读取"], self._load):
                return f"读不出存在 {name} 里的漂流瓶数据：{error}"
            if not self._store.empty():
                self._ready.set()  # 接着要换桶的话，移动的时候照样能扔能捡
        errors = []
        self._aim = self.target
        if self.home != self.target:
            errors.append(await self._change_home())
        self._ready.set()
        errors.append(await self._each(self._unsent, self._push))
        try:
            await self._check_old()
            errors.append(await self._each(lambda: self._waiting() and self._unseen(), self._recognize))
            errors.append(await self._each(self._waiting, self._move))
            errors.append(await self._each(["进度"], self._keep_progress))
            if self._silent.keys() & await asyncio.to_thread(self._store.homes):
                errors.append(self._silent_reason)
        finally:
            self.moving, self._arrived = None, []  # 没来得及删的本地文件由 _drop 删
        unsent = await self._each(self._unsent, self._push)
        errors.append(unsent)
        if self.home:
            filling = {"home": self.home, "filling": True}
            errors.append(await self._each(lambda: self._store.trash(**filling), self._delete))
        if not unsent:  # 附件移到哪都记好了，才能删旧桶里和本地的
            for key in sorted(self._places.purging):
                errors.append(await self._each([key], self._purge))
            errors.append(await self._each(self._spare, self._drop))
        recent = time.monotonic() - KEEP_SECONDS
        self._used = {name: at for name, at in self._used.items() if at > recent}
        errors.append(await self._each(self._unsent, self._push))
        if self._problem:
            where = f" {self._label(self.home)} 里" if self.home else "本地"
            errors.append(f"{self._problem}，数据仍然存在{where}")
        return next(filter(None, errors), "")

    async def _each[T: (Attachment, str)](
        self, items: list[T] | Callable[[], list[T]], action: Callable[[T], Awaitable[None]]
    ) -> str:
        """逐个处理，返回其中一个错误。

        连续失败就先停下；失败过的隔得越来越久才重试，既不挡住其他文件，也不会反复上传浪费流量。
        """
        error, failures = "", Counter[str]()  # 每个来源分开算，旧桶坏了不耽误上传新的
        try:
            pending = await settle(items) if callable(items) else items
        except sqlite3.Error as exc:
            return f"读取数据库失败：{exc}"
        for item in pending:
            name, source = _name(item), self._source(item)
            if failures[source] >= MAX_FAILURES:
                continue
            count, retry_at, reason = self._troubled.get(name, (0, 0.0, ""))
            if time.monotonic() < retry_at:
                error = error or reason
                continue
            try:
                await action(item)
            except (BucketError, OSError, sqlite3.Error, RuntimeError) as exc:
                error = str(exc) if isinstance(exc, (BucketError, RuntimeError)) else f"读写本地数据失败：{exc}"
                # 数据没读出来时整个插件都用不了，要试得勤一些
                wait = min(RETRY_FIRST * 2**count, RETRY_LONGEST) if self._loaded else 30
                self._troubled[name] = (count + 1, time.monotonic() + wait, error)
                failures[source] += 1
            else:
                self._troubled.pop(name, None)
                failures[source] = 0
        return error

    def _source(self, item: Attachment | str) -> str:
        """附件要从哪里读：本地有时为空，否则是存储桶的 key。"""
        return "" if isinstance(item, str) or self.local(item) else item.home

    # ---------- 瓶子的文字和状态 ----------

    def _settle_in(self) -> None:
        """数据在本地时马上就能用；本地还是空的又要移动去桶里时，先看看桶里有没有以前的数据。"""
        if self.home:
            return
        self._loaded = True
        self._remember()
        if self.target == LOCAL or not self._store.empty():
            self._ready.set()

    async def _load(self, _: str) -> None:
        if unsaved := self._store.interrupted:
            await settle(self._store.load, unsaved)
        else:
            with self._part() as part:
                try:
                    if not await _guard(self._bucket(self.home).get(DATABASE, part)):
                        raise BucketError(f"找不到 {DATABASE}，可能被删掉了")
                    digest = await settle(digest_of, part)
                    await self._reading(self._store.load, part)
                except BucketError:  # 停用的域名可能返回一个网页，读到的不是数据库
                    if not (digest := await self._readdressed(part)):
                        raise
                    await self._reading(self._store.load, part)
                await self._record(digest)
        self._loaded = True
        await settle(self._remember)

    async def _readdressed(self, part: Path) -> str:
        """原来的地址连不上时，看看配置里的是不是同一个桶换了地址，例如从内网地址改成外网地址。

        是的话下载到 part，返回校验值。附件不能直接当成都在，之后再逐个确认。
        """
        settings, home = self._settings, self.home
        if settings is None or self.target != settings.key or home == settings.key:
            return ""
        try:
            if not await _guard(self._bucket(settings.key).get(DATABASE, part)):
                return ""
        except BucketError:
            return ""
        digest = await settle(digest_of, part)
        if digest not in self._places.digests:  # 也可能是以前复制的一份，里面的数据是旧的
            return ""
        await settle(self._places.move, settings.key, settings, digest)
        return digest

    def _remember(self) -> None:
        """配置里的桶用过但没有记录时补上，旧版本没有记录附件在哪个桶。"""
        if self._settings is None:
            return
        key = self._settings.key
        if self._store.uses(UNNAMED):
            self._store.relabel(UNNAMED, key)
        if key in self._places.buckets or self._store.uses(key):
            self._places.add(self._settings)

    async def _change_home(self) -> str:
        """搬家，返回错误。本地是空的时，桶里可能有以前的数据，偶尔连不上就多试几次，免得又开始一份新的。"""
        started = time.monotonic()
        for pause in (*FIRST_PAUSES, 0):
            error = await self._each(["搬家"], self._switch)
            if time.monotonic() - started > WAIT_SECONDS:  # 一次就等了很久，再试只会一直不能用
                break
            if not error or not pause or self._ready.is_set() or self.home == self.target:
                break
            self._troubled.pop("搬家", None)
            await asyncio.sleep(pause)
        return error

    async def _switch(self, _: str) -> None:
        """把瓶子的文字和状态移到 target，附件随后再移动。"""
        key = self.target
        if key == LOCAL:
            await settle(self._store.count_move)
            await settle(self._store.to_local, lambda: self._places.move(LOCAL))
            return
        settings = self._settings
        assert settings
        twin, _ = await self._twin(key, set(self._places.buckets))
        if twin:
            await settle(self._store.relabel, twin, key)
            await settle(self._places.rename, twin, settings)
            if self.home == key:
                return
        bucket = self._bucket(key)

        with self._part() as part:
            if await _guard(bucket.get(DATABASE, part)):
                digest = await settle(digest_of, part)
                theirs, moves, _ = await self._reading(self._store.identify, part)
                ours, moved = await asyncio.to_thread(self._store.identity)
                # 桶里的更新，例如服务器恢复了旧的快照
                newer = theirs == ours and moves > moved
                if theirs != ours or newer:
                    if not await asyncio.to_thread(self._store.empty):
                        found = "桶里的漂流瓶数据比现在的新" if newer else "这个存放目录里已经有另一份漂流瓶数据"
                        way = "点「删除本地数据」" if self.home == LOCAL else "先删掉现在的漂流瓶和黑名单"
                        raise BucketError(f"{found}。想用桶里的，{way}；想用现在的，在插件配置里换一个存放目录")
                    await self._reading(
                        self._store.adopt,
                        part,
                        key,
                        set(self._places.buckets),
                        lambda: self._places.move(key, settings, digest),
                    )
                    return
        await settle(self._store.count_move)
        await settle(self._places.add, settings)  # 传到一半改主意的话，页面上还能删掉已经传的
        with self._part() as part:
            version = await settle(self._store.snapshot, part, key)
            await self._put(bucket, DATABASE, part)
            digest = await settle(digest_of, part)
            await settle(self._store.to_bucket, version, lambda: self._places.move(key, settings, digest))

    def _unsent(self) -> list[str]:
        return ["漂流瓶数据"] if self._store.dirty else []

    async def _push(self, _: str = "") -> None:
        with self._part() as part:
            version = await settle(self._store.snapshot, part, self.home)
            digest = await settle(digest_of, part)
            await self._record(digest, *self._places.digests)  # 传完却没收到结果时，新旧都可能
            await self._put(self._bucket(self.home), DATABASE, part)
            await self._record(digest)
            await settle(self._store.saved, version)

    async def _record(self, *digests: str) -> None:
        try:
            await settle(self._places.record, *digests)
        except OSError as exc:  # 只用来认出换了地址的桶，记不下来也不影响使用
            logger.warning(f"[漂流瓶] 记录存储桶的状态失败：{exc}")

    async def _reading[T](self, read: Callable[..., T], *args: Any) -> T:
        try:
            return await settle(read, *args)
        except sqlite3.Error as exc:
            raise BucketError(f"桶里的 {DATABASE} 打不开，请检查接口地址：{exc}") from exc

    async def _twin(self, key: str, others: set[str]) -> tuple[str | None, set[str]]:
        """返回 (others 里和这个其实是同一个的桶, 连不上所以看不出来的)，例如只是接口地址换了写法。

        放一个小文件，看从别处能不能看到。
        """
        others, silent = others - {key, LOCAL}, set()
        if not others:
            return None, silent
        name, bucket = f"probe-{uuid.uuid4().hex}", self._bucket(key)
        with self._part() as part:
            part.write_text(name)
            await settle(self._store.expect, key, name)  # 没删掉的话以后再清理
            await _guard(bucket.put(name, part))
            try:
                for other in sorted(others):
                    try:
                        found = await _guard(self._bucket(other).get(name, part))
                        if found and part.read_bytes() == name.encode():
                            return other, silent
                        if found:  # 对什么都返回一个网页
                            silent.add(other)
                    except BucketError:
                        silent.add(other)
                return None, silent
            finally:
                with contextlib.suppress(BucketError, TimeoutError):
                    async with asyncio.timeout(TIDY_SECONDS):
                        await _guard(bucket.delete(name))
                    await settle(self._store.forget, key, name)

    # ---------- 附件 ----------

    def _waiting_here(self) -> bool:
        """有没有附件还没移到 home；文件早就丢了的不算。"""
        return any(item.home or self.local(item) for item in self._store.elsewhere(self.home))

    async def _check_old(self) -> None:
        """看看还有附件没移完的旧桶能不能连上。连不上的过一会儿再试，免得每次同步都等它超时。"""
        now = time.monotonic()
        self._silent = {key: at for key, at in self._silent.items() if at > now}
        homes = await asyncio.to_thread(self._store.homes) - {self.home}
        self._silent_since = {key: at for key, at in self._silent_since.items() if key in homes}
        for key in sorted(homes):
            if key not in self._silent and not await self._reachable(key):
                self._silent[key] = time.monotonic() + RETRY_FIRST

    async def _reachable(self, key: str) -> bool:
        """旧桶还能不能用：没有的文件说没有，或者附件还在。停用的域名可能对什么都返回一个网页，不算。"""
        if key not in self._buckets:
            self._silent_reason = FORGOTTEN
            return False
        bucket = self._bucket(key)
        waiting = [x for x in await asyncio.to_thread(self._store.elsewhere, LOCAL) if x.home == key]
        with self._part() as part:
            answers = await asyncio.gather(
                _guard(bucket.get(f"probe-{uuid.uuid4().hex}", part)),
                *(_guard(bucket.has(item.path, item.size)) for item in waiting[:: len(waiting) // SAMPLES + 1]),
                return_exceptions=True,
            )
        if answers[0] is False or True in answers[1:]:
            self._silent_since.pop(key, None)
            return True
        reasons = [str(answer) for answer in answers if isinstance(answer, BaseException)]
        self._silent_reason = reasons[0] if reasons else DIFFERENT
        self._silent_since.setdefault(key, time.monotonic())
        return False

    def _fresh(self, key: str) -> bool:
        """这个桶刚连不上不久，可能会恢复。"""
        return time.monotonic() - self._silent_since[key] < DEAD_SECONDS

    def _quiet(self, key: str) -> bool:
        """这个桶刚才没有回应，先不找它。"""
        now = time.monotonic()
        return self._silent.get(key, 0) > now or self._unsure.get(key, 0) > now

    def _elsewhere(self, item: Attachment) -> list[str]:
        """除了记录的地方，还可能在哪些桶里找到：现在用的、用过的和配置里填的。"""
        keys = [self.home, *self._places.buckets, *([self._settings.key] if self._settings else [])]
        return [key for key in dict.fromkeys(keys) if key not in (LOCAL, item.home)]

    def _unseen(self) -> list[Attachment]:
        """旧桶连不上、别处也还没找过的附件。旧桶正常的照常移动，移动的时候会核对内容。"""
        items = [x for x in self._store.elsewhere(self.home) if x.home in self._silent and not self.local(x)]
        return [x for x in items if any(self._worth(key, x) for key in self._elsewhere(x))]

    def _worth(self, key: str, item: Attachment) -> bool:
        return not self._quiet(key) and (key, item.path) not in self._looked

    async def _recognize(self, item: Attachment) -> None:
        """桶换了地址，或用别的工具复制过时，别的桶里可能已经有这个附件。"""
        for key in self._elsewhere(item):
            if self.target != self._aim:
                return
            if not self._worth(key, item):
                continue
            try:
                held = await (self._holds(key, item) if key == self.home else self._pull(item, key))
            except BucketError:
                if key == self.home:
                    raise
                self._unsure[key] = time.monotonic() + RETRY_FIRST
                continue
            self._looked.add((key, item.path))
            if held and key == self.home:
                await settle(self._store.arrive, item.path, key)
                if item.home not in self._places.buckets:  # 没有连接信息，以后也删不了
                    await settle(self._store.forget, item.home, item.path)
            if held:  # 在别的桶里时，已经下载到本地，接着由 _move 移动
                return

    def _waiting(self) -> list[Attachment]:
        items = self._store.elsewhere(self.home)
        if items:
            self.moving = (0, len(items))
            if self.home:
                self._store.expect(self.home, *(item.path for item in items if item.home or self.local(item)))
        return items

    async def _move(self, item: Attachment) -> None:
        """把一个附件移到 home；本地有就用本地的，没有才从原来的桶下载。"""
        if self.target != self._aim:  # 管理员改了主意，剩下的不用移动了
            return
        home, path = self.home, self._folder.path(item)
        if not self.local(item):
            if not item.home:  # 本地文件丢了，或瓶子刚被删；其他原因读不了的要报错
                with contextlib.suppress(FileNotFoundError):
                    path.stat()
                return
            if item.home in self._silent:  # 等它恢复，或由管理员放弃
                return
            if not await self._download(item, item.home):  # 原来的桶里也没有了，不用再找
                await settle(self._store.arrive, item.path, home)
                return
        if home:
            bucket = self._bucket(home)
            with contextlib.suppress(FileNotFoundError):  # 上传前瓶子刚被删
                if await _guard(bucket.matches(item.path, path)) is not True:  # 上次传过的不用再传
                    await self._put(bucket, item.path, path, item.mime)
                if await settle(self._store.arrive, item.path, home):
                    self._arrived.append(item.path)
                    if time.monotonic() - self._settled_at >= SETTLE_SECONDS:
                        await self._keep_progress()
                else:  # 移动的时候瓶子被删了
                    self._folder.remove([item.path])
        elif not await settle(self._store.arrive, item.path, home):
            self._folder.remove([item.path])
        if self.moving:
            self.moving = (self.moving[0] + 1, self.moving[1])

    async def _keep_progress(self, _: str = "") -> None:
        """先暂存移到了哪，再删本地的附件，中途断电也不会找不到文件。"""
        names, self._arrived = self._arrived, []
        self._settled_at = time.monotonic()
        if names:
            await settle(self._store.keep)
        for name in names:
            self._drop_unused(name)

    async def _put(self, bucket: Bucket, name: str, path: Path, mime: str = "application/octet-stream") -> None:
        """上传并核对，不一样时抛出异常。"""
        await _guard(bucket.put(name, path, mime))
        if not await _guard(bucket.verify(name, path)):
            raise BucketError(DIFFERENT)

    async def _download(self, item: Attachment, home: str) -> bool:
        """从桶里下载到附件目录，桶里没有时返回 False。"""
        found = await self._pull(item, home)
        if found is None:
            raise BucketError(DIFFERENT)
        return found

    async def _pull(self, item: Attachment, home: str) -> bool | None:
        """和 _download 一样，大小对不上时返回 None。"""
        with self._part() as part:
            if not await _guard(self._bucket(home).get(item.path, part)):
                return False
            if part.stat().st_size != item.size:
                return None
            part.replace(self._folder.path(item))
        return True

    async def _retrieve(self, item: Attachment, home: str) -> bool:
        """从 home 下载；连不上时到别处找找。已经知道连不上的桶不再等它超时。"""
        error = BucketError(self._silent_reason)
        if not self._silent.get(home, 0) > time.monotonic():
            try:
                return await self._download(item, home)
            except BucketError as exc:
                error = exc
        for other in self._elsewhere(item):
            if other != home and not self._quiet(other):
                try:
                    if await self._pull(item, other):
                        return True
                except BucketError:
                    self._unsure[other] = time.monotonic() + RETRY_FIRST
        raise error

    async def _holds(self, home: str, item: Attachment) -> bool:
        """这个桶里有没有这个附件，光看大小看不出来时下载下来。"""
        found = await _guard(self._bucket(home).has(item.path, item.size))
        return await self._pull(item, home) is True if found is None else found

    async def _locate(self, items: list[Attachment]) -> dict[str, str]:
        """放弃附件之前再找一遍，返回还有的和存在哪；有桶连不上、确认不了时抛出异常。items 都在同一个旧桶里。"""
        # 自己也有附件没移完的旧桶可能同样坏了，互相等的话谁都放弃不了，所以早就连不上的跳过
        stuck = await asyncio.to_thread(self._store.homes) - {self.home}
        keys = []
        for key in self._elsewhere(items[0]):
            if await self._reachable(key):
                keys.append(key)
            elif key not in stuck or (key in self._buckets and self._fresh(key)):
                raise BucketError(
                    f"连不上 {self._label(key)}，确认不了里面有没有这些附件，请稍后再试。"
                    "它也不用了的话，先对它点「保留旧桶文件」，或清空插件配置里的存储桶"
                )
        found: dict[str, str] = {}
        limit = asyncio.Semaphore(LOOKUPS)

        async def look(item: Attachment) -> None:
            if self.local(item):
                found[item.path] = LOCAL
                return
            for key in keys:
                async with limit:
                    if await self._holds(key, item):
                        found[item.path] = key
                        return

        try:
            async with asyncio.TaskGroup() as group:
                for item in items:
                    group.create_task(look(item))
        except ExceptionGroup as errors:
            raise BucketError(f"确认不了别的存储桶里有没有这些附件，请稍后再试：{errors.exceptions[0]}") from None
        return found

    async def _delete(self, name: str) -> None:
        home = self.home
        await _guard(self._bucket(home).delete(name))
        await settle(self._store.forget, home, name)

    async def _purge(self, key: str) -> None:
        """删掉旧桶里属于这个插件的文件；中途断了下次接着删。"""
        if key in (self.home, self.target) or await asyncio.to_thread(self._store.stored, key):
            return  # 又要用这个桶，或又有附件要从里面读
        twin, silent = await self._twin(key, await asyncio.to_thread(self._in_use))
        if silent and not twin:
            names = "、".join(self._label(other) or "以前的存储桶" for other in sorted(silent))
            raise BucketError(f"连不上 {names}，确认不了和旧桶是不是同一个，暂时不能删除旧桶文件")
        if twin:  # 和还在用的是同一个桶，不能删
            await settle(self._store.relabel, key, twin)
            await settle(self._places.forget, key)
            return
        bucket = self._bucket(key)
        for name in await asyncio.to_thread(self._store.trash, key, filling=False):
            if key not in self._places.purging:  # 管理员改成保留了
                return
            await _guard(bucket.delete(name))
            await settle(self._store.forget, key, name)
        if key not in self._places.purging:
            return
        await _guard(bucket.delete(DATABASE))
        await settle(self._places.forget, key)
        logger.info(f"[漂流瓶] 已经删掉旧存储桶 {self._label(key)} 里的文件")

    def _in_use(self) -> set[str]:
        return {self.home, *(key for key in list(self._places.buckets) if self._store.stored(key))}

    def _spare(self) -> list[str]:
        """已经在桶里、本地又用不着了的附件。"""
        if not self.home:
            return []
        names = {path.name for path in self._folder.root.iterdir()}
        return sorted(names & self._store.stored(self.home))

    async def _drop(self, name: str) -> None:
        """删之前看一眼桶里的还在不在，不在了就用本地的补上。"""
        if time.monotonic() - self._used.get(name, float("-inf")) < KEEP_SECONDS:
            return
        bucket, item = self._bucket(self.home), await asyncio.to_thread(self._store.find, name)
        if item and self.local(item):
            path = self._folder.path(item)
            with contextlib.suppress(FileNotFoundError):  # 刚好被删掉
                held = await _guard(bucket.has(name, item.size))
                if held is None:
                    held = await _guard(bucket.verify(name, path))
                if not held:
                    await self._put(bucket, name, path, item.mime)
        self._drop_unused(name)

    def _drop_unused(self, name: str) -> None:
        """这里不能有 await，免得检查后刚好有人来取。"""
        if time.monotonic() - self._used.get(name, float("-inf")) >= KEEP_SECONDS:
            self._used.pop(name, None)
            self._folder.remove([name])

    # ---------- 小工具 ----------

    def _bucket(self, key: str) -> Bucket:
        if key not in self._buckets:
            raise BucketError(FORGOTTEN)
        return self._buckets[key]

    def _label(self, key: str) -> str:
        """桶的名字，本地为空。"""
        if self._settings and key == self._settings.key:
            return self._settings.label
        settings = self._places.buckets.get(key)
        return settings.label if settings else ""

    @contextmanager
    def _part(self) -> Iterator[Path]:
        part = self._folder.root / f"{uuid.uuid4().hex}.part"
        try:
            yield part
        finally:
            drop(part)


def _name(item: Attachment | str) -> str:
    return item if isinstance(item, str) else item.path


async def _guard[T](call: Awaitable[T]) -> T:
    """把网络错误统一成 BucketError。"""
    try:
        return await call
    except TimeoutError as exc:
        raise BucketError("连接超时") from exc
    except (aiohttp.ClientError, ValueError) as exc:
        raise BucketError(f"连接失败：{type(exc).__name__}") from exc
