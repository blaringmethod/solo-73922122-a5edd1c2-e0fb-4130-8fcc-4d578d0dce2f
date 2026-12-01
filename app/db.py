"""SQLite connection helpers and recalc-job enqueueing."""
import sqlite3
import threading

from .schema import SCHEMA_SQL

# 后台重算线程与请求线程共享一个进程，用一把进程内锁串行化写入，
# 配合 WAL/timeout，避免 SQLITE_BUSY。
write_lock = threading.Lock()


def get_db():
    """请求级连接（Flask g 缓存）。"""
    from flask import current_app, g

    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DATABASE"],
            timeout=30,
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        g.db = conn
    return g.db


def close_db(_exc=None):
    from flask import g

    db = g.pop("db", None)
    if db is not None:
        db.close()


def open_conn(db_path):
    """后台线程/测试用的独立连接。"""
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path):
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


def enqueue_recalc(conn, force=False):
    """任何录入/更正/删除后调用：撤下旧结果并排队重算。

    已存在 PENDING/RUNNING 任务时默认不重复排队——那个任务跑完后会按当时
    最新数据计算，天然包含本次改动。force=True 会把未开始的旧任务作废后
    重新排队（测试/手动重算用）。
    """
    conn.execute("DELETE FROM round_result")
    if force:
        conn.execute(
            "UPDATE recalc_job SET status='FAILED', finished_at=datetime('now'), "
            "error='superseded by newer change' WHERE status IN ('PENDING')"
        )
    exists = conn.execute(
        "SELECT 1 FROM recalc_job WHERE status IN ('PENDING', 'RUNNING') LIMIT 1"
    ).fetchone()
    if not exists:
        conn.execute("INSERT INTO recalc_job (status) VALUES ('PENDING')")
