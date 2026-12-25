"""漂流瓶的 SQLite 存储。所有方法都是同步的，由调用方放进线程执行。"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot.api import logger

# 每一项把数据库升级一版，新数据库从头依次执行
MIGRATIONS = (
    """
CREATE TABLE bottles (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    content         TEXT    NOT NULL,
    poke            INTEGER NOT NULL DEFAULT 0,
    sender_platform TEXT    NOT NULL,
    sender_id       TEXT    NOT NULL,
    sender_name     TEXT    NOT NULL,
    scope           TEXT    NOT NULL,
    scope_name      TEXT    NOT NULL,
    thrown_at       INTEGER NOT NULL,
    picker_platform TEXT,
    picker_id       TEXT,
    picker_name     TEXT,
    picked_scope    TEXT,
    picked_scope_name TEXT,
    picked_at       INTEGER
);
CREATE INDEX idx_bottles_floating ON bottles (scope) WHERE picked_at IS NULL;
CREATE INDEX idx_bottles_sender ON bottles (sender_platform, sender_id);
CREATE INDEX idx_bottles_picker ON bottles (picker_platform, picker_id);
CREATE TABLE attachments (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    bottle_id INTEGER NOT NULL REFERENCES bottles (id) ON DELETE CASCADE,
    kind      TEXT    NOT NULL,
    name      TEXT    NOT NULL,
    path      TEXT    NOT NULL,
    mime      TEXT    NOT NULL,
    size      INTEGER NOT NULL
);
CREATE INDEX idx_attachments_bottle ON attachments (bottle_id);
""",
    """
ALTER TABLE bottles ADD COLUMN origin TEXT NOT NULL DEFAULT '';
ALTER TABLE bottles ADD COLUMN picked_origin TEXT NOT NULL DEFAULT '';
ALTER TABLE bottles ADD COLUMN open_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE bottles ADD COLUMN cleaned INTEGER NOT NULL DEFAULT 0;
CREATE TABLE replies (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    bottle_id  INTEGER NOT NULL REFERENCES bottles (id) ON DELETE CASCADE,
    platform   TEXT    NOT NULL,
    user_id    TEXT    NOT NULL,
    name       TEXT    NOT NULL,
    content    TEXT    NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX idx_replies_bottle ON replies (bottle_id);
CREATE TABLE reports (
    bottle_id  INTEGER NOT NULL REFERENCES bottles (id) ON DELETE CASCADE,
    platform   TEXT    NOT NULL,
    user_id    TEXT    NOT NULL,
    name       TEXT    NOT NULL,
    content    TEXT    NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (bottle_id, platform, user_id)
);
CREATE TABLE bans (
    platform   TEXT    NOT NULL,
    user_id    TEXT    NOT NULL,
    name       TEXT    NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (platform, user_id)
);
CREATE TABLE usage (
    platform TEXT    NOT NULL,
    user_id  TEXT    NOT NULL,
    action   TEXT    NOT NULL,
    day      TEXT    NOT NULL,
    count    INTEGER NOT NULL,
    last_at  INTEGER NOT NULL,
    PRIMARY KEY (platform, user_id, action)
);
""",
    """
ALTER TABLE attachments ADD COLUMN remote INTEGER NOT NULL DEFAULT 0;
ALTER TABLE attachments ADD COLUMN added_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE bottles ADD COLUMN picked_order INTEGER NOT NULL DEFAULT 0;
ALTER TABLE replies ADD COLUMN sent_order INTEGER NOT NULL DEFAULT 0;
UPDATE bottles SET picked_order = COALESCE(picked_at, 0) * 1000000000;
UPDATE replies SET sent_order = created_at * 1000000000;
CREATE TABLE trash (path TEXT PRIMARY KEY);
CREATE TRIGGER trash_remote AFTER DELETE ON attachments WHEN OLD.remote = 1
BEGIN
    INSERT OR IGNORE INTO trash (path) VALUES (OLD.path);
END;
""",
    # 附件可能分散在本地和几个存储桶里；remote 不再使用，旧版 SQLite 不能删除列，所以留着
    """
ALTER TABLE attachments ADD COLUMN home TEXT NOT NULL DEFAULT '';
UPDATE attachments SET home = 'bucket' WHERE remote = 1;
DROP TRIGGER trash_remote;
ALTER TABLE trash RENAME TO old_trash;
CREATE TABLE trash (path TEXT NOT NULL, home TEXT NOT NULL, PRIMARY KEY (path, home));
INSERT INTO trash (path, home) SELECT path, 'bucket' FROM old_trash;
DROP TABLE old_trash;
CREATE TRIGGER trash_stored AFTER DELETE ON attachments WHEN OLD.home != ''
BEGIN
    INSERT OR IGNORE INTO trash (path, home) VALUES (OLD.path, OLD.home);
END;
CREATE TABLE library (id TEXT NOT NULL, home TEXT NOT NULL DEFAULT '', moves INTEGER NOT NULL DEFAULT 0);
INSERT INTO library (id) VALUES (lower(hex(randomblob(16))));
""",
)
UNNAMED = "bucket"  # 最初的版本只有一个桶，附件上没有记是哪个

PANEL = "webui"  # 从管理页面扔的瓶子，sender 的平台
EVERYWHERE = "*"  # 管理页面扔的瓶子可以不限定群，开了群隔离也都能捡到

SORTS = {
    "newest": "thrown_at DESC, id DESC",
    "oldest": "thrown_at, id",
    "picked": "picked_at IS NULL, picked_at DESC, id DESC",
    "longest": "COALESCE(picked_at, :now) - MAX(thrown_at, open_at) DESC, id",
}


@dataclass(frozen=True)
class User:
    """群友。用平台类型而不是机器人实例区分，同一个人换个机器人仍是同一个人。"""

    platform: str
    id: str
    name: str

    def same(self, other: User | None) -> bool:
        return other is not None and (self.platform, self.id) == (other.platform, other.id)


@dataclass(frozen=True)
class Note:
    """一条回应或举报。"""

    author: User
    content: str
    at: int


@dataclass(frozen=True)
class Place:
    """扔出或捡起的地点：某个群，或所有私聊共用的一片海。"""

    scope: str
    name: str


@dataclass
class Attachment:
    kind: str  # image / video / record / file
    name: str
    path: str  # 相对附件目录
    mime: str
    size: int
    id: int = 0
    home: str = ""  # 存在哪：空为本地，否则是存储桶的 key


@dataclass
class Bottle:
    id: int
    content: str
    poke: bool
    sender: User
    place: Place
    thrown_at: int
    picker: User | None = None
    picked_place: Place | None = None
    picked_at: int | None = None
    attachments: list[Attachment] = field(default_factory=list)
    origin: str = ""  # 扔出和捡起时的会话，用来送通知和回应
    picked_origin: str = ""
    open_at: int = 0  # 定时瓶子到这个时间才能被捡到
    cleaned: int = 0  # 到期清理掉的附件数量
    replies: list[Note] = field(default_factory=list)
    reports: list[Note] = field(default_factory=list)

    @property
    def sea_at(self) -> int:
        """从什么时候开始漂。"""
        return max(self.thrown_at, self.open_at)

    @property
    def sealed(self) -> bool:
        return self.picked_at is None and self.open_at > time.time()


async def settle[T](write: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """在线程里写数据库，任务中途被取消也等它写完并返回结果，取消留到下一个 await 再生效。

    线程停不下来，直接取消会分不清到底有没有写进去。
    """
    task, cancelled = asyncio.ensure_future(asyncio.to_thread(write, *args, **kwargs)), False
    while not task.done():
        try:
            await asyncio.wait([task])  # 只等待，取消不会传给 task；可能被取消不止一次
        except asyncio.CancelledError:
            cancelled = True
    if cancelled and (current := asyncio.current_task()):  # 写入出错时也不能把取消弄丢，否则停不下来
        current.uncancel()  # 取消的次数要和原来一样，asyncio.timeout 靠它分清是不是自己超时
        current.cancel()
    return task.result()


class BottleStore:
    """数据存在本地时直接读写数据库文件；存在存储桶时在内存里读写，由 Vault 上传。

    存在存储桶时，还没上传的改动会留在 unsaved 里，上传并核对后马上删掉，这样断电或断网都不会丢。
    """

    def __init__(self, path: Path, *, local: bool = True) -> None:
        self._lock = threading.RLock()
        self._path = path
        self._unsaved = path.with_name("unsaved.db")
        self._last_order = 0
        self.changed: Callable[[], None] = lambda: None  # 存在存储桶时，每次改动后在写入的线程里调用
        self.version = 0  # 每次改动加一
        self._saved = 0  # 存储桶里的是哪一版
        self.local = local
        if local:
            if not path.exists() and self._unsaved.exists():  # 存放位置的记录丢了，这里还有没上传的数据
                self._unsaved.replace(path)
            self._db = _open(path)
            self._discard_unsaved()
        else:
            self._remove_file()  # 移到存储桶后没来得及删的
            self._db = _open(":memory:")  # 等 load

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _write(self, *, keep: bool = True) -> Iterator[sqlite3.Connection]:
        """keep=False 时先不暂存到 unsaved，只用于丢了也能重新做的记录，移动大量附件时才不会反复写整个数据库。"""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
            self.version += 1
            if self.local:
                return
            try:
                if keep:
                    self._keep()
            except (OSError, sqlite3.Error) as exc:  # 内存里已经改好了，马上就会上传
                logger.warning(f"[漂流瓶] 暂存没上传的改动失败：{exc}")
        self.changed()

    def keep(self) -> None:
        """把还没上传的改动暂存到 unsaved，失败时抛出异常。"""
        with self._lock:
            if self.dirty:
                self._keep()

    # ---------- 数据存在哪 ----------

    @property
    def dirty(self) -> bool:
        """有改动还没上传到存储桶。"""
        return not self.local and self.version != self._saved

    @property
    def interrupted(self) -> Path | None:
        """上次退出时没来得及上传的数据，比存储桶里的新。"""
        return self._unsaved if self._unsaved.is_file() else None

    def identity(self) -> tuple[str, int]:
        """(这份数据的编号, 移过几次家)。编号移到哪都不变，用来分清桶里的是不是同一份、哪份更新。"""
        return tuple(self._all("SELECT id, moves FROM library")[0])

    def identify(self, path: Path) -> tuple[str, int, str]:
        """从存储桶下载的那份数据的编号、搬家次数，和上传时存在哪个桶。"""
        db, _ = _read(path)
        try:
            return tuple(db.execute("SELECT id, moves, home FROM library").fetchone())
        finally:
            db.close()

    def count_move(self) -> None:
        """搬家之前先加一，留在原来地方的那份就一定比现在的旧。"""
        with self._write() as db:
            db.execute("UPDATE library SET moves = moves + 1")

    def empty(self) -> bool:
        return not self._all("SELECT 1 FROM bottles UNION ALL SELECT 1 FROM bans LIMIT 1")

    def wipe(self) -> tuple[int, list[str]]:
        """清空全部漂流瓶、黑名单和次数，返回 (删了几个, 要清理的附件路径)。"""
        with self._write() as db:
            paths = [row["path"] for row in db.execute("SELECT path FROM attachments")]
            count = db.execute("SELECT COUNT(*) FROM bottles").fetchone()[0]
            for table in ("bottles", "bans", "usage"):
                db.execute(f"DELETE FROM {table}")
        return count, paths

    def load(self, path: Path) -> None:
        """读入从存储桶下载的，或上次没来得及上传的数据。"""
        with self._lock:
            memory, upgraded = _read(path)
            self._swap(memory)
            self.version += 1
            if not upgraded and path != self._unsaved:
                self._saved = self.version

    def snapshot(self, path: Path, home: str) -> int:
        """把数据存成一个文件，用来上传；返回这是哪一版。"""
        with self._lock:
            _copy(self._db, path, home)
            return self.version

    def saved(self, version: int) -> None:
        """这一版已经上传并核对过。"""
        with self._lock:
            self._saved = version
            if version == self.version:
                self._discard_unsaved()

    def to_bucket(self, version: int, commit: Callable[[], None]) -> None:
        """version 这一版已经传到新的桶，改用这个桶；commit 记下新的位置。"""
        with self._lock:
            if self.local:
                memory = _memory(self._db)
                if version != self.version:
                    _copy(memory, self._unsaved)
                commit()
                self._swap(memory)
                self.local = False
                self._remove_file()
            else:
                commit()
            self.saved(version)

    def to_local(self, commit: Callable[[], None]) -> None:
        """把数据移回本地的数据库文件。"""
        with self._lock:
            part = self._path.with_suffix(".part")
            part.unlink(missing_ok=True)
            _copy(self._db, part)
            self._remove_file()
            part.replace(self._path)
            opened = _open(self._path)
            try:
                commit()
            except BaseException:
                opened.close()
                raise
            self._swap(opened)
            self.local = True
            self._discard_unsaved()

    def adopt(self, path: Path, home: str, known: set[str], commit: Callable[[], None]) -> None:
        """本地还是空的，直接接着用桶里已有的数据，例如换了服务器或重装以后。"""
        with self._lock:
            if not self.empty():
                raise sqlite3.DatabaseError("刚刚有人扔了漂流瓶")
            memory, _ = _read(path)
            stated = memory.execute("SELECT home FROM library").fetchone()[0]
            if stated not in known:  # 同一个桶换了写法
                for table in ("attachments", "trash"):
                    memory.execute(f"UPDATE OR REPLACE {table} SET home = ? WHERE home = ?", (home, stated))
            # 以前的桶里还没删的文件不能忘
            rubbish = [tuple(row) for row in self._db.execute("SELECT path, home FROM trash")]
            memory.executemany("INSERT OR IGNORE INTO trash (path, home) VALUES (?, ?)", rubbish)
            _copy(memory, self._unsaved)
            commit()
            self._swap(memory)
            self.local = False
            self.version += 1
            self._remove_file()

    def _keep(self) -> None:
        part = self._unsaved.with_suffix(".part")
        part.unlink(missing_ok=True)
        _copy(self._db, part)
        part.replace(self._unsaved)

    def _swap(self, db: sqlite3.Connection) -> None:
        self._db, old = db, self._db
        old.close()

    def _remove_file(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            _unlink(self._path.with_name(self._path.name + suffix))

    def _discard_unsaved(self) -> None:
        _unlink(self._unsaved)

    def _order(self) -> int:
        """越来越大的序号，用来分清同一秒内捡瓶子和收到回应的先后；在 _write 里调用。"""
        self._last_order = max(self._last_order + 1, time.time_ns())
        return self._last_order

    def _all(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _bottles(self, rows: Sequence[sqlite3.Row]) -> list[Bottle]:
        bottles = {row["id"]: _bottle(row) for row in rows}
        if bottles:
            marks = _marks(list(bottles))
            for row in self._all(f"SELECT * FROM attachments WHERE bottle_id IN ({marks}) ORDER BY id", list(bottles)):
                bottles[row["bottle_id"]].attachments.append(_attachment(row))
            for table in ("replies", "reports"):
                for row in self._all(
                    f"SELECT * FROM {table} WHERE bottle_id IN ({marks}) ORDER BY rowid", list(bottles)
                ):
                    getattr(bottles[row["bottle_id"]], table).append(_note(row))
        return list(bottles.values())

    # ---------- 扔和捡 ----------

    def add(
        self,
        sender: User,
        place: Place,
        content: str,
        poke: bool,
        attachments: Sequence[Attachment],
        *,
        origin: str = "",
        open_at: int = 0,
    ) -> int:
        with self._write() as db:
            bottle_id = db.execute(
                "INSERT INTO bottles (content, poke, sender_platform, sender_id, sender_name, scope, scope_name, thrown_at,"
                " origin, open_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    content,
                    int(poke),
                    sender.platform,
                    sender.id,
                    sender.name,
                    place.scope,
                    place.name,
                    int(time.time()),
                    origin,
                    open_at,
                ),
            ).lastrowid
            _attach(db, int(bottle_id or 0), attachments)
        return int(bottle_id or 0)

    def pick(self, picker: User, place: Place, scope: str | None, origin: str = "") -> Bottle | None:
        """随机捡一个别人的瓶子；scope 不为空时只在这片海里捡。选瓶和标记在同一个事务里，不会被两个人捡到。"""
        with self._write() as db:
            row = db.execute(
                "SELECT id FROM bottles WHERE picked_at IS NULL AND open_at <= :now AND NOT (sender_platform = :platform AND sender_id = :id)"
                " AND (:scope IS NULL OR scope IN (:scope, :everywhere)) ORDER BY RANDOM() LIMIT 1",
                {
                    "platform": picker.platform,
                    "id": picker.id,
                    "scope": scope,
                    "everywhere": EVERYWHERE,
                    "now": int(time.time()),
                },
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE bottles SET picker_platform = ?, picker_id = ?, picker_name = ?, picked_scope = ?,"
                " picked_scope_name = ?, picked_at = ?, picked_origin = ?, picked_order = ? WHERE id = ?",
                (
                    picker.platform,
                    picker.id,
                    picker.name,
                    place.scope,
                    place.name,
                    int(time.time()),
                    origin,
                    self._order(),
                    row["id"],
                ),
            )
        return self.get(row["id"])

    def unpick(self, bottle: Bottle) -> bool:
        """这次捡起没送到时放回海里；期间已经回应过，或被管理员放回后换人捡到的不动，返回 False。"""
        picker = bottle.picker
        assert picker
        with self._write() as db:
            mine = db.execute(
                "SELECT 1 FROM bottles WHERE id = ? AND picker_platform = ? AND picker_id = ? AND picked_at = ?"
                " AND id NOT IN (SELECT bottle_id FROM replies)",
                (bottle.id, picker.platform, picker.id, bottle.picked_at),
            ).fetchone()
            if mine:
                _release(db, (bottle.id,))
        return mine is not None

    def release(self, *bottle_ids: int) -> int:
        """把捡走的瓶子放回海里，返回放回了几个。上一个人的回应和举报一起清掉，不给下一个人看到。"""
        with self._write() as db:
            return _release(db, bottle_ids)

    # ---------- 修改 ----------

    def update(
        self,
        bottle_id: int,
        *,
        content: str,
        sender_name: str,
        poke: bool,
        keep: Sequence[int],
        added: Sequence[Attachment],
        open_at: int,
    ) -> list[str] | None:
        """修改瓶子，附件只保留 keep 里的并加上 added；返回要清理的附件路径，瓶子不存在时返回 None。"""
        with self._write() as db:
            if not db.execute(
                "UPDATE bottles SET content = ?, sender_name = ?, poke = ?,"
                " open_at = CASE WHEN picked_at IS NULL THEN ? ELSE open_at END WHERE id = ?",
                (content, sender_name, int(poke), open_at, bottle_id),
            ).rowcount:
                return None
            dropped = db.execute(
                f"SELECT id, path FROM attachments WHERE bottle_id = ? AND id NOT IN ({_marks(keep)})",
                (bottle_id, *keep),
            ).fetchall()
            db.executemany("DELETE FROM attachments WHERE id = ?", [(row["id"],) for row in dropped])
            _attach(db, bottle_id, added)
        return [row["path"] for row in dropped]

    def delete(self, *bottle_ids: int) -> tuple[int, list[str]]:
        """删除瓶子，返回 (删了几个, 要清理的附件路径)。"""
        marks = _marks(bottle_ids)
        with self._write() as db:
            rows = db.execute(f"SELECT path FROM attachments WHERE bottle_id IN ({marks})", bottle_ids).fetchall()
            count = db.execute(f"DELETE FROM bottles WHERE id IN ({marks})", bottle_ids).rowcount
        return count, [row["path"] for row in rows]

    def expire(self, before: int) -> list[str]:
        """清理 before 之前捡走的瓶子的附件，返回要删除的路径。

        捡走以后才补上的附件从补上时算起；被举报的留着给管理员看。
        """
        with self._write() as db:
            rows = db.execute(
                "SELECT a.id, a.bottle_id, a.path FROM attachments a JOIN bottles b ON b.id = a.bottle_id"
                " WHERE MAX(b.picked_at, a.added_at) < ? AND b.id NOT IN (SELECT bottle_id FROM reports)",
                (before,),
            ).fetchall()
            db.executemany("DELETE FROM attachments WHERE id = ?", [(row["id"],) for row in rows])
            db.executemany(
                "UPDATE bottles SET cleaned = cleaned + 1 WHERE id = ?", [(row["bottle_id"],) for row in rows]
            )
        return [row["path"] for row in rows]

    # ---------- 回应、举报和黑名单 ----------

    def add_reply(self, bottle: Bottle, author: User, content: str, max_pending: int) -> bool | None:
        """保存一条回应；对方一直没回、已经连发 max_pending 条时返回 False，瓶子已经放回海里或删掉时返回 None。"""
        bottle_id, picker = bottle.id, bottle.picker
        with self._write() as db:
            if (
                picker is None
                or not db.execute(
                    "SELECT 1 FROM bottles WHERE id = ? AND picker_platform = ? AND picker_id = ? AND picked_at = ?",
                    (bottle_id, picker.platform, picker.id, bottle.picked_at),
                ).fetchone()
            ):
                return None
            recent = db.execute(
                "SELECT platform, user_id FROM replies WHERE bottle_id = ? ORDER BY id DESC LIMIT ?",
                (bottle_id, max_pending),
            ).fetchall()
            mine = [row for row in recent if (row["platform"], row["user_id"]) == (author.platform, author.id)]
            if len(mine) >= max_pending:
                return False
            db.execute(
                "INSERT INTO replies (bottle_id, platform, user_id, name, content, created_at, sent_order)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (bottle_id, author.platform, author.id, author.name, content, int(time.time()), self._order()),
            )
        return True

    def latest(self, user: User) -> int | None:
        """最近捡到的，或最近收到回应的瓶子编号。"""
        rows = self._all(
            "SELECT id, picked_order AS at FROM bottles WHERE picker_platform = :platform AND picker_id = :id"
            " UNION ALL SELECT b.id, r.sent_order FROM replies r JOIN bottles b ON b.id = r.bottle_id"
            " WHERE NOT (r.platform = :platform AND r.user_id = :id)"
            " AND ((b.sender_platform = :platform AND b.sender_id = :id)"
            " OR (b.picker_platform = :platform AND b.picker_id = :id)) ORDER BY at DESC LIMIT 1",
            {"platform": user.platform, "id": user.id},
        )
        return rows[0]["id"] if rows else None

    def report(self, bottle_id: int, user: User, reason: str) -> bool:
        """记下举报；瓶子已经被删掉时返回 False。"""
        with self._write() as db:
            return bool(
                db.execute(
                    "INSERT OR REPLACE INTO reports (bottle_id, platform, user_id, name, content, created_at)"
                    " SELECT id, ?, ?, ?, ?, ? FROM bottles WHERE id = ?",
                    (user.platform, user.id, user.name, reason, int(time.time()), bottle_id),
                ).rowcount
            )

    def dismiss(self, bottle_id: int) -> int:
        with self._write() as db:
            return db.execute("DELETE FROM reports WHERE bottle_id = ?", (bottle_id,)).rowcount

    def ban(self, user: User) -> None:
        with self._write() as db:
            db.execute(
                "INSERT OR IGNORE INTO bans (platform, user_id, name, created_at) VALUES (?, ?, ?, ?)",
                (user.platform, user.id, user.name, int(time.time())),
            )

    def unban(self, user: User) -> None:
        with self._write() as db:
            db.execute("DELETE FROM bans WHERE platform = ? AND user_id = ?", (user.platform, user.id))

    def bans(self) -> list[tuple[User, int]]:
        rows = self._all("SELECT * FROM bans ORDER BY created_at DESC, rowid DESC")
        return [(User(row["platform"], row["user_id"], row["name"]), row["created_at"]) for row in rows]

    def banned(self, user: User) -> bool:
        return bool(self._all("SELECT 1 FROM bans WHERE platform = ? AND user_id = ?", (user.platform, user.id)))

    # ---------- 附件存在哪 ----------

    def elsewhere(self, home: str) -> list[Attachment]:
        """还没移到 home 的附件。"""
        return [_attachment(row) for row in self._all("SELECT * FROM attachments WHERE home != ? ORDER BY id", (home,))]

    def stored(self, home: str) -> set[str]:
        """已经存在 home 的附件。"""
        return {row["path"] for row in self._all("SELECT path FROM attachments WHERE home = ?", (home,))}

    def homes(self) -> set[str]:
        """有附件的存储桶。"""
        return {row["home"] for row in self._all("SELECT DISTINCT home FROM attachments WHERE home != ''")}

    def abandon(self, home: str, found: Mapping[str, str]) -> None:
        """放弃还在这个桶里的附件，算作已经清理，还没人捡的空瓶子直接删掉；found 是在别处找到的：路径和存在哪。"""
        with self._write() as db:
            rows = db.execute("SELECT id, bottle_id, path FROM attachments WHERE home = ?", (home,)).fetchall()
            for row in rows:
                if row["path"] in found:
                    db.execute("UPDATE attachments SET home = ? WHERE id = ?", (found[row["path"]], row["id"]))
                else:
                    db.execute("DELETE FROM attachments WHERE id = ?", (row["id"],))
                    db.execute("UPDATE bottles SET cleaned = cleaned + 1 WHERE id = ?", (row["bottle_id"],))
            db.executemany(  # 只剩空瓶子就不用再给人捡了
                "DELETE FROM bottles WHERE id = ? AND picked_at IS NULL AND content = ''"
                " AND id NOT IN (SELECT bottle_id FROM attachments)",
                {(row["bottle_id"],) for row in rows},
            )

    def find(self, path: str) -> Attachment | None:
        rows = self._all("SELECT * FROM attachments WHERE path = ?", (path,))
        return _attachment(rows[0]) if rows else None

    def home_of(self, path: str) -> str | None:
        """附件现在存在哪，瓶子已经删掉时返回 None。"""
        rows = self._all("SELECT home FROM attachments WHERE path = ?", (path,))
        return rows[0]["home"] if rows else None

    def expect(self, home: str, *paths: str) -> None:
        """上传前先列入待删除：桶已经收到、结果却没传回来时，瓶子删掉后也能清理干净。"""
        with self._lock:
            listed = {row["path"] for row in self._all("SELECT path FROM trash WHERE home = ?", (home,))}
            if added := [(path, home) for path in paths if path not in listed]:
                with self._write() as db:
                    db.executemany("INSERT INTO trash (path, home) VALUES (?, ?)", added)

    def arrive(self, path: str, home: str) -> bool:
        """附件已经移到 home，原来桶里的列入待删除；期间瓶子被删了返回 False，新传的留在待删除里。

        没有马上暂存，删掉本地的文件之前要先调用 keep。
        """
        with self._write(keep=False) as db:
            row = db.execute("SELECT home FROM attachments WHERE path = ?", (path,)).fetchone()
            if row is None:
                return False
            db.execute("UPDATE attachments SET home = ? WHERE path = ?", (home, path))
            db.execute("DELETE FROM trash WHERE path = ? AND home = ?", (path, home))
            if row["home"] not in ("", home):
                db.execute("INSERT OR IGNORE INTO trash (path, home) VALUES (?, ?)", (path, row["home"]))
        return True

    def trash(self, home: str, *, filling: bool) -> list[str]:
        """这个桶里不再需要的附件；filling 表示正在往里移动，不含还要接着上传的。"""
        kept = "" if filling else " AND a.home = trash.home"
        rows = self._all(
            f"SELECT path FROM trash WHERE home = ? AND NOT EXISTS (SELECT 1 FROM attachments a WHERE a.path = trash.path{kept})",
            (home,),
        )
        return [row["path"] for row in rows]

    def forget(self, home: str, path: str | None = None) -> None:
        """待删除的已经删掉；不给 path 时是这个桶里的全部。"""
        with self._write(keep=False) as db:
            db.execute("DELETE FROM trash WHERE home = ? AND path = COALESCE(?, path)", (home, path))

    def uses(self, home: str) -> bool:
        sql = "SELECT 1 FROM attachments WHERE home = :home UNION ALL SELECT 1 FROM trash WHERE home = :home LIMIT 1"
        return bool(self._all(sql, {"home": home}))

    def relabel(self, old: str, new: str) -> None:
        """同一个桶换了一种写法。"""
        with self._write() as db:
            for table in ("attachments", "trash"):
                db.execute(f"UPDATE OR REPLACE {table} SET home = ? WHERE home = ?", (new, old))

    def unknown(self, paths: Sequence[str]) -> list[str]:
        """这些文件里没有附件记录的；数据库是空的时不判断，可能只是数据库丢了。"""
        if not paths or not self.has_bottles():
            return []
        known = {row["path"] for row in self._all("SELECT path FROM attachments")}
        return [path for path in paths if path not in known]

    def has_bottles(self) -> bool:
        return bool(self._all("SELECT 1 FROM bottles LIMIT 1"))

    # ---------- 次数和冷却 ----------

    def use(self, user: User, action: str, day: str, limit: int, cooldown: int) -> int | None:
        """记一次操作；可以操作时返回 None，今天次数用完返回 0，还在冷却返回要等的秒数。"""
        now = int(time.time())
        with self._write() as db:
            row = db.execute(
                "SELECT day, count, last_at FROM usage WHERE platform = ? AND user_id = ? AND action = ?",
                (user.platform, user.id, action),
            ).fetchone()
            count = row["count"] if row and row["day"] == day else 0
            if limit and count >= limit:
                return 0
            wait = row["last_at"] + cooldown - now if row else 0
            if 0 < wait <= cooldown:  # 系统时间被往回调时不会一直冷却
                return wait
            db.execute(
                "INSERT OR REPLACE INTO usage (platform, user_id, action, day, count, last_at) VALUES (?, ?, ?, ?, ?, ?)",
                (user.platform, user.id, action, day, count + 1, now),
            )
        return None

    def refund(self, user: User, action: str) -> None:
        """操作没成功，退回这一次。"""
        with self._write() as db:
            db.execute(
                "UPDATE usage SET count = MAX(0, count - 1), last_at = 0"
                " WHERE platform = ? AND user_id = ? AND action = ?",
                (user.platform, user.id, action),
            )

    # ---------- 查询 ----------

    def get(self, bottle_id: int) -> Bottle | None:
        return next(iter(self._bottles(self._all("SELECT * FROM bottles WHERE id = ?", (bottle_id,)))), None)

    def remaining(self, user: User, scope: str | None) -> tuple[int, int, int]:
        """返回 (现在能捡的数量, 其中自己扔的数量, 还没到时间的数量)。"""
        row = self._all(
            "SELECT COUNT(*) AS total, COALESCE(SUM(open_at > :now), 0) AS sealed,"
            " COALESCE(SUM(open_at <= :now AND sender_platform = :platform AND sender_id = :id), 0) AS own"
            " FROM bottles WHERE picked_at IS NULL AND (:scope IS NULL OR scope IN (:scope, :everywhere))",
            {
                "platform": user.platform,
                "id": user.id,
                "scope": scope,
                "everywhere": EVERYWHERE,
                "now": int(time.time()),
            },
        )[0]
        return row["total"] - row["sealed"], row["own"], row["sealed"]

    def ranking(self, scope: str | None) -> tuple[list[tuple[str, int]], list[tuple[str, int]], list[Bottle]]:
        """返回 (扔得最多的人, 捡得最多的人, 漂得最久的瓶子)。"""
        params = {"scope": scope, "everywhere": EVERYWHERE, "panel": PANEL, "now": int(time.time())}
        # MAX() 让 SQLite 取最新一条的昵称
        throwers = self._all(
            "SELECT sender_name AS name, COUNT(*) AS count, MAX(id) AS last FROM bottles"
            " WHERE sender_platform != :panel AND (:scope IS NULL OR scope = :scope)"
            " GROUP BY sender_platform, sender_id ORDER BY count DESC, last LIMIT 5",
            params,
        )
        pickers = self._all(
            "SELECT picker_name AS name, COUNT(*) AS count, MAX(picked_at) AS last FROM bottles"
            " WHERE picked_at IS NOT NULL AND (:scope IS NULL OR picked_scope = :scope)"
            " GROUP BY picker_platform, picker_id ORDER BY count DESC, last LIMIT 5",
            params,
        )
        longest = self._all(
            "SELECT * FROM bottles WHERE (picked_at IS NOT NULL OR open_at <= :now)"
            f" AND (:scope IS NULL OR scope IN (:scope, :everywhere)) ORDER BY {SORTS['longest']} LIMIT 3",
            params,
        )
        return (
            [(row["name"], row["count"]) for row in throwers],
            [(row["name"], row["count"]) for row in pickers],
            [_bottle(row) for row in longest],
        )

    def owned(self, role: str, user: User, scope: str | None, page: int, size: int) -> tuple[list[Bottle], int]:
        """某人扔出（role=sender）或捡到（role=picker）的瓶子，新的在前。"""
        if role not in ("sender", "picker"):
            raise ValueError(role)
        column = "scope" if role == "sender" else "picked_scope"
        where = f"{role}_platform = :platform AND {role}_id = :id AND (:scope IS NULL OR {column} = :scope)"
        params = {"platform": user.platform, "id": user.id, "scope": scope}
        total = self._all(f"SELECT COUNT(*) FROM bottles WHERE {where}", params)[0][0]
        order = "thrown_at" if role == "sender" else "picked_at"
        rows = self._all(
            f"SELECT * FROM bottles WHERE {where} ORDER BY {order} DESC, id DESC LIMIT :limit OFFSET :offset",
            {**params, "limit": size, "offset": (page - 1) * size},
        )
        return self._bottles(rows), total

    def search(
        self, *, status: str = "", query: str = "", scope: str = "", sort: str = "newest", page: int = 1, size: int = 20
    ) -> tuple[list[Bottle], int]:
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if status in ("floating", "picked"):
            clauses.append(f"picked_at IS {'NOT ' if status == 'picked' else ''}NULL")
        elif status == "reported":
            clauses.append("id IN (SELECT bottle_id FROM reports)")
        if scope:
            clauses.append("scope = :scope")
            params["scope"] = scope
        if number := re.fullmatch(r"#(\d{1,18})", query):
            clauses.append("id = :id")
            params["id"] = int(number[1])
        elif query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params |= {"like": f"%{escaped}%", "exact": query}
            columns = ("content", "sender_name", "picker_name", "scope_name", "picked_scope_name")
            clauses.append(
                "("
                + " OR ".join(f"{column} LIKE :like ESCAPE '\\'" for column in columns)
                + " OR CAST(id AS TEXT) = :exact OR sender_id = :exact OR picker_id = :exact"
                " OR id IN (SELECT bottle_id FROM attachments WHERE name LIKE :like ESCAPE '\\'))"
            )
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = self._all(f"SELECT COUNT(*) FROM bottles {where}", params)[0][0]
        rows = self._all(
            f"SELECT * FROM bottles {where} ORDER BY {SORTS.get(sort, SORTS['newest'])} LIMIT :limit OFFSET :offset",
            {**params, "now": int(time.time()), "limit": size, "offset": (page - 1) * size},
        )
        return self._bottles(rows), total

    def summary(self) -> dict[str, Any]:
        row = self._all(
            "SELECT COUNT(*) AS total, COUNT(picked_at) AS picked, AVG(picked_at - MAX(thrown_at, open_at)) AS average,"
            " COALESCE(SUM(picked_at IS NULL AND open_at > ?), 0) AS sealed,"
            " (SELECT COUNT(DISTINCT bottle_id) FROM reports) AS reported, (SELECT COUNT(*) FROM bans) AS banned"
            " FROM bottles",
            (int(time.time()),),
        )[0]
        files = self._all("SELECT COUNT(*) AS count, COALESCE(SUM(size), 0) AS size FROM attachments")[0]
        # MAX(id) 让 SQLite 取最新一条的群名，群改名后显示新名字
        scopes = self._all(
            "SELECT scope, scope_name, COUNT(*) AS count, MAX(id) FROM bottles GROUP BY scope ORDER BY count DESC, scope"
        )
        return {
            "total": row["total"],
            "picked": row["picked"],
            "floating": row["total"] - row["picked"],
            "sealed": row["sealed"],
            "reported": row["reported"],
            "banned": row["banned"],
            "average_seconds": None if row["average"] is None else round(row["average"]),
            "files": files["count"],
            "bytes": files["size"],
            "scopes": [{"scope": r["scope"], "name": r["scope_name"], "count": r["count"]} for r in scopes],
        }

    def stored_bytes(self) -> int:
        return self._all("SELECT COALESCE(SUM(size), 0) FROM attachments")[0][0]

    def attachment(self, attachment_id: int) -> Attachment | None:
        rows = self._all("SELECT * FROM attachments WHERE id = ?", (attachment_id,))
        return _attachment(rows[0]) if rows else None


def _open(path: Path | str) -> sqlite3.Connection:
    """打开数据库，需要时升级到现在的版本。"""
    db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise RuntimeError("漂流瓶数据库来自更新的插件版本，请先更新插件")
        db.execute("PRAGMA journal_mode = WAL")
        for number, script in enumerate(MIGRATIONS[version:], version + 1):
            db.executescript(f"BEGIN;{script}PRAGMA user_version = {number};COMMIT;")
    except BaseException:
        db.close()
        raise
    return db


def _memory(source: sqlite3.Connection) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    source.backup(db)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def _read(path: Path) -> tuple[sqlite3.Connection, bool]:
    """把数据库文件读进内存，返回 (数据库, 是不是从旧版本升级来的)。"""
    file = sqlite3.connect(path)
    try:
        version = file.execute("PRAGMA user_version").fetchone()[0]
        if not file.execute("SELECT 1 FROM sqlite_master WHERE name = 'bottles'").fetchone():
            raise sqlite3.DatabaseError("里面不是漂流瓶的数据")
    finally:
        file.close()
    file = _open(path)
    try:
        for (name,) in file.execute("SELECT path FROM attachments"):
            if not re.fullmatch(r"[\w-][\w.-]*", name):  # 能写存储桶的人不能借此读写附件目录以外的文件
                raise sqlite3.DatabaseError("附件的文件名不对")
        return _memory(file), version != len(MIGRATIONS)
    finally:
        file.close()


def _copy(db: sqlite3.Connection, path: Path, home: str | None = None) -> None:
    target = sqlite3.connect(path)
    try:
        db.backup(target)
        if home is not None:
            target.execute("UPDATE library SET home = ?", (home,))
            target.commit()
        target.execute("PRAGMA journal_mode = DELETE")  # 只留一个文件，不带 -wal
    finally:
        target.close()


def _unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(f"[漂流瓶] 删除 {path.name} 失败：{exc}")


def _marks(values: Sequence[int]) -> str:
    return ",".join("?" * len(values))


def _release(db: sqlite3.Connection, bottle_ids: Sequence[int]) -> int:
    marks = _marks(bottle_ids)
    for table in ("replies", "reports"):
        db.execute(f"DELETE FROM {table} WHERE bottle_id IN ({marks})", bottle_ids)
    return db.execute(
        "UPDATE bottles SET picker_platform = NULL, picker_id = NULL, picker_name = NULL, picked_scope = NULL,"
        " picked_scope_name = NULL, picked_at = NULL, picked_origin = ''"
        f" WHERE picked_at IS NOT NULL AND id IN ({marks})",
        bottle_ids,
    ).rowcount


def _attach(db: sqlite3.Connection, bottle_id: int, attachments: Sequence[Attachment]) -> None:
    db.executemany(
        "INSERT INTO attachments (bottle_id, kind, name, path, mime, size, added_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(bottle_id, a.kind, a.name, a.path, a.mime, a.size, int(time.time())) for a in attachments],
    )


def _attachment(row: sqlite3.Row) -> Attachment:
    return Attachment(row["kind"], row["name"], row["path"], row["mime"], row["size"], row["id"], row["home"])


def _note(row: sqlite3.Row) -> Note:
    return Note(User(row["platform"], row["user_id"], row["name"]), row["content"], row["created_at"])


def _bottle(row: sqlite3.Row) -> Bottle:
    picked = row["picked_at"] is not None
    return Bottle(
        id=row["id"],
        content=row["content"],
        poke=bool(row["poke"]),
        sender=User(row["sender_platform"], row["sender_id"], row["sender_name"]),
        place=Place(row["scope"], row["scope_name"]),
        thrown_at=row["thrown_at"],
        picker=User(row["picker_platform"], row["picker_id"], row["picker_name"]) if picked else None,
        picked_place=Place(row["picked_scope"], row["picked_scope_name"]) if picked else None,
        picked_at=row["picked_at"],
        origin=row["origin"],
        picked_origin=row["picked_origin"],
        open_at=row["open_at"],
        cleaned=row["cleaned"],
    )
