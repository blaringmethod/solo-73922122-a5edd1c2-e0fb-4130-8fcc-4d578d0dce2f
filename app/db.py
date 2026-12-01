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
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
        if _migrate(conn):
            # 旧库首次启动：全量整理——重判所有记录的有效标记，
            # 并同步重算全部比较结果，整理完成后再开始服务。
            from .logic import full_revalidate_all, run_recalc

            with conn:
                full_revalidate_all(conn)
                enqueue_recalc(conn, force=True)
            job = conn.execute(
                "SELECT id FROM recalc_job WHERE status='PENDING' "
                "ORDER BY id LIMIT 1"
            ).fetchone()
            if job is not None:
                run_recalc(conn, job["id"])
    finally:
        conn.close()


def _migrate(conn):
    """老库结构升级。返回 True 表示发生了迁移（需要全量整理）。"""
    cols = [
        r["name"]
        for r in conn.execute("PRAGMA table_info(sniff)").fetchall()
    ]
    if "valid" in cols:
        return False
    # 旧库补有效标记列（默认先全部标有效，随后全量重判纠正）
    conn.execute(
        "ALTER TABLE sniff ADD COLUMN valid INTEGER NOT NULL DEFAULT 1"
    )
    conn.commit()
    return True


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
