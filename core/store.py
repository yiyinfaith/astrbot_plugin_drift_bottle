"""漂流瓶的 SQLite 存储。所有方法都是同步的，由调用方放进线程执行。"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
SCHEMA = """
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
"""

SORTS = {
    "newest": "thrown_at DESC, id DESC",
    "oldest": "thrown_at, id",
    "picked": "picked_at IS NULL, picked_at DESC, id DESC",
    "longest": "COALESCE(picked_at, :now) - thrown_at DESC, id",
}


@dataclass(frozen=True)
class User:
    """群友。用平台类型而不是机器人实例区分，同一个人换个机器人仍是同一个人。"""

    platform: str
    id: str
    name: str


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


class BottleStore:
    def __init__(self, path: Path) -> None:
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA journal_mode = WAL")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            self._db.close()
            raise RuntimeError("漂流瓶数据库来自更新的插件版本，请先更新插件")
        if version == 0:
            self._db.executescript(f"BEGIN;{SCHEMA}PRAGMA user_version = {SCHEMA_VERSION};COMMIT;")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _all(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _bottles(self, rows: Sequence[sqlite3.Row]) -> list[Bottle]:
        bottles = {row["id"]: _bottle(row) for row in rows}
        if bottles:
            marks = ",".join("?" * len(bottles))
            for row in self._all(f"SELECT * FROM attachments WHERE bottle_id IN ({marks}) ORDER BY id", list(bottles)):
                bottles[row["bottle_id"]].attachments.append(_attachment(row))
        return list(bottles.values())

    # ---------- 扔和捡 ----------

    def add(self, sender: User, place: Place, content: str, poke: bool, attachments: Sequence[Attachment]) -> int:
        with self._write() as db:
            bottle_id = db.execute(
                "INSERT INTO bottles (content, poke, sender_platform, sender_id, sender_name, scope, scope_name, thrown_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    content,
                    int(poke),
                    sender.platform,
                    sender.id,
                    sender.name,
                    place.scope,
                    place.name,
                    int(time.time()),
                ),
            ).lastrowid
            db.executemany(
                "INSERT INTO attachments (bottle_id, kind, name, path, mime, size) VALUES (?, ?, ?, ?, ?, ?)",
                [(bottle_id, a.kind, a.name, a.path, a.mime, a.size) for a in attachments],
            )
        return int(bottle_id or 0)

    def pick(self, picker: User, place: Place, scope: str | None) -> Bottle | None:
        """随机捡一个别人的瓶子；scope 不为空时只在这片海里捡。选瓶和标记在同一个事务里，不会被两个人捡到。"""
        with self._write() as db:
            row = db.execute(
                "SELECT id FROM bottles WHERE picked_at IS NULL AND NOT (sender_platform = :platform AND sender_id = :id)"
                " AND (:scope IS NULL OR scope = :scope) ORDER BY RANDOM() LIMIT 1",
                {"platform": picker.platform, "id": picker.id, "scope": scope},
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE bottles SET picker_platform = ?, picker_id = ?, picker_name = ?, picked_scope = ?,"
                " picked_scope_name = ?, picked_at = ? WHERE id = ?",
                (picker.platform, picker.id, picker.name, place.scope, place.name, int(time.time()), row["id"]),
            )
        return self.get(row["id"])

    def release(self, bottle_id: int) -> None:
        """没能送到群友手里的瓶子放回海里。"""
        with self._write() as db:
            db.execute(
                "UPDATE bottles SET picker_platform = NULL, picker_id = NULL, picker_name = NULL, picked_scope = NULL,"
                " picked_scope_name = NULL, picked_at = NULL WHERE id = ?",
                (bottle_id,),
            )

    # ---------- 查询 ----------

    def get(self, bottle_id: int) -> Bottle | None:
        return next(iter(self._bottles(self._all("SELECT * FROM bottles WHERE id = ?", (bottle_id,)))), None)

    def remaining(self, user: User, scope: str | None) -> tuple[int, int]:
        """返回 (还没被捡走的数量, 其中自己扔的数量)。"""
        row = self._all(
            "SELECT COUNT(*) AS total, COALESCE(SUM(sender_platform = :platform AND sender_id = :id), 0) AS own"
            " FROM bottles WHERE picked_at IS NULL AND (:scope IS NULL OR scope = :scope)",
            {"platform": user.platform, "id": user.id, "scope": scope},
        )[0]
        return row["total"], row["own"]

    def owned(self, role: str, user: User, scope: str | None, page: int, size: int) -> tuple[list[Bottle], int]:
        """某人扔出（role=sender）或捡到（role=picker）的瓶子，新的在前。"""
        if role not in ("sender", "picker"):
            raise ValueError(role)
        where = f"{role}_platform = :platform AND {role}_id = :id AND (:scope IS NULL OR scope = :scope)"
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
            "SELECT COUNT(*) AS total, COUNT(picked_at) AS picked, AVG(picked_at - thrown_at) AS average FROM bottles"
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

    def delete(self, bottle_id: int) -> list[str] | None:
        """删除瓶子，返回要清理的附件路径；瓶子不存在时返回 None。"""
        with self._write() as db:
            paths = [r["path"] for r in db.execute("SELECT path FROM attachments WHERE bottle_id = ?", (bottle_id,))]
            if not db.execute("DELETE FROM bottles WHERE id = ?", (bottle_id,)).rowcount:
                return None
        return paths


def _attachment(row: sqlite3.Row) -> Attachment:
    return Attachment(row["kind"], row["name"], row["path"], row["mime"], row["size"], row["id"])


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
    )
