"""管理页面用的接口。"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .media import MB, MediaFolder
from .store import SORTS, Attachment, Bottle, BottleStore

PAGE_SIZE = 20
PREVIEW_LIMIT = 20 * MB
PREVIEW_TYPES = {
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/avif",
    "video/mp4", "video/webm",
    "audio/mpeg", "audio/wav", "audio/x-wav", "audio/ogg", "audio/mp4", "audio/aac", "audio/flac",
}  # fmt: skip


class WebError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class WebApi:
    def __init__(self, store: BottleStore, folder: MediaFolder, *, isolated: bool) -> None:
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
        }

    async def bottle(self, query: Mapping[str, Any]) -> dict[str, Any]:
        bottle = await asyncio.to_thread(self._store.get, _int(query.get("id")))
        if bottle is None:
            raise WebError("这个漂流瓶已经不在了", 404)
        return {
            **self._row(bottle),
            "content": bottle.content,
            "poke": bottle.poke,
            "attachments": [self._file(a) for a in bottle.attachments],
        }

    async def preview(self, query: Mapping[str, Any]) -> dict[str, Any]:
        item, path = await self.file(query)
        if not _previewable(item):
            raise WebError("这个文件不能在线预览，请下载查看")
        content = await asyncio.to_thread(path.read_bytes)
        return {"url": f"data:{item.mime};base64,{base64.b64encode(content).decode()}"}

    async def file(self, query: Mapping[str, Any]) -> tuple[Attachment, Path]:
        item = await asyncio.to_thread(self._store.attachment, _int(query.get("id")))
        if item is None or not self._folder.path(item).is_file():
            raise WebError("文件已经不在了", 404)
        return item, self._folder.path(item)

    async def delete(self, body: Any) -> dict[str, Any]:
        bottle_id = _int(body.get("id") if isinstance(body, dict) else None)
        paths = await asyncio.to_thread(self._store.delete, bottle_id)
        if paths is None:
            raise WebError("这个漂流瓶已经不在了", 404)
        await asyncio.to_thread(self._folder.remove, paths)
        return {"deleted": bottle_id}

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
            "missing": not self._folder.path(item).is_file(),
            "previewable": _previewable(item),
        }


def _previewable(item: Attachment) -> bool:
    return item.mime in PREVIEW_TYPES and item.size <= PREVIEW_LIMIT


def _person(user: Any) -> dict[str, str]:
    return {"name": user.name, "user_id": user.id, "platform": user.platform}


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
