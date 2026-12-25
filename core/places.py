"""记住漂流瓶的数据现在存在哪、以前用过哪些存储桶。

换桶以后配置里只剩新桶，旧桶的连接信息要自己留着，才能继续读取和移走里面的附件。
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from .bucket import BucketSettings

LOCAL = ""  # 存在本地
MAX_DIGESTS = 20


class Places:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self.home = LOCAL  # 瓶子的数据现在存在哪：LOCAL 或存储桶的 key
        self.buckets: dict[str, BucketSettings] = {}  # 用过的存储桶，包括现在用的
        self.purging: set[str] = set()  # 管理员要求删掉文件的旧桶
        self.digests: list[str] = []  # 桶里的瓶子数据的校验值，正在上传时有新的和旧的；用来认出换了地址的桶
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            self.home = data["home"]
            self.buckets = {key: BucketSettings(**value) for key, value in data["buckets"].items()}
            self.purging = set(data["purging"])
            self.digests = data.get("digests", [])

    def add(self, settings: BucketSettings) -> None:
        """记下一个桶，已经有的更新密钥。"""
        if self.buckets.get(settings.key) != settings:
            with self._change() as new:
                new.buckets[settings.key] = settings

    def record(self, *digests: str) -> None:
        """最后一个是确认过的，前面的是传了但没收到结果的。"""
        kept = list(dict.fromkeys(digests))
        kept = [*kept[:MAX_DIGESTS], *kept[MAX_DIGESTS:][-1:]]
        if kept != self.digests:
            with self._change() as new:
                new.digests = kept

    def move(self, home: str, settings: BucketSettings | None = None, digest: str = "") -> None:
        """数据已经移到新的地方。"""
        with self._change() as new:
            if digest:
                new.digests = [digest]
            if settings:
                new.buckets[home] = settings
            new.home = home

    def rename(self, old: str, settings: BucketSettings) -> None:
        """同一个桶换了一种写法。"""
        with self._change() as new:
            new.buckets.pop(old, None)
            new.buckets[settings.key] = settings
            new.purging -= {old, settings.key}
            if new.home == old:
                new.home = settings.key

    def purge(self, key: str) -> None:
        with self._change() as new:
            if key in new.buckets and key != new.home:
                new.purging.add(key)

    def forget(self, key: str) -> None:
        with self._change() as new:
            if key != new.home:  # 刚好又换回这个桶
                new.buckets.pop(key, None)
                new.purging.discard(key)

    @contextlib.contextmanager
    def _change(self) -> Iterator[SimpleNamespace]:
        """先写进文件再生效，写不进去时保持原样，免得和重启后读到的不一样。"""
        with self._lock:
            new = SimpleNamespace(
                home=self.home, buckets=dict(self.buckets), purging=set(self.purging), digests=self.digests
            )
            yield new
            new.purging.discard(new.home)  # 正在用的桶绝不能删
            self._write(new)
            self.home, self.buckets, self.purging, self.digests = new.home, new.buckets, new.purging, new.digests

    def _write(self, new: SimpleNamespace) -> None:
        data = {
            "home": new.home,
            "buckets": {key: asdict(value) for key, value in new.buckets.items()},
            "purging": sorted(new.purging),
            "digests": new.digests,
        }
        part = self._path.with_suffix(".part")
        part.unlink(missing_ok=True)
        with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.flush()
            with contextlib.suppress(OSError):
                os.fsync(file.fileno())
        part.replace(self._path)
