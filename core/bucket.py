"""第三方对象存储：S3 兼容的服务和 Azure Blob。签名自己算，不用装额外的依赖。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import SplitResult, quote, urlsplit

import aiohttp
from yarl import URL

from .store import settle

TIMEOUT = aiohttp.ClientTimeout(total=1800, sock_connect=20, sock_read=120)
TIDY_SECONDS = 5  # 停用时也要等试探用的小文件删完，不能等太久
EMPTY = hashlib.sha256(b"").hexdigest()
# 从接口地址里认出地域；认不出时用 us-east-1，多数自建服务都接受
REGIONS = (
    r"oss-([a-z0-9-]+?)(?:-internal)?\.aliyuncs\.com",
    r"cos\.([a-z0-9-]+)\.(?:myqcloud|tencentcos)\.",
    r"obs\.([a-z0-9-]+)\.myhuaweicloud\.",
    r"tos-s3-([a-z0-9-]+)\.",
    r"s3\.([a-z]+)\.(?:bcebos\.com|(?:io\.|perf\.)?cloud\.ovh\.)",
    r"objectstorage\.([a-z0-9-]+)\.oraclecloud\.com",
    r"sos-([a-z0-9-]+)\.exo\.io",
    # AWS、Backblaze B2、Wasabi、Scaleway、IBM、七牛等：s3.<地域>.<域名>
    r"(?:^|\.)s3[.-](?:dualstack\.)?([a-z]+-[a-z0-9-]+)\.[a-z0-9-]+\.[a-z]",
)
AUTO_REGION = ("r2.cloudflarestorage.com", "storage.googleapis.com", "storage.tigris.dev", "t3.storage.dev")
# 只能把桶名放在路径里的服务
PATH_ONLY = (".oraclecloud.com", ".supabase.co", ".contabostorage.com")
AZURE = (".blob.core.windows.net", ".blob.core.chinacloudapi.cn", ".blob.core.usgovcloudapi.net")
HINTS = {
    "SignatureDoesNotMatch": "签名不对，请检查 Secret Key 和地域",
    "InvalidAccessKeyId": "Access Key 不存在",
    "AccessDenied": "没有权限，请检查密钥能不能读、写、删除和列出桶里的文件",
    "NoSuchBucket": "找不到这个桶，请检查桶名和接口地址",
    "AuthenticationFailed": "账户名或密钥不对",
    "AuthorizationFailure": "没有权限，请检查密钥和存储账户的网络限制",
    "ContainerNotFound": "找不到这个容器，请检查桶名",
}
DONE = (200, 201, 202, 204)
MISSING_BUCKET = ("NoSuchBucket", "ContainerNotFound")
MISSING_CODE = re.compile(r"NoSuch|NotFound")  # 没有这个文件时的错误代码，各家写法不同


class BucketError(Exception):
    """存储桶不能用的原因，会显示在日志和管理页面里"""


@dataclass(frozen=True)
class BucketSettings:
    endpoint: str
    bucket: str
    access_key: str
    secret_key: str
    region: str = ""
    prefix: str = ""
    addressing: str = "自动"

    @classmethod
    def read(cls, config: Mapping[str, object]) -> BucketSettings:
        values = {key: str(config.get(key) or "").strip() for key in cls.__dataclass_fields__}
        endpoint = values["endpoint"].rstrip("/")
        values["endpoint"] = endpoint if "://" in endpoint or not endpoint else f"https://{endpoint}"
        prefix = values["prefix"].strip("/")
        values["prefix"] = f"{prefix}/" if prefix else ""
        return cls(**values)

    @property
    def key(self) -> str:
        """用来分清附件在哪个桶的哪个目录；换了密钥仍是同一个。"""
        return "b" + hashlib.sha256(f"{self.endpoint}\n{self.bucket}\n{self.prefix}".encode()).hexdigest()[:16]

    @property
    def label(self) -> str:
        """显示在页面和日志里的名字。"""
        return f"{self.bucket}（{urlsplit(self.endpoint).hostname}）"

    def problem(self) -> str:
        """缺了什么或哪里写错了；没问题时为空。"""
        names = {"endpoint": "接口地址", "bucket": "桶名", "access_key": "Access Key", "secret_key": "Secret Key"}
        if missing := [name for key, name in names.items() if not getattr(self, key)]:
            return f"还没有填{'、'.join(missing)}"
        try:
            parts = urlsplit(self.endpoint)
            valid = parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
        except ValueError:
            valid = False
        return "" if valid else "接口地址的格式不对"


class Bucket:
    def __init__(self, settings: BucketSettings) -> None:
        self._settings = settings
        self._session: aiohttp.ClientSession | None = None
        self._probing = asyncio.Lock()
        parts = urlsplit(settings.endpoint)
        host = parts.hostname or ""
        self._region = settings.region or _region(host)
        self._base = settings.endpoint
        self._path = f"/{settings.bucket}"
        automatic = settings.addressing not in ("桶名在域名里", "桶名在路径里")
        inside = settings.addressing == "桶名在域名里" or (automatic and not _needs_path(settings, host, parts))
        if inside:
            self._path = ""
            if not host.startswith(f"{settings.bucket}."):  # 有的控制台给的地址已经带了桶名
                self._base = f"{parts.scheme}://{settings.bucket}.{parts.netloc}{parts.path}"

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    async def put(self, name: str, path: Path, mime: str = "application/octet-stream") -> None:
        digest = await settle(digest_of, path)
        with path.open("rb") as content:
            headers = {"Content-Type": mime, "Content-Length": str(path.stat().st_size)}
            async with self._request("PUT", name, digest, headers, content) as response:
                await _check(response)

    async def get(self, name: str, target: Path) -> bool:
        """下载到 target，桶里没有这个文件时返回 False。"""
        async with self._request("GET", name) as response:
            if await self._missing(response, name):
                return False
            await _check(response)
            with target.open("wb") as output:
                async for chunk in response.content.iter_chunked(1 << 20):
                    await asyncio.to_thread(output.write, chunk)
        return True

    async def has(self, name: str, size: int) -> bool | None:
        """桶里有没有这个文件，大小也要对得上；看不出来时返回 None。"""
        async with self._request("HEAD", name) as response:
            if response.status != 404:
                await _check(response)
                return None if response.content_length is None else response.content_length == size
        async with self._request("GET", name) as response:  # HEAD 没有错误代码，确认一下不是反向代理回的 404
            if await self._missing(response, name):
                return False
            await _check(response)
        return None

    async def matches(self, name: str, path: Path) -> bool | None:
        """桶里的文件和本地的是不是一样；只看服务器给的校验值，看不出来时返回 None。"""
        async with self._request("HEAD", name) as response:
            if response.status == 404:
                return False
            await _check(response)
            if response.content_length not in (None, path.stat().st_size):  # 有的服务不给大小
                return False
            tag = response.headers.get("ETag", "").strip('"').lower()
            stated = response.headers.get("Content-MD5", "")
        digest = await settle(digest_of, path, "md5")
        # 开了加密或分段的 ETag 不是 MD5，对不上不代表文件不一样
        if tag == digest or stated == base64.b64encode(bytes.fromhex(digest)).decode():
            return True
        return None

    async def verify(self, name: str, path: Path) -> bool:
        """核对桶里的文件和本地的完全一样，服务器不给校验值时读回来逐字节算。"""
        same = await self.matches(name, path)
        if same is not None:
            return same
        content = hashlib.sha256()
        async with self._request("GET", name) as response:
            await _check(response)
            async for chunk in response.content.iter_chunked(1 << 20):
                await asyncio.to_thread(content.update, chunk)
        return content.hexdigest() == await settle(digest_of, path)

    async def delete(self, name: str) -> None:
        async with self._request("DELETE", name) as response:
            if not await self._missing(response, name):
                await _check(response)

    async def _missing(self, response: aiohttp.ClientResponse, name: str) -> bool:
        """桶还在，只是没有这个文件。"""
        if response.status != 404:
            return False
        code = await _code(response)
        if code in MISSING_BUCKET:
            return False
        if MISSING_CODE.search(code):
            return True
        # 没有错误代码或不认识，可能是反向代理临时返回的，也可能服务商就是这样；自己传的能读回来、它还是 404，才算没有
        async with self._probing:
            if not await self._works():
                return False
        async with self._request("GET", name) as again:
            return again.status == 404

    async def _works(self) -> bool:
        """放一个小文件，看能不能读回来。名字固定，万一没删掉，下次会接着删。"""
        probe, body = "probe-404", uuid.uuid4().hex.encode()
        headers = {"Content-Type": "text/plain", "Content-Length": str(len(body))}
        try:
            async with self._request("PUT", probe, hashlib.sha256(body).hexdigest(), headers, body) as answer:
                if answer.status not in DONE:
                    return False
            async with self._request("GET", probe) as answer:
                return answer.status == 200 and await answer.read() == body
        finally:
            with contextlib.suppress(aiohttp.ClientError, TimeoutError):
                async with asyncio.timeout(TIDY_SECONDS), self._request("DELETE", probe):
                    pass

    def _request(self, method: str, name: str, digest: str = EMPTY, headers: Mapping[str, str] = {}, data=None):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=TIMEOUT,
                auto_decompress=False,
                trust_env=True,
                skip_auto_headers=["Content-Type"],  # 自动补的不在签名里，Azure 会拒绝
            )
        url = f"{self._base}{self._path}/{quote(self._settings.prefix + name, safe='/~')}"
        signed = self._sign(method, url, headers, digest)
        return self._session.request(
            method,
            URL(url, encoded=True),
            # 不要压缩，免得有的服务把文本附件压缩后再返回
            headers={"Accept-Encoding": "identity", **headers, **signed},
            data=data,
            allow_redirects=False,
        )

    def _sign(self, method: str, url: str, headers: Mapping[str, str], digest: str) -> dict[str, str]:
        return sign(
            method,
            url,
            {},
            digest,
            region=self._region,
            access_key=self._settings.access_key,
            secret_key=self._settings.secret_key,
            now=datetime.now(UTC),
        )


class AzureBucket(Bucket):
    """Azure Blob：桶名是容器名，Access Key 是存储账户名，Secret Key 是账户密钥。"""

    def _sign(self, method: str, url: str, headers: Mapping[str, str], digest: str) -> dict[str, str]:
        account = self._settings.access_key
        extra = {"x-ms-date": format_datetime(datetime.now(UTC), usegmt=True), "x-ms-version": "2021-12-02"}
        if method == "PUT":
            extra["x-ms-blob-type"] = "BlockBlob"
        length = headers.get("Content-Length", "")
        lines = [method, "", "", "" if length == "0" else length, "", headers.get("Content-Type", ""), *[""] * 6]
        lines += [f"{key}:{extra[key]}" for key in sorted(extra)]
        text = "\n".join([*lines, f"/{account}{urlsplit(url).path}"])
        try:
            key = base64.b64decode(self._settings.secret_key, validate=True)
        except ValueError as exc:
            raise BucketError("Azure 的账户密钥格式不对，请完整复制") from exc
        signature = base64.b64encode(hmac.digest(key, text.encode(), "sha256")).decode()
        return {**extra, "Authorization": f"SharedKey {account}:{signature}"}


def connect(settings: BucketSettings) -> Bucket:
    if (urlsplit(settings.endpoint).hostname or "").endswith(AZURE):
        return AzureBucket(replace(settings, addressing="桶名在路径里"))
    return Bucket(settings)


def sign(
    method: str,
    url: str,
    headers: Mapping[str, str],
    digest: str,
    *,
    region: str,
    access_key: str,
    secret_key: str,
    now: datetime,
) -> dict[str, str]:
    """AWS Signature V4。url 必须已经转义好并且不带查询参数，返回要发送的请求头。"""
    parts = urlsplit(url)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    default_port = {"http": 80, "https": 443}[parts.scheme]
    host = parts.netloc if parts.port not in (None, default_port) else parts.netloc.removesuffix(f":{default_port}")
    sent = {**headers, "Host": host, "x-amz-content-sha256": digest, "x-amz-date": stamp}
    lowered = {key.lower(): " ".join(value.split()) for key, value in sent.items()}
    names = ";".join(sorted(lowered))
    lines = "".join(f"{key}:{lowered[key]}\n" for key in sorted(lowered))
    request = "\n".join([method, parts.path or "/", "", lines, names, digest])
    scope = f"{stamp[:8]}/{region}/s3/aws4_request"
    text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(request.encode()).hexdigest()])
    key = f"AWS4{secret_key}".encode()
    for part in scope.split("/"):
        key = hmac.digest(key, part.encode(), "sha256")
    signature = hmac.digest(key, text.encode(), "sha256").hex()
    credential = f"Credential={access_key}/{scope},SignedHeaders={names},Signature={signature}"
    return {**sent, "Authorization": f"AWS4-HMAC-SHA256 {credential}"}


def _region(host: str) -> str:
    for pattern in REGIONS:
        if match := re.search(pattern, host):
            return match[1]
    return "auto" if host.endswith(AUTO_REGION) else "us-east-1"


def _needs_path(settings: BucketSettings, host: str, parts: SplitResult) -> bool:
    """桶名要不要放在路径里：自建服务一般没有配置泛域名，带点的桶名也过不了证书检查。"""
    if host.endswith(PATH_ONLY) or parts.path or "." in settings.bucket:
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return "." not in host or parts.port not in (None, 80, 443)


def digest_of(path: Path, kind: str = "sha256") -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, lambda: hashlib.new(kind, usedforsecurity=False)).hexdigest()


async def _code(response: aiohttp.ClientResponse, tag: str = "Code") -> str:
    text = (await response.read())[:4096].decode(errors="replace")
    match = re.search(rf"<{tag}>([^<]+)</{tag}>", text)
    return match[1] if match else ""


async def _check(response: aiohttp.ClientResponse) -> None:
    if response.status in DONE:
        return
    region = response.headers.get("x-amz-bucket-region") or await _code(response, "Region")
    if region and response.status in (301, 307, 400):
        raise BucketError(f"地域不对，请在配置里把地域填成 {region}")
    if 300 <= response.status < 400:
        raise BucketError("接口地址或地域不对，服务器要求换一个地址")
    code = await _code(response)
    if response.status == 403 and not code:  # HEAD 没有内容；密钥不能列出文件时，没有的文件 AWS 也回 403
        code = "AccessDenied"
    raise BucketError(HINTS.get(code) or f"服务器返回 {response.status} {code}".strip())
