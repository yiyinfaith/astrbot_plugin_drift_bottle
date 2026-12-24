"""附件放在哪里：默认只在本地；打开存储桶后由后台上传，本地只留最近用过的。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, tzinfo
from pathlib import Path

import aiohttp

from astrbot.api import logger

from .bucket import Bucket, BucketError
from .media import MediaFolder, drop
from .store import Attachment, BottleStore, settle

CACHE_SECONDS = 3600  # 已经上传的附件在本地留多久，协议端可能过一会儿才来取
BACKUP_INTERVAL = 3600
DIFFERENT = "桶里的文件和上传的不一样，请检查接口地址"  # 例如填成了控制台网址，对什么请求都返回网页
MAX_FAILURES = 2  # 连续失败几个就先停下，等下次再试
RETRY_FIRST = 240
RETRY_LONGEST = 6 * 3600


class Vault:
    def __init__(self, store: BottleStore, folder: MediaFolder, bucket: Bucket | None, *, enabled: bool) -> None:
        self._store = store
        self._folder = folder
        self._bucket = bucket  # 关掉开关后仍然保留，用来读取以前上传的附件
        self.enabled = enabled and bucket is not None
        self.error = ""
        self.changed = asyncio.Event()
        self._syncing = asyncio.Lock()
        self._tz: tzinfo | None = None
        self._troubled: dict[str, tuple[int, float, str]] = {}  # 处理失败的文件：(次数, 什么时候重试, 原因)
        self._backed_up = -1  # 上次备份时的数据版本
        self._backup_at = float("-inf")

    async def close(self) -> None:
        if self._bucket:
            await self._bucket.close()

    async def fetch(self, item: Attachment) -> Path | None:
        """返回附件的本地路径，不在本地时从存储桶下载；文件已经丢失时返回 None。"""
        path = self._folder.path(item)
        if path.is_file():
            if item.remote:
                with contextlib.suppress(OSError):
                    os.utime(path)  # 刚用过，晚点再清理
            return path
        if not item.remote:
            return None
        if self._bucket is None:
            raise BucketError("附件在存储桶里，但存储桶的配置不完整")
        part = path.with_name(f"{uuid.uuid4().hex}.part")
        try:
            if not await _guard(self._bucket.get(item.path, part)):
                return None
            if part.stat().st_size != item.size:
                raise BucketError(DIFFERENT)
            part.replace(path)
        finally:
            drop(part)
        if not await asyncio.to_thread(self._store.has_attachment, item.path):  # 下载期间瓶子被删了
            await asyncio.to_thread(self._folder.remove, [item.path])
            return None
        return path

    async def remove(self, paths: list[str]) -> None:
        """删掉不再需要的附件；桶里的由后台删除。"""
        await settle(self._folder.remove, paths)
        self.changed.set()

    def local(self, item: Attachment) -> bool:
        return self._folder.path(item).is_file()

    async def sync(self, tz: tzinfo | None = None) -> None:
        """上传新附件、删除桶里不要的、清理本地缓存、备份数据库。失败的留到以后再试。"""
        if self._bucket is None:
            return
        self._tz = tz
        async with self._syncing:
            errors = []
            if self.enabled:
                errors.append(await self._each(self._store.local_attachments, self._upload))
            errors.append(await self._each(self._store.trash, self._delete))
            errors.append(await self._each(self._expired_cache, self._drop_cache))
            if self.enabled:
                errors.append(await self._each(lambda: ["数据库备份"], self._backup))
            error = next(filter(None, errors), "")
            if error and error != self.error:
                logger.warning(f"[漂流瓶] 存储桶出错，稍后自动重试：{error}")
            self.error = error

    async def _each[T: (Attachment, str)](
        self, items: Callable[[], list[T]], action: Callable[[T], Awaitable[None]]
    ) -> str:
        """逐个处理，返回其中一个错误。

        连续失败就先停下；失败过的文件隔得越来越久才重试，既不挡住其他文件，也不会反复上传浪费流量。
        """
        error, failures = "", 0
        try:
            pending = await asyncio.to_thread(items)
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
            except (BucketError, OSError, sqlite3.Error) as exc:
                error = str(exc) if isinstance(exc, BucketError) else f"读写本地文件失败：{exc}"
                wait = min(RETRY_FIRST * 2**count, RETRY_LONGEST)
                self._troubled[name] = (count + 1, time.monotonic() + wait, error)
                failures += 1
                if failures >= MAX_FAILURES:
                    break
            else:
                self._troubled.pop(name, None)
                failures = 0
        return error

    async def _upload(self, item: Attachment) -> None:
        assert self._bucket
        path = self._folder.path(item)
        if not path.is_file():  # 本地文件丢了，或瓶子刚被删
            return
        await asyncio.to_thread(self._store.mark_uploading, item.path)
        try:
            await _guard(self._bucket.put(item.path, path, item.mime))
        except FileNotFoundError:  # 本地文件丢了，或上传前瓶子刚被删
            return
        if await asyncio.to_thread(self._store.mark_remote, item.path):
            with contextlib.suppress(OSError):
                os.utime(path)

    async def _delete(self, name: str) -> None:
        assert self._bucket
        await _guard(self._bucket.delete(name))
        await asyncio.to_thread(self._store.forget, name)

    async def _backup(self, _: str) -> None:
        assert self._bucket
        version, now = self._store.version, time.monotonic()
        if version == self._backed_up or now - self._backup_at < BACKUP_INTERVAL:
            return
        if not await asyncio.to_thread(self._store.has_bottles):
            return
        part = self._folder.root / f"{uuid.uuid4().hex}.part"
        weekday = datetime.now(self._tz).isoweekday()  # 按星期几命名，一周后自己盖掉，不用再删
        try:
            await settle(self._store.backup, part)
            await _guard(self._bucket.put(f"backup/bottles-{weekday}.db", part))
        finally:
            drop(part)
        self._backed_up, self._backup_at = version, now

    def _expired_cache(self) -> list[str]:
        """已经上传、又有一阵没用过的本地文件。"""
        result = []
        for name in self._store.remote_paths():
            if self._expired(name):
                result.append(name)
        return result

    def _expired(self, name: str) -> bool:
        try:
            return (self._folder.root / name).stat().st_mtime < time.time() - CACHE_SECONDS
        except OSError:
            return False

    async def _drop_cache(self, name: str) -> None:
        """确认桶里有这个文件才删本地的，桶坏了或换过桶时本地的还能用。"""
        assert self._bucket
        size = await _guard(self._bucket.size(name))
        if size is None:
            await asyncio.to_thread(self._store.mark_local, name)
            self.changed.set()
        elif self._expired(name):  # 确认期间可能刚有人取用
            if size != (self._folder.root / name).stat().st_size:
                raise BucketError(DIFFERENT)
            await asyncio.to_thread(self._folder.remove, [name])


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
