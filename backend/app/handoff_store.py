"""批单交接工作流持久化仓库。

工作流把“运输段 / 批单 / 批单交接回执 / 到达扫描凭据 / 审计事件”保存在
同一份 JSON 聚合文档中，每次变更都在 ``BEGIN IMMEDIATE`` 事务内读-改-写。
FastAPI 的同步端点运行在线程池中，并发请求会被 SQLite 写锁串行化，
因此“加保、撤保、到达扫描同时到达”时存在唯一的提交顺序（线性化），
不会出现同一运输段被两个批单同时记账的情况。

数据库文件与主仓库 ``app.store.store`` 共用 ``WORKBENCH_DB`` 指向的
SQLite 文件，只是额外增加一张 ``handoff_doc`` 表。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.store import store


def now_iso() -> str:
    """服务端记录时间（本地时区，秒级）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def empty_doc() -> dict[str, Any]:
    """一份没有任何交接数据的工作流文档。"""
    return {
        "version": 1,
        # 操作序号：每次公开变更 +1，作为并发提交的线性化次序。
        "seq": 0,
        "canonical_loaded": False,
        "counters": {"segment": 0, "endorsement": 0, "receipt": 0, "scan": 0},
        "segments": [],
        "endorsements": [],
        "receipts": [],
        "scans": [],
        "events": [],
    }


class HandoffStore:
    """单文档聚合仓库；所有写操作通过 :meth:`transaction` 串行提交。"""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else store.path
        self._lock = threading.RLock()
        self._init_table()

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=15)

    def _init_table(self) -> None:
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS handoff_doc ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "doc TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            row = db.execute("SELECT doc FROM handoff_doc WHERE id = 1").fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO handoff_doc (id, doc, updated_at) VALUES (1, ?, ?)",
                    (json.dumps(empty_doc(), ensure_ascii=False), now_iso()),
                )

    def load(self) -> dict[str, Any]:
        with closing(self.connect()) as db:
            row = db.execute("SELECT doc FROM handoff_doc WHERE id = 1").fetchone()
        return json.loads(row[0]) if row else empty_doc()

    @contextmanager
    def transaction(self) -> Iterator[dict[str, Any]]:
        """打开一个立即写事务，把聚合文档交给调用方原地修改，退出时写回。

        调用方抛出异常时事务回滚，文档保持变更前状态。
        """
        with self._lock:
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT doc FROM handoff_doc WHERE id = 1").fetchone()
                doc = json.loads(row[0]) if row else empty_doc()
                yield doc
                db.execute(
                    "UPDATE handoff_doc SET doc = ?, updated_at = ? WHERE id = 1",
                    (json.dumps(doc, ensure_ascii=False), now_iso()),
                )


handoff_store = HandoffStore()
