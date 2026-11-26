"""SQLite 存储：交换记录、外方事实与签准留痕。

所有写操作走同一个串行事务。这样财务签准解除与另一部门同时报未清责任时，
两者按提交顺序串行化，后到的写入必然被下一次签准重新计算，不会出现
两个互相矛盾的结论并存。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .sources import Book, ExchangeError

COLLECTIONS = ("guarantees", "positions", "notices", "receipts", "releases")


class Store:
    def __init__(self, database: Path | str, data_dir: Path | str | None = None):
        self.path = str(database)
        # check_same_thread=False 配合外部锁，单进程多线程共享连接
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._depth = 0
        self._init_schema()
        if data_dir is not None:
            self.seed(Path(data_dir))

    def _init_schema(self) -> None:
        with self._lock, self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS records (
                    collection TEXT NOT NULL,
                    id TEXT NOT NULL,
                    body TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    PRIMARY KEY (collection, id)
                );
                CREATE TABLE IF NOT EXISTS peer_facts (
                    kind TEXT NOT NULL,
                    key TEXT NOT NULL,
                    body TEXT NOT NULL,
                    PRIMARY KEY (kind, key)
                );
                CREATE TABLE IF NOT EXISTS decisions (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    release_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    approved INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            self._db.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('version', '0')"
            )

    # ---------------------------------------------------------------- 种子
    def seed(self, data_dir: Path) -> None:
        """首次启动时导入资料；已有记录不覆盖。"""
        with self._lock:
            for collection in COLLECTIONS:
                path = data_dir / f"{collection}.json"
                if not path.exists():
                    continue
                rows = json.loads(path.read_text(encoding="utf-8"))
                for row in rows:
                    # 幂等种子：已存在的来源记录不重复导入
                    if self._exists(collection, row.get("id")):
                        continue
                    self.insert_record(collection, row, commit=False)
            self._bump_version()

    def _exists(self, collection: str, record_id) -> bool:
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM records WHERE collection=? AND id=?",
                (collection, record_id),
            ).fetchone() is not None

    def count_records(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) AS n FROM records").fetchone()
            return row["n"]

    # ---------------------------------------------------------------- 读写
    def insert_record(self, collection: str, row: dict, *, commit: bool = True) -> None:
        if collection not in COLLECTIONS:
            raise ExchangeError(f"未知集合：{collection}")
        if not isinstance(row, dict) or "id" not in row:
            raise ExchangeError("记录必须带 id")
        body = json.dumps(row, ensure_ascii=False, sort_keys=True)
        with self._lock:
            if commit:
                self._begin()
            try:
                existing = self._db.execute(
                    "SELECT 1 FROM records WHERE collection=? AND id=?",
                    (collection, row["id"]),
                ).fetchone()
                if existing:
                    raise ExchangeError(f"{collection} 中标识重复：{row['id']}")
                seq = self._next_seq()
                self._db.execute(
                    "INSERT INTO records (collection, id, body, seq) VALUES (?,?,?,?)",
                    (collection, row["id"], body, seq),
                )
                self._db.execute(
                    "UPDATE meta SET value=? WHERE key='version'", (str(seq),)
                )
                if commit:
                    self._commit()
            except Exception:
                if commit:
                    self._rollback()
                raise

    def update_record(self, collection: str, row: dict) -> None:
        """按来源标识更新一条记录，用于买方履约、责任关闭等状态变化。"""
        if collection not in COLLECTIONS:
            raise ExchangeError(f"未知集合：{collection}")
        if not isinstance(row, dict) or "id" not in row:
            raise ExchangeError("记录必须带 id")
        body = json.dumps(row, ensure_ascii=False, sort_keys=True)
        with self._lock:
            if not self._exists(collection, row["id"]):
                raise ExchangeError(f"{collection} 中不存在：{row['id']}")
            self._begin()
            try:
                self._db.execute(
                    "UPDATE records SET body=? WHERE collection=? AND id=?",
                    (body, collection, row["id"]),
                )
                self._db.execute(
                    "UPDATE meta SET value=? WHERE key='version'", (str(self.version + 1),)
                )
                self._commit()
            except Exception:
                self._rollback()
                raise

    def _begin(self) -> None:
        if self._depth == 0:
            self._db.execute("BEGIN IMMEDIATE")
        self._depth += 1

    def _commit(self) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._db.execute("COMMIT")

    def _rollback(self) -> None:
        if self._depth > 0:
            self._depth -= 1
        if self._depth == 0:
            self._db.execute("ROLLBACK")

    def _next_seq(self) -> int:
        row = self._db.execute("SELECT COALESCE(MAX(seq),0)+1 AS n FROM records").fetchone()
        return int(row["n"])

    def _bump_version(self) -> None:
        current = self.version
        self._db.execute(
            "UPDATE meta SET value=? WHERE key='version'", (str(current + 1),)
        )

    @property
    def version(self) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT value FROM meta WHERE key='version'"
            ).fetchone()
            return int(row["value"])

    def rows(self, collection: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT body FROM records WHERE collection=? ORDER BY seq", (collection,)
            ).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def book(self) -> Book:
        with self._lock:
            book = Book()
            for collection in COLLECTIONS:
                for row in self.rows(collection):
                    book.add(collection, row)
            book.check_references()
            return book

    def peer_facts(self) -> dict:
        with self._lock:
            records = self._db.execute("SELECT kind, key, body FROM peer_facts").fetchall()
        facts: dict[str, dict] = {"claims": {}, "endorsements": {}}
        for row in records:
            facts.setdefault(row["kind"], {})[row["key"]] = json.loads(row["body"])
        return facts

    def save_peer_fact(self, kind: str, key: str, body: dict) -> None:
        with self._lock:
            self._begin()
            try:
                self._db.execute(
                    "INSERT INTO peer_facts (kind, key, body) VALUES (?,?,?) "
                    "ON CONFLICT(kind, key) DO UPDATE SET body=excluded.body",
                    (kind, key, json.dumps(body, ensure_ascii=False, sort_keys=True)),
                )
                self._db.execute(
                    "UPDATE meta SET value=? WHERE key='version'", (str(self.version + 1),)
                )
                self._commit()
            except Exception:
                self._rollback()
                raise
    # ---------------------------------------------------------------- 签准
    def record_decision(self, release_id: str, approved: bool, body: dict) -> int:
        version = self.version
        with self._lock:
            self._begin()
            try:
                self._db.execute(
                    "INSERT INTO decisions (release_id, version, approved, body, at) "
                    "VALUES (?,?,?,?,?)",
                    (
                        release_id,
                        version,
                        1 if approved else 0,
                        json.dumps(body, ensure_ascii=False, sort_keys=True),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
                self._commit()
            except Exception:
                self._rollback()
                raise
        return version

    def latest_decision(self, release_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT seq, version, approved, body, at FROM decisions "
                "WHERE release_id=? ORDER BY seq DESC LIMIT 1",
                (release_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "release": release_id,
            "version": row["version"],
            "approved": bool(row["approved"]),
            "at": row["at"],
            "decision": json.loads(row["body"]),
            "current": row["version"] == self.version,
        }

    @contextmanager
    def transaction(self):
        """需要跨读写的复合判断使用同一事务。"""
        with self._lock:
            self._begin()
            try:
                yield self
                self._commit()
            except Exception:
                self._rollback()
                raise
