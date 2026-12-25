"""记住漂流瓶的数据现在存在哪、以前用过哪些存储桶。

换桶以后配置里只剩新桶，旧桶的连接信息要自己留着，才能继续读取和搬走里面的附件。
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from dataclasses import asdict
from pathlib import Path

from .bucket import BucketSettings

LOCAL = ""  # 存在本地


class Places:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self.home = LOCAL  # 瓶子的数据现在存在哪：LOCAL 或存储桶的 key
        self.buckets: dict[str, BucketSettings] = {}  # 用过的存储桶，包括现在用的
        self.purging: set[str] = set()  # 管理员要求删掉文件的旧桶
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            self.home = data["home"]
            self.buckets = {key: BucketSettings(**value) for key, value in data["buckets"].items()}
            self.purging = set(data["purging"])

    def add(self, settings: BucketSettings) -> None:
        """记下一个桶，已经有的更新密钥。"""
        if self.buckets.get(settings.key) != settings:
            self.buckets[settings.key] = settings
            self._save()

    def move(self, home: str, settings: BucketSettings | None = None) -> None:
        """数据已经搬到新的地方。"""
        if settings:
            self.buckets[home] = settings
        self.home = home
        self.purging.discard(home)
        self._save()

    def rename(self, old: str, settings: BucketSettings) -> None:
        """同一个桶换了一种写法。"""
        del self.buckets[old]
        self.buckets[settings.key] = settings
        self.purging.discard(old)
        if self.home == old:
            self.home = settings.key
        self._save()

    def purge(self, key: str) -> None:
        self.purging.add(key)
        self._save()

    def forget(self, key: str) -> None:
        self.buckets.pop(key, None)
        self.purging.discard(key)
        self._save()

    def _save(self) -> None:
        with self._lock:
            self._write()

    def _write(self) -> None:
        data = {
            "home": self.home,
            "buckets": {key: asdict(value) for key, value in self.buckets.items()},
            "purging": sorted(self.purging),
        }
        part = self._path.with_suffix(".part")
        part.unlink(missing_ok=True)
        with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.flush()
            with contextlib.suppress(OSError):
                os.fsync(file.fileno())
        part.replace(self._path)
