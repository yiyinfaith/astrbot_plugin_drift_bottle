"""漂流瓶的数据放在哪里。

默认全部在本地。打开存储桶后，瓶子的文字、状态和附件都搬进桶里，核对无误后删掉本地的；
换桶或关掉存储桶时，再从原来的地方搬过去。搬的过程可以随时中断，下次接着搬。
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import logger

from .bucket import Bucket, BucketError, BucketSettings, connect
from .media import MediaFolder, drop
from .places import LOCAL, Places
from .store import UNNAMED, Attachment, BottleStore, settle

DATABASE = "bottles.db"  # 瓶子的文字和状态在桶里的文件名
KEEP_SECONDS = 600  # 捡瓶子时下载的附件留多久，协议端可能过一会儿才来取
DIFFERENT = "桶里的文件和上传的不一样，请检查接口地址"  # 例如填成了控制台网址，对什么请求都返回网页
MAX_FAILURES = 2  # 连续失败几个就先停下，等下次再试
RETRY_FIRST = 240
RETRY_LONGEST = 6 * 3600
WAIT_SECONDS = 10  # 刚启动时，指令最多等数据多久
CLOSE_SECONDS = 10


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
        self.moving: tuple[int, int] | None = None  # 正在搬附件：(已经搬完的, 一共要搬的)
        self.changed = asyncio.Event()
        self._ready = asyncio.Event()  # 数据读好了，可以扔和捡
        self._loaded = False
        self._syncing = asyncio.Lock()
        self._used: dict[str, float] = {}  # 本地还不能删的附件：最近一次用到的时间
        self._troubled: dict[str, tuple[int, float, str]] = {}  # 处理失败的：(次数, 什么时候重试, 原因)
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
            async with asyncio.timeout(CLOSE_SECONDS):
                if self._loaded and self._store.dirty:
                    await self._push()
        except (BucketError, OSError, sqlite3.Error) as exc:  # TimeoutError 也是 OSError
            logger.warning(f"[漂流瓶] 停用前没能把最后的改动传到存储桶，下次启动时再传：{exc}")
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
        if path.is_file():
            self._used[item.path] = time.monotonic()  # 刚用过，晚点再删
            return path
        home = await asyncio.to_thread(self._store.home_of, item.path)
        if not home:
            return path if path.is_file() else None  # 可能刚好搬回本地
        if not await self._download(item, home):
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
        return self._folder.path(item).is_file()

    def lost(self, item: Attachment) -> bool:
        """本地的文件不见了，并且没有存到过桶里。"""
        return not item.home and self.home == LOCAL and not self.local(item)

    def bring_home(self) -> None:
        """搬回本地。"""
        self.target, self._problem = LOCAL, ""
        self._troubled.clear()
        self.changed.set()

    async def leave(self, key: str, *, delete: bool) -> None:
        """处理已经搬空的旧桶：删掉里面的文件，或留着文件只忘掉连接信息。"""
        if key not in self._places.buckets or key in (self.home, self.target):
            raise BucketError("找不到这个旧存储桶，请刷新后再试")
        if await asyncio.to_thread(self._store.stored, key):
            raise BucketError("里面的附件还没搬完，请稍后再试")
        if delete:
            await settle(self._places.purge, key)
            self._troubled.clear()
            self.changed.set()
        else:
            await settle(self._store.forget, key)
            await settle(self._places.forget, key)

    def status(self) -> dict[str, Any]:
        """在线程里调用。"""
        old = [
            {
                "key": key,
                "name": settings.label,
                "left": len(self._store.stored(key)),
                "purging": key in self._places.purging,
            }
            for key, settings in self._places.buckets.items()
            if key not in (self.home, self.target)
        ]
        return {
            "configured": self._settings is not None,
            "home": self._label(self.home),
            "target": self._label(self.target),
            "switching": self.home != self.target,
            "moving": dict(zip(("done", "total"), self.moving, strict=True)) if self.moving else None,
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
        """把数据搬到该在的地方，上传改动，清理不要的。失败的留到以后再试。"""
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
        errors = []
        if self.home != self.target:
            errors.append(await self._each(["搬家"], self._switch))
        self._ready.set()
        errors.append(await self._each(self._unsent, self._push))
        try:
            errors.append(await self._each(self._waiting, self._move))
        finally:
            self.moving = None
        if self.home:
            filling = {"home": self.home, "filling": True}
            errors.append(await self._each(lambda: self._store.trash(**filling), self._delete))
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
        error, failures = "", 0
        try:
            pending = await asyncio.to_thread(items) if callable(items) else items
        except sqlite3.Error as exc:
            return f"读取数据库失败：{exc}"
        for item in pending:
            name = _name(item)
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
                failures += 1
                if failures >= MAX_FAILURES:
                    break
            else:
                self._troubled.pop(name, None)
                failures = 0
        return error

    # ---------- 瓶子的文字和状态 ----------

    def _settle_in(self) -> None:
        """数据在本地时马上就能用；本地还是空的又要搬去桶里时，先看看桶里有没有以前的数据。"""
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
                if not await _guard(self._bucket(self.home).get(DATABASE, part)):
                    raise BucketError(f"找不到 {DATABASE}，可能被删掉了")
                await self._reading(self._store.load, part)
        self._loaded = True
        await settle(self._remember)

    def _remember(self) -> None:
        """配置里的桶用过但没有记录时补上，旧版本没有记录附件在哪个桶。"""
        if self._settings is None:
            return
        key = self._settings.key
        if self._store.uses(UNNAMED):
            self._store.relabel(UNNAMED, key)
        if key in self._places.buckets or self._store.uses(key):
            self._places.add(self._settings)

    async def _switch(self, _: str) -> None:
        """把瓶子的文字和状态搬到 target，附件随后再搬。"""
        key = self.target
        if key == LOCAL:
            await settle(self._store.count_move)
            await settle(self._store.to_local, lambda: self._places.move(LOCAL))
            return
        settings = self._settings
        assert settings
        if twin := await self._twin(key):
            await settle(self._store.relabel, twin, key)
            await settle(self._places.rename, twin, settings)
            if self.home == key:
                return
        bucket = self._bucket(key)

        def commit() -> None:
            self._places.move(key, settings)

        with self._part() as part:
            if await _guard(bucket.get(DATABASE, part)):
                (theirs, moves), (ours, moved) = (
                    await self._reading(self._store.identify, part),
                    self._store.identity(),
                )
                if theirs == ours and moves > moved:  # 例如服务器恢复了旧的快照
                    raise BucketError(
                        "桶里的漂流瓶数据比现在的新。想用桶里的，停用插件后删掉数据目录里的 bottles.db；想用现在的，换一个存放目录"
                    )
                if theirs != ours:
                    if not await asyncio.to_thread(self._store.empty):
                        raise BucketError(
                            "这个存放目录里已经有另一份漂流瓶数据。想用那一份，先删掉现在的漂流瓶和黑名单；想留着现在的，换一个存放目录"
                        )
                    await self._reading(self._store.adopt, part, key, commit)
                    return
        await settle(self._store.count_move)
        await settle(self._places.add, settings)  # 传到一半改主意的话，页面上还能删掉已经传的
        with self._part() as part:
            version = await settle(self._store.snapshot, part, key)
            await self._put(bucket, DATABASE, part)
            await settle(self._store.to_bucket, version, commit)

    def _unsent(self) -> list[str]:
        return ["漂流瓶数据"] if self._store.dirty else []

    async def _push(self, _: str = "") -> None:
        with self._part() as part:
            version = await settle(self._store.snapshot, part, self.home)
            await self._put(self._bucket(self.home), DATABASE, part)
            await settle(self._store.saved, version)

    async def _reading[T](self, read: Callable[..., T], *args: Any) -> T:
        try:
            return await settle(read, *args)
        except sqlite3.Error as exc:
            raise BucketError(f"桶里的 {DATABASE} 打不开，请检查接口地址：{exc}") from exc

    async def _twin(self, key: str) -> str | None:
        """用过的桶里和这个其实是同一个的，例如只是接口地址换了写法。放一个小文件，看从别处能不能看到。"""
        others = [other for other in self._places.buckets if other != key]
        if not others:
            return None
        name, bucket = f"probe-{uuid.uuid4().hex}", self._bucket(key)
        with self._part() as part:
            part.write_text(name)
            await settle(self._store.expect, name, key)  # 没删掉的话以后再清理
            await _guard(bucket.put(name, part))
            try:
                for other in others:
                    with contextlib.suppress(BucketError):  # 旧桶已经连不上的不用管
                        if await _guard(self._bucket(other).verify(name, part)):
                            return other
                return None
            finally:
                with contextlib.suppress(BucketError):
                    await _guard(bucket.delete(name))
                    await settle(self._store.forget, key, name)

    # ---------- 附件 ----------

    def _waiting(self) -> list[Attachment]:
        items = self._store.elsewhere(self.home)
        if items:
            self.moving = (0, len(items))
        return items

    async def _move(self, item: Attachment) -> None:
        """把一个附件搬到 home；本地有就用本地的，没有才从原来的桶下载。"""
        home, path = self.home, self._folder.path(item)
        if not path.is_file():
            if not item.home:  # 本地文件丢了，或瓶子刚被删
                return
            if not await self._download(item, item.home):  # 原来的桶里也没有了，不用再找
                await settle(self._store.arrive, item.path, home)
                return
        if home:
            bucket = self._bucket(home)
            await settle(self._store.expect, item.path, home)
            with contextlib.suppress(FileNotFoundError):  # 上传前瓶子刚被删
                if await _guard(bucket.matches(item.path, path)) is not True:  # 上次传过的不用再传
                    await self._put(bucket, item.path, path, item.mime)
                if await settle(self._store.arrive, item.path, home):
                    self._drop_unused(item.path)
                else:  # 搬的时候瓶子被删了
                    self._folder.remove([item.path])
        elif not await settle(self._store.arrive, item.path, home):
            self._folder.remove([item.path])
        if self.moving:
            self.moving = (self.moving[0] + 1, self.moving[1])

    async def _put(self, bucket: Bucket, name: str, path: Path, mime: str = "application/octet-stream") -> None:
        """上传并核对，不一样时抛出异常。"""
        await _guard(bucket.put(name, path, mime))
        if not await _guard(bucket.verify(name, path)):
            raise BucketError(DIFFERENT)

    async def _download(self, item: Attachment, home: str) -> bool:
        """从桶里下载到附件目录，桶里没有时返回 False。"""
        path = self._folder.path(item)
        with self._part() as part:
            if not await _guard(self._bucket(home).get(item.path, part)):
                return False
            if part.stat().st_size != item.size:
                raise BucketError(DIFFERENT)
            part.replace(path)
        return True

    async def _delete(self, name: str) -> None:
        home = self.home
        await _guard(self._bucket(home).delete(name))
        await settle(self._store.forget, home, name)

    async def _purge(self, key: str) -> None:
        """删掉旧桶里属于这个插件的文件；中途断了下次接着删。"""
        if await asyncio.to_thread(self._store.stored, key):
            return  # 又有附件要从里面读，等搬完
        if self.home and await self._twin(key):  # 和现在用的是同一个桶，不能删
            await settle(self._store.forget, key)
            await settle(self._places.forget, key)
            return
        bucket = self._bucket(key)
        for name in await asyncio.to_thread(self._store.trash, key, filling=False):
            await _guard(bucket.delete(name))
            await settle(self._store.forget, key, name)
        await _guard(bucket.delete(DATABASE))
        await settle(self._places.forget, key)
        logger.info(f"[漂流瓶] 已经删掉旧存储桶 {self._label(key)} 里的文件")

    def _spare(self) -> list[str]:
        """已经在桶里、本地又用不着了的附件。"""
        if not self.home:
            return []
        names = {path.name for path in self._folder.root.iterdir()}
        return sorted(names & self._store.stored(self.home))

    async def _drop(self, name: str) -> None:
        self._drop_unused(name)

    def _drop_unused(self, name: str) -> None:
        """这里不能有 await，免得检查后刚好有人来取。"""
        if time.monotonic() - self._used.get(name, float("-inf")) >= KEEP_SECONDS:
            self._used.pop(name, None)
            self._folder.remove([name])

    # ---------- 小工具 ----------

    def _bucket(self, key: str) -> Bucket:
        if key not in self._buckets:
            raise BucketError("附件在以前的存储桶里，但那个桶的连接信息已经没有了")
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
