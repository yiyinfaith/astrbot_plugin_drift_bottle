"""管理页面用的接口。"""

from __future__ import annotations

import asyncio
import base64
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .bucket import BucketError
from .courier import Courier, CourierError
from .media import MB, MediaError, MediaFolder
from .store import EVERYWHERE, PANEL, SORTS, Attachment, Bottle, BottleStore, Note, Place, User, settle
from .timer import LONGEST
from .vault import Vault

PAGE_SIZE = 20
PREVIEW_LIMIT = 20 * MB
FULL = "附件总空间满了，请先删除一些漂流瓶，或在插件配置里调大上限"
STAGED_SECONDS = 86400  # 编辑框可能开很久，关掉时页面会主动清理
PREVIEW_TYPES = {
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/avif",
    "video/mp4", "video/webm",
    "audio/mpeg", "audio/wav", "audio/x-wav", "audio/ogg", "audio/mp4", "audio/aac", "audio/flac",
}  # fmt: skip


class WebError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Limits:
    text: int
    images: int
    file_mb: int
    storage_mb: int  # 0 为不限制


class WebApi:
    def __init__(
        self, store: BottleStore, folder: MediaFolder, limits: Limits, courier: Courier, vault: Vault, *, isolated: bool
    ) -> None:
        self._courier = courier
        self._vault = vault
        self._limits = limits
        self._staged: dict[str, tuple[Attachment, float]] = {}
        self._store = store
        self._folder = folder
        self._isolated = isolated

    async def bottles(self, query: Mapping[str, Any]) -> dict[str, Any]:
        page = max(1, _int(query.get("page"), 1))
        filters = {
            "status": str(query.get("status") or ""),
            "query": str(query.get("q") or "").strip()[:100],
            "scope": str(query.get("scope") or ""),
            "sort": str(query.get("sort") or "newest"),
        }
        if filters["sort"] not in SORTS:
            raise WebError("不支持这种排序")
        items, total = await asyncio.to_thread(self._store.search, page=page, size=PAGE_SIZE, **filters)
        pages = max(1, -(-total // PAGE_SIZE))
        if page > pages:  # 删到最后一页空了时退回上一页
            page = pages
            items, total = await asyncio.to_thread(self._store.search, page=page, size=PAGE_SIZE, **filters)
        return {
            "items": [self._row(b) for b in items],
            "total": total,
            "page": page,
            "pages": pages,
            "summary": await asyncio.to_thread(self._store.summary),
            "isolated": self._isolated,
            "storage": await self.storage({}),
            "limits": {"text": self._limits.text, "images": self._limits.images, "file_mb": self._limits.file_mb},
        }

    async def storage(self, query: Mapping[str, Any]) -> dict[str, Any]:
        """数据存在哪、移到哪一步了。"""
        return await asyncio.to_thread(self._vault.status)

    async def bottle(self, query: Mapping[str, Any]) -> dict[str, Any]:
        bottle = await asyncio.to_thread(self._store.get, _int(query.get("id")))
        if bottle is None:
            raise WebError("这个漂流瓶已经不在了", 404)
        return {
            **self._row(bottle),
            "content": bottle.content,
            "poke": bottle.poke,
            "attachments": [self._file(a) for a in bottle.attachments],
            "replies": [_note(note) for note in bottle.replies],
            "reports": [_note(note) for note in bottle.reports],
            "banned": {
                "thrown": await asyncio.to_thread(self._store.banned, bottle.sender),
                "picked": bottle.picker is not None and await asyncio.to_thread(self._store.banned, bottle.picker),
            },
        }

    async def bans(self, query: Mapping[str, Any]) -> dict[str, Any]:
        return {"items": [{**_person(user), "at": at} for user, at in await asyncio.to_thread(self._store.bans)]}

    async def preview(self, query: Mapping[str, Any]) -> dict[str, Any]:
        item, path = await self.file(query)
        if not _previewable(item):
            raise WebError("这个文件不能在线预览，请下载查看")
        content = await asyncio.to_thread(path.read_bytes)
        return {"url": f"data:{item.mime};base64,{base64.b64encode(content).decode()}"}

    async def file(self, query: Mapping[str, Any]) -> tuple[Attachment, Path]:
        item = await asyncio.to_thread(self._store.attachment, _int(query.get("id")))
        try:
            path = await self._vault.fetch(item) if item else None
        except BucketError as exc:
            raise WebError(f"存储桶出错：{exc}", 502) from exc
        if item is None or path is None:
            raise WebError("文件已经不在了", 404)
        return item, path

    # ---------- 修改 ----------

    async def clear_local(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """删除本地数据；everything 是页面上看到的情况，对不上时不删。"""
        try:
            return {"count": await self._vault.clear_local(everything=body.get("everything") is True)}
        except BucketError as exc:
            raise WebError(str(exc)) from exc

    async def leave(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """处理旧存储桶。"""
        try:
            await self._vault.leave(
                str(body.get("key") or ""), delete=body.get("delete") is True, abandon=body.get("abandon") is True
            )
        except BucketError as exc:
            raise WebError(str(exc)) from exc
        return {}

    async def delete(self, body: Mapping[str, Any]) -> dict[str, Any]:
        count, paths = await settle(self._store.delete, *_ids(body.get("ids")))
        await self._vault.remove(paths)
        if not count:
            raise WebError("这些漂流瓶已经不在了", 404)
        return {"count": count}

    async def release(self, body: Mapping[str, Any]) -> dict[str, Any]:
        count = await asyncio.to_thread(self._store.release, *_ids(body.get("ids")))
        if not count:
            raise WebError("没有可以放回的漂流瓶，它们都还在海里")
        return {"count": count}

    async def dismiss(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """忽略举报。"""
        await asyncio.to_thread(self._store.dismiss, _int(body.get("id")))
        return {}

    async def ban(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """加入或移出黑名单。"""
        user = User(str(body.get("platform") or ""), str(body.get("user_id") or ""), str(body.get("name") or "")[:100])
        if not user.platform or not user.id or user.platform == PANEL:
            raise WebError("这个用户不能加入黑名单")
        await asyncio.to_thread(self._store.ban if body.get("banned") is True else self._store.unban, user)
        return {}

    async def reply(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """以扔瓶子的人的身份回应，只能用在从管理页面扔的瓶子上。"""
        bottle = await asyncio.to_thread(self._store.get, _int(body.get("id")))
        if bottle is None:
            raise WebError("这个漂流瓶已经不在了", 404)
        if bottle.sender.platform != PANEL:
            raise WebError("只能回应从管理页面扔的漂流瓶")
        try:
            sent = await self._courier.reply(bottle, bottle.sender, str(body.get("content") or "").strip())
        except CourierError as exc:
            raise WebError(str(exc)) from exc
        return {"sent": sent}

    async def upload(self, upload: Any) -> dict[str, Any]:
        """暂存一个附件，保存漂流瓶时用返回的 token 引用。"""
        for token, (_, at) in list(self._staged.items()):
            if time.monotonic() - at > STAGED_SECONDS:
                self._discard(token)
        try:
            item = await self._folder.stage(upload, self._limits.file_mb * MB)
        except MediaError as exc:
            raise WebError(str(exc)) from exc
        token = Path(item.path).stem
        self._staged[token] = (item, time.monotonic())
        try:
            await self._check_storage()
        except WebError:
            self._discard(token)
            raise
        return {"token": token, "kind": item.kind, "name": item.name, "size": item.size}

    async def discard(self, body: Mapping[str, Any]) -> dict[str, Any]:
        for token in _list(body.get("tokens")):
            self._discard(str(token))
        return {}

    def _discard(self, token: str) -> None:
        if entry := self._staged.pop(token, None):
            self._folder.discard(entry[0])

    async def _check_storage(self) -> None:
        if limit := self._limits.storage_mb * MB:
            staged = sum(item.size for item, _ in self._staged.values())
            if await asyncio.to_thread(self._store.stored_bytes) + staged > limit:
                raise WebError(FULL)

    async def save(self, body: Mapping[str, Any], username: str) -> dict[str, Any]:
        """新建或修改漂流瓶；body 里有 id 时是修改。"""
        old: Bottle | None = None
        if body.get("id") is not None:
            old = await asyncio.to_thread(self._store.get, _int(body.get("id")))
            if old is None:
                raise WebError("这个漂流瓶已经不在了", 404)
        place = Place("", "") if old else await self._target(str(body.get("scope") or EVERYWHERE))
        stored = await asyncio.to_thread(self._store.stored_bytes)
        # 从这里到取走暂存的附件之间不能有 await，免得重复提交的请求用到同一个附件
        content = str(body.get("content") or "").strip()
        name = " ".join(str(body.get("sender_name") or "").split())[:50] or "匿名"
        poke = body.get("poke") is True
        keep = {_int(x) for x in _list(body.get("keep"))}
        kept = [a for a in old.attachments if a.id in keep] if old else []
        tokens = list(dict.fromkeys(str(x) for x in _list(body.get("uploads"))))
        if any(token not in self._staged for token in tokens):
            raise WebError("上传的附件已经失效，请重新上传")
        added = [self._staged[token][0] for token in tokens]
        if not content and not kept and not added and not (old and old.cleaned):
            raise WebError("漂流瓶不能是空的，请写点内容或添加附件")
        # 上限调小以后，旧瓶子没动过的部分照样能保存
        if len(content) > self._limits.text and not (old and content == old.content):
            raise WebError(f"内容太长了，最多 {self._limits.text} 字，现在有 {len(content)} 字")
        if added and 0 < self._limits.storage_mb * MB < stored + sum(a.size for a in added):
            raise WebError(FULL)
        images = sum(a.kind == "image" for a in [*kept, *added])
        if images > self._limits.images and any(a.kind == "image" for a in added):
            raise WebError(f"图片太多了，每个瓶子最多 {self._limits.images} 张，现在有 {images} 张")
        open_at = _int(body.get("open_at"))
        if old and (old.picked_at or open_at == old.open_at):
            open_at = old.open_at
        elif open_at:
            now = time.time()
            if not now < open_at <= now + LONGEST:
                raise WebError("定时要选一个以后的时间，最多 10 年")

        try:
            for token in tokens:
                self._folder.commit(self._staged.pop(token)[0])
            if old is None:
                user = User(PANEL, username, name)
                bottle_id = await settle(self._store.add, user, place, content, poke, added, open_at=open_at)
                self._vault.changed.set()
                return {"id": bottle_id}
            dropped = await settle(
                self._store.update,
                old.id,
                content=content,
                sender_name=name,
                poke=poke,
                keep=[a.id for a in kept],
                added=added,
                open_at=open_at,
            )
            if dropped is None:
                raise WebError("这个漂流瓶已经不在了", 404)
        except BaseException:
            await asyncio.to_thread(self._folder.remove, [a.path for a in added])
            raise
        await self._vault.remove(dropped)
        return {"id": old.id}

    async def _target(self, scope: str) -> Place:
        if scope == EVERYWHERE:
            return Place(EVERYWHERE, "管理页面")
        for item in (await asyncio.to_thread(self._store.summary))["scopes"]:
            if item["scope"] == scope:
                return Place(scope, item["name"])
        raise WebError("找不到这个群，请刷新后再选")

    # ---------- 输出 ----------

    def _row(self, bottle: Bottle) -> dict[str, Any]:
        picked = None
        if bottle.picker and bottle.picked_place:
            picked = {**_person(bottle.picker), "place": bottle.picked_place.name, "at": bottle.picked_at}
        kinds: dict[str, int] = {}
        for item in bottle.attachments:
            kinds[item.kind] = kinds.get(item.kind, 0) + 1
        return {
            "id": bottle.id,
            "preview": bottle.content[:200],
            "kinds": kinds,
            "open_at": bottle.open_at,
            "sealed": bottle.sealed,
            "sea_at": bottle.sea_at,
            "cleaned": bottle.cleaned,
            "reply_count": len(bottle.replies),
            "report_count": len(bottle.reports),
            "thrown": {**_person(bottle.sender), "place": bottle.place.name, "at": bottle.thrown_at},
            "picked": picked,
        }

    def _file(self, item: Attachment) -> dict[str, Any]:
        return {
            "id": item.id,
            "kind": item.kind,
            "name": item.name,
            "size": item.size,
            "type": item.mime.partition("/")[0],
            "missing": self._vault.lost(item),
            "previewable": _previewable(item),
        }


def _previewable(item: Attachment) -> bool:
    return item.mime in PREVIEW_TYPES and item.size <= PREVIEW_LIMIT


def _person(user: Any) -> dict[str, str]:
    return {"name": user.name, "user_id": user.id, "platform": user.platform}


def _note(note: Note) -> dict[str, Any]:
    return {**_person(note.author), "content": note.content, "at": note.at}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _ids(value: Any) -> list[int]:
    ids = [_int(x) for x in _list(value)][:500]
    if not ids:
        raise WebError("请先选择漂流瓶")
    return ids


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
