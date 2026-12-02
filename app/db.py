"""SQLite 连接、表结构、事务与历史组键规范化。

写操作在单连接 + 显式 BEGIN IMMEDIATE 事务中完成：
考生记录与受影响的汇总在同一事务内提交，要么一起生效，要么整体回滚，
失败时保留原数据。WAL 模式保证更正期间读请求照常按已提交数据换算。

启动时 init_db 顺带执行幂等的组键规范化迁移：旧库可能因
COMMON_QUESTIONS 题号顺序不同而混有多种写法的组键，迁移把它们统一为
按题号排序的规范形式，同卷、同组、同总分的汇总人数合并计数。
迁移与建表在同一个 BEGIN IMMEDIATE 事务内完成：中断即整体回滚，
原数据卷原样保留，下次启动可直接重试；迁移成功后题号换序重启不再影响分组。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from collections.abc import Iterator

from .config import database_url
from .models import canonicalize_group_key

logger = logging.getLogger(__name__)

_write_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(
        database_url(),
        timeout=30.0,
        isolation_level=None,  # 事务由代码显式控制
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _migrate_group_keys(conn: sqlite3.Connection) -> dict[str, int]:
    """把 examinees / score_summary 中的历史组键统一为规范形式。

    - examinees：group_key 与 common_json 一并改写为规范键；
    - score_summary：按 (卷型, 规范组键, 总分) 重新归并，人数求和，
      旧库混有多种题号顺序时同卷同组同总分的计数合计到一格。
    调用方需保证处于写事务内；键已全部规范时为零改写（幂等）。
    """
    exam_updates = 0
    for row in conn.execute("SELECT exam_id, group_key FROM examinees").fetchall():
        canonical = canonicalize_group_key(row["group_key"])
        if canonical != row["group_key"]:
            conn.execute(
                "UPDATE examinees SET group_key = ?, common_json = ? WHERE exam_id = ?",
                (canonical, canonical, row["exam_id"]),
            )
            exam_updates += 1

    summary_rows = conn.execute(
        "SELECT paper, group_key, total_score, headcount FROM score_summary"
    ).fetchall()
    merged: dict[tuple[str, str, int], int] = {}
    needs_merge = False
    for row in summary_rows:
        canonical = canonicalize_group_key(row["group_key"])
        if canonical != row["group_key"]:
            needs_merge = True
        bucket = (row["paper"], canonical, int(row["total_score"]))
        merged[bucket] = merged.get(bucket, 0) + int(row["headcount"])

    summary_updates = 0
    if needs_merge:
        conn.execute("DELETE FROM score_summary")
        conn.executemany(
            "INSERT INTO score_summary (paper, group_key, total_score, headcount) "
            "VALUES (?, ?, ?, ?)",
            [
                (paper, group_key, total_score, headcount)
                for (paper, group_key, total_score), headcount in sorted(merged.items())
            ],
        )
        summary_updates = len(summary_rows) - len(merged)
    return {"examinees": exam_updates, "summary_rows": summary_updates}


def init_db() -> None:
    """建表 + 组键规范化迁移：幂等，可在同一数据卷上重复执行。

    建表与迁移在同一个 BEGIN IMMEDIATE 事务内提交；任何一步失败整体回滚，
    原数据保持不变，可用原 SQLite 数据卷重启重试。
    """
    with _write_lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS examinees (
                    exam_id       TEXT PRIMARY KEY,
                    paper         TEXT NOT NULL CHECK (paper IN ('A', 'B')),
                    total_score   INTEGER NOT NULL CHECK (total_score BETWEEN 0 AND 150),
                    common_json   TEXT NOT NULL,
                    group_key     TEXT NOT NULL,
                    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                )
                """
            )
            # 汇总：卷型 × 公共题组 × 总分 -> 人数
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS score_summary (
                    paper        TEXT NOT NULL CHECK (paper IN ('A', 'B')),
                    group_key    TEXT NOT NULL,
                    total_score  INTEGER NOT NULL CHECK (total_score BETWEEN 0 AND 150),
                    headcount    INTEGER NOT NULL CHECK (headcount >= 0),
                    PRIMARY KEY (paper, group_key, total_score)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_summary_paper_group "
                "ON score_summary(paper, group_key)"
            )
            migrated = _migrate_group_keys(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.rollback()  # 无活动事务时为安全空操作
            raise
        finally:
            conn.close()
    if migrated["examinees"] or migrated["summary_rows"]:
        logger.info(
            "组键规范化完成：考生记录 %d 条、汇总合并 %d 行",
            migrated["examinees"],
            migrated["summary_rows"],
        )


def get_read_conn() -> sqlite3.Connection:
    """只读连接：每次请求独立连接，只看到已提交的数据。"""
    return _connect()


@contextmanager
def read_tx() -> Iterator[sqlite3.Connection]:
    """只读快照事务：同一请求内的所有查询基于同一份已提交数据。"""
    conn = _connect()
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """串行化的写事务，BEGIN IMMEDIATE 立即拿写锁。"""
    with _write_lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
