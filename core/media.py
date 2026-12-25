"""收集消息里的图片和文件，保存到插件数据目录。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import mimetypes
import os
import re
import shutil
import time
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
FACE = "[表情]"
ABANDONED_SECONDS = 86400
KINDS: tuple[tuple[type, str], ...] = (
    (Comp.Image, "image"),
    (Comp.Video, "video"),
    (Comp.Record, "record"),
    (Comp.File, "file"),
)
DEFAULT_NAMES = {"image": "图片", "video": "视频.mp4", "record": "语音.amr", "file": "文件"}
# 系统自带的类型表各不相同，少了的在这里补上
TYPES = mimetypes.MimeTypes()
for _suffix, _type in {
    ".webp": "image/webp", ".avif": "image/avif", ".heic": "image/heic",
    ".mkv": "video/x-matroska", ".flv": "video/x-flv", ".m4v": "video/mp4",
    ".flac": "audio/flac", ".ogg": "audio/ogg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".amr": "audio/amr",
}.items():  # fmt: skip
    TYPES.add_type(_type, _suffix)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=900, sock_connect=20, sock_read=60)


class MediaError(Exception):
    """能直接告诉群友的失败原因。"""


def kind_of(component: Any) -> str | None:
    return next((kind for cls, kind in KINDS if isinstance(component, cls)), None)


def words(component: Any) -> str:
    """文字和表情在瓶子里的写法；QQ 自带的表情只有编号，没法原样带过去。"""
    if isinstance(component, Comp.Face):
        return FACE
    return component.text or "" if isinstance(component, Comp.Plain) else ""


def plain_text(components: list[Any]) -> str:
    return "".join(map(words, components)).strip()


# ---------- 收集 ----------


async def collect(event: Any, *, transcribed: bool = False) -> tuple[list[Any], str]:
    """返回 (随消息发送和被引用的媒体, 被引用的文字)。transcribed 表示 AstrBot 会把语音换成转写的文字。"""
    messages = event.get_messages()
    found = [c for c in messages if kind_of(c)]
    reply = next((c for c in messages if isinstance(c, Comp.Reply)), None)
    if reply is None:
        return found, ""
    chain = list(reply.chain or [])
    if event.get_platform_name() == "aiocqhttp" and not any(map(kind_of, chain)):
        if not any(map(words, chain)):  # 适配器取不到文件链接时会丢掉文件段，这里直接问协议端
            chain = await _quoted_from_onebot(event, reply.id)
        elif transcribed:
            with contextlib.suppress(MediaError):  # 读不到就用现有的文字
                original = await _quoted_from_onebot(event, reply.id)
                chain = original if any(map(kind_of, original)) else chain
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
            case "face":
                components.append(Comp.Face(id=int(data.get("id") or 0)))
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


def drop(part: Path) -> None:
    """删掉临时文件；被取消时线程可能还开着它，Windows 上删不掉，留到下次启动再清理，不能盖掉取消。"""
    with contextlib.suppress(OSError):
        part.unlink(missing_ok=True)


class MediaFolder:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        for leftover in root.glob("*.part"):  # 上次下载到一半就退出留下的
            drop(leftover)

    def path(self, attachment: Attachment) -> Path:
        return self._inside(attachment.path)

    def _inside(self, name: str) -> Path:
        """文件名可能来自存储桶里的数据，能写桶的人不能借此读写附件目录以外的文件。"""
        if not re.fullmatch(r"[\w-][\w.-]*", name):
            raise OSError("附件的文件名不对")
        return self.root / name

    def remove(self, paths: list[str]) -> None:
        for name in paths:
            try:
                self._inside(name).unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(f"[漂流瓶] 删除附件 {name} 失败：{exc}")

    def abandoned(self) -> list[str]:
        """放了一天以上的附件文件名，数据库里没有记录的就是以前没删掉的。"""
        before = time.time() - ABANDONED_SECONDS
        return [
            path.name
            for path in self.root.iterdir()
            if re.fullmatch(r"[0-9a-f]{32}(\.(?!part$)[a-z0-9]+)?", path.name) and path.stat().st_mtime < before
        ]

    async def save(self, event: Any, component: Any, limit: int) -> Attachment:
        """把一个媒体组件保存成本地文件，超过 limit 字节时拒绝。"""
        kind = kind_of(component) or "file"
        part = self.root / f"{uuid.uuid4().hex}.part"
        try:
            await _fetch(event, component, kind, part, limit)
            return self.commit(await _describe(part, kind, _display_name(component, kind)))
        except BaseException:
            drop(part)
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
            kind = (TYPES.guess_type(name)[0] or "").partition("/")[0]
            if kind == "image":
                try:
                    return await _describe(part, "image", name)
                except MediaError:  # SVG 之类发不了图片消息的，按普通文件处理
                    kind = "file"
            return await _describe(part, "video" if kind == "video" else "file", name)
        except BaseException:
            drop(part)
            raise

    def commit(self, staged: Attachment) -> Attachment:
        path = self.root / staged.path
        path.with_suffix(".part").rename(path)
        os.utime(path)  # 可能暂存了很久，别被当成没人要的文件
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
    mime = TYPES.guess_type(f"x{suffix}")[0] or "application/octet-stream"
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
    # QQ 视频和语音的 file 字段是发送者起的文件名，写成服务器上的路径时不能照着去读
    if kind in ("video", "record") and event.get_platform_name() == "aiocqhttp":
        embedded = str(file_field or "").startswith(("http://", "https://", "base64://", "data:"))
        file_field = file_field if embedded else None
    sources = [str(s) for s in (component.url, file_field, getattr(component, "path", None)) if s]
    if not sources:
        raise MediaError("拿不到文件，请重新发送后再试")
    if path := _local(str(getattr(component, "path", None) or "")):  # AstrBot 或协议端已经准备好的文件
        await _copy(path, dest, limit)
        return
    url = next((s for s in sources if s.startswith(("http://", "https://"))), None)
    for source in [] if url else sources:
        if source.startswith(("base64://", "data:")):
            encoded = source.removeprefix("base64://") if source.startswith("base64://") else source.partition(",")[2]
            if len(encoded) * 3 // 4 > limit + 2:
                raise _too_large(limit)
            await asyncio.to_thread(lambda data=encoded: dest.write_bytes(base64.b64decode(data)))
            return
        if path := _local(source):
            await _copy(path, dest, limit)
            return
    if not url:
        raise MediaError("下载失败，请重新发送后再试")
    try:
        await _download(url, dest, limit, _slack_token(event, url))
        return
    except aiohttp.ClientSSLError as exc:
        logger.debug(f"[漂流瓶] 证书校验没通过，改用 AstrBot 自带的下载：{exc}")
    except (TimeoutError, aiohttp.ClientError) as exc:
        logger.warning(f"[漂流瓶] 下载失败：{type(exc).__name__}")
        raise MediaError("下载失败，请稍后再试") from exc
    try:
        if kind == "file":
            fetched = await Comp.File(name="", url=url).get_file()
        else:
            fetched = await type(component)(file=url, url=url).convert_to_file_path()
    except Exception as exc:
        logger.warning(f"[漂流瓶] 获取{DEFAULT_NAMES[kind]}失败：{type(exc).__name__}")
        raise MediaError("下载失败，请重新发送后再试") from exc
    path = Path(fetched) if fetched else None
    if path is None or not path.is_file():
        raise MediaError("下载失败，请重新发送后再试")
    event.track_temporary_local_file(str(path))  # AstrBot 下载的临时文件，用完由它清理
    await _copy(path, dest, limit)


async def _copy(source: Path, dest: Path, limit: int) -> None:
    if source.stat().st_size > limit:
        raise _too_large(limit)
    await asyncio.to_thread(shutil.copyfile, source, dest)


def _slack_token(event: Any, url: str) -> str:
    """Slack 的文件要带令牌才能下载，适配器没有处理；令牌只发给 Slack 自己的域名"""
    if event.get_platform_name() != "slack" or not (urlparse(url).hostname or "").endswith(".slack.com"):
        return ""
    return str(getattr(getattr(event, "web_client", None), "token", None) or "")


async def _download(url: str, dest: Path, limit: int, token: str = "") -> None:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with (
        aiohttp.ClientSession(timeout=DOWNLOAD_TIMEOUT, trust_env=True) as session,
        session.get(url, headers=headers) as response,
    ):
        if response.status != 200:
            logger.warning(f"[漂流瓶] 下载失败：HTTP {response.status}")
            raise MediaError("下载失败，文件可能已过期，请重新发送后再试")
        if token and response.history and response.content_type == "text/html":
            raise MediaError("Slack 不让下载这个文件，请管理员给应用加上 files:read 权限")
        if (response.content_length or 0) > limit:
            raise _too_large(limit)
        size = 0
        with dest.open("wb") as output:
            async for chunk in response.content.iter_chunked(256 * 1024):
                size += len(chunk)
                if size > limit:  # 没报长度或报错长度时边下边查
                    raise _too_large(limit)
                await asyncio.to_thread(output.write, chunk)
