"""收集消息里的图片和文件，保存到插件数据目录。"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import re
import shutil
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

import aiohttp
from PIL import Image as PILImage

import astrbot.api.message_components as Comp
from astrbot.api import logger

from .store import Attachment

MB = 1024 * 1024
KINDS: tuple[tuple[type, str], ...] = (
    (Comp.Image, "image"),
    (Comp.Video, "video"),
    (Comp.Record, "record"),
    (Comp.File, "file"),
)
DEFAULT_NAMES = {"image": "图片", "video": "视频.mp4", "record": "语音.amr", "file": "文件"}
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=900, sock_connect=20, sock_read=60)


class MediaError(Exception):
    """能直接告诉群友的失败原因。"""


def kind_of(component: Any) -> str | None:
    return next((kind for cls, kind in KINDS if isinstance(component, cls)), None)


def plain_text(components: list[Any]) -> str:
    return "".join(c.text for c in components if isinstance(c, Comp.Plain) and c.text).strip()


# ---------- 收集 ----------


async def collect(event: Any) -> tuple[list[Any], str]:
    """返回 (随消息发送和被引用的媒体, 被引用的文字)。"""
    messages = event.get_messages()
    found = [c for c in messages if kind_of(c)]
    reply = next((c for c in messages if isinstance(c, Comp.Reply)), None)
    if reply is None:
        return found, ""
    chain = list(reply.chain or [])
    if not any(kind_of(c) or isinstance(c, Comp.Plain) for c in chain) and event.get_platform_name() == "aiocqhttp":
        # 适配器取不到文件链接时会丢掉文件段，这里直接问协议端
        chain = await _quoted_from_onebot(event, reply.id)
    return found + [c for c in chain if kind_of(c)], plain_text(chain)


async def _quoted_from_onebot(event: Any, message_id: Any) -> list[Any]:
    self_id = str(event.get_self_id())
    routing = {"self_id": int(self_id)} if self_id.isdigit() else {}

    async def call(action: str, **params: Any) -> dict[str, Any]:
        result = await event.bot.call_action(action, **params, **routing)
        return result if isinstance(result, dict) else {}

    try:
        segments = (await call("get_msg", message_id=int(message_id))).get("message")
    except Exception as exc:
        logger.warning(f"[漂流瓶] 读取被引用的消息失败：{exc}")
        raise MediaError("读取不到被引用的消息，请重新发送后再引用") from exc
    components: list[Any] = []
    for segment in segments if isinstance(segments, list) else []:
        data = segment.get("data") or {}
        url = str(data.get("url") or "")
        match segment.get("type"):
            case "text":
                components.append(Comp.Plain(str(data.get("text") or "")))
            case "image":
                components.append(Comp.Image(file=str(data.get("file") or ""), url=url))
            case "video":
                components.append(Comp.Video(file=str(data.get("file") or ""), url=url))
            case "record":
                components.append(Comp.Record(file=str(data.get("file") or ""), url=url))
            case "file":
                if not url.startswith("http"):
                    group_id = str(event.get_group_id() or "")
                    file_id = data.get("file_id")
                    try:
                        if group_id:
                            result = await call("get_group_file_url", group_id=int(group_id), file_id=file_id)
                        else:
                            result = await call("get_private_file_url", file_id=file_id)
                    except Exception as exc:
                        logger.warning(f"[漂流瓶] 获取被引用文件的下载链接失败：{exc}")
                        result = {}
                    url = str(result.get("url") or "")
                if not url:
                    raise MediaError("拿不到被引用文件的下载链接，文件可能已过期，请重新发送后再引用")
                components.append(Comp.File(name=str(data.get("name") or data.get("file") or ""), url=url))
    return components


# ---------- 保存 ----------


class MediaFolder:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        for leftover in root.glob("*.part"):  # 上次下载到一半就退出留下的
            leftover.unlink(missing_ok=True)

    def path(self, attachment: Attachment) -> Path:
        return self.root / attachment.path

    def remove(self, paths: list[str]) -> None:
        for name in paths:
            try:
                (self.root / name).unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(f"[漂流瓶] 删除附件 {name} 失败：{exc}")

    async def save(self, event: Any, component: Any, limit: int) -> Attachment:
        """把一个媒体组件保存成本地文件，超过 limit 字节时拒绝。"""
        kind = kind_of(component) or "file"
        part = self.root / f"{uuid.uuid4().hex}.part"
        try:
            await _fetch(event, component, kind, part, limit)
            return self.commit(await _describe(part, kind, _display_name(component, kind)))
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    async def stage(self, upload: Any, limit: int) -> Attachment:
        """暂存管理页面上传的文件，调用 commit 后才算正式保存；没保存的重启后自动清理。"""
        part = self.root / f"{uuid.uuid4().hex}.part"
        try:
            size = 0
            with part.open("wb") as output:
                while chunk := await upload.read(MB):
                    size += len(chunk)
                    if size > limit:
                        raise _too_large(limit)
                    await asyncio.to_thread(output.write, chunk)
            name = _clean_name(upload.filename or "") or DEFAULT_NAMES["file"]
            kind = (mimetypes.guess_type(name)[0] or "").partition("/")[0]
            if kind == "image":
                try:
                    return await _describe(part, "image", name)
                except MediaError:  # SVG 之类发不了图片消息的，按普通文件处理
                    kind = "file"
            return await _describe(part, "video" if kind == "video" else "file", name)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    def commit(self, staged: Attachment) -> Attachment:
        (self.root / staged.path).with_suffix(".part").rename(self.root / staged.path)
        return staged

    def discard(self, staged: Attachment) -> None:
        (self.root / staged.path).with_suffix(".part").unlink(missing_ok=True)


async def _describe(part: Path, kind: str, name: str) -> Attachment:
    size = part.stat().st_size
    if not size:
        raise MediaError("文件是空的")
    if kind == "image":
        suffix = await asyncio.to_thread(_image_suffix, part)
        name = f"{Path(name).stem or '图片'}{suffix}"
    else:
        suffix = Path(name).suffix.lower()
        suffix = suffix if re.fullmatch(r"\.(?!part$)[a-z0-9]{1,10}", suffix) else ""
    mime = mimetypes.guess_type(f"x{suffix}")[0] or "application/octet-stream"
    return Attachment(kind, name, part.with_suffix(suffix).name, mime, size)


def _display_name(component: Any, kind: str) -> str:
    if kind == "file":
        raw = component.name or ""
    else:
        raw = component.file or ""
        if "://" in raw or raw.startswith("data:"):
            raw = ""
    return _clean_name(raw) or DEFAULT_NAMES[kind]


def _clean_name(raw: str) -> str:
    name = re.split(r"[\\/]", raw)[-1]
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "", name).strip(" .")
    path = Path(name)
    return f"{path.stem[:100]}{path.suffix[:20]}" if name else ""


def _image_suffix(path: Path) -> str:
    try:
        with PILImage.open(path) as image:
            image_format = (image.format or "").lower()
    except Exception as exc:
        raise MediaError("图片打不开，可能已过期，请重新发送") from exc
    return {"jpeg": ".jpg", "mpo": ".jpg", "tiff": ".tif"}.get(image_format, f".{image_format or 'png'}")


def _too_large(limit: int) -> MediaError:
    return MediaError(f"文件太大了，单个文件最大 {limit / MB:g} MB")


def _local(source: str) -> Path | None:
    if source.startswith("file://"):
        source = url2pathname(urlparse(source).path)
    try:
        path = Path(source)
        # 只认绝对路径：QQ 的 file 字段是裸文件名，不能当成当前目录下的文件
        return path if path.is_absolute() and path.is_file() else None
    except (OSError, ValueError):
        return None


async def _fetch(event: Any, component: Any, kind: str, dest: Path, limit: int) -> None:
    file_field = component.file_ if kind == "file" else component.file
    sources = [str(s) for s in (component.url, file_field, getattr(component, "path", None)) if s]
    for source in sources:
        if source.startswith(("base64://", "data:")):
            encoded = source.removeprefix("base64://") if source.startswith("base64://") else source.partition(",")[2]
            if len(encoded) * 3 // 4 > limit + 2:
                raise _too_large(limit)
            await asyncio.to_thread(lambda data=encoded: dest.write_bytes(base64.b64decode(data)))
            return
        if path := _local(source):
            await _copy(path, dest, limit)
            return
    if url := next((s for s in sources if s.startswith(("http://", "https://"))), None):
        try:
            await _download(url, dest, limit)
            return
        except aiohttp.ClientSSLError as exc:
            logger.debug(f"[漂流瓶] 证书校验没通过，改用 AstrBot 自带的下载：{exc}")
        except (TimeoutError, aiohttp.ClientError) as exc:
            logger.warning(f"[漂流瓶] 下载失败：{type(exc).__name__}")
            raise MediaError("下载失败，请稍后再试") from exc
    try:
        fetched = await (component.get_file() if kind == "file" else component.convert_to_file_path())
    except Exception as exc:
        logger.warning(f"[漂流瓶] 获取{DEFAULT_NAMES[kind]}失败：{type(exc).__name__}")
        raise MediaError("下载失败，请重新发送后再试") from exc
    path = Path(fetched) if fetched else None
    if path is None or not path.is_file():
        raise MediaError("下载失败，请重新发送后再试")
    if url:
        event.track_temporary_local_file(str(path))  # AstrBot 下载的临时文件，用完由它清理
    await _copy(path, dest, limit)


async def _copy(source: Path, dest: Path, limit: int) -> None:
    if source.stat().st_size > limit:
        raise _too_large(limit)
    await asyncio.to_thread(shutil.copyfile, source, dest)


async def _download(url: str, dest: Path, limit: int) -> None:
    async with (
        aiohttp.ClientSession(timeout=DOWNLOAD_TIMEOUT, trust_env=True) as session,
        session.get(url) as response,
    ):
        if response.status != 200:
            logger.warning(f"[漂流瓶] 下载失败：HTTP {response.status}")
            raise MediaError("下载失败，文件可能已过期，请重新发送后再试")
        if (response.content_length or 0) > limit:
            raise _too_large(limit)
        size = 0
        with dest.open("wb") as output:
            async for chunk in response.content.iter_chunked(256 * 1024):
                size += len(chunk)
                if size > limit:  # 没报长度或报错长度时边下边查
                    raise _too_large(limit)
                await asyncio.to_thread(output.write, chunk)
