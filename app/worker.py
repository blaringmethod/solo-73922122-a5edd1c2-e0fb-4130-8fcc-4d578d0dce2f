"""后台重算线程：串行处理 PENDING 任务。"""
import threading
import time

from .db import open_conn, write_lock
from .logic import run_recalc


class RecalcWorker:
    def __init__(self, db_path, delay_seconds=0.0, poll_interval=0.2):
        # delay_seconds: 每次重算前的模拟耗时，用来演示重算期间仍可记分
        self.db_path = db_path
        self.delay_seconds = delay_seconds
        self.poll_interval = poll_interval
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._loop, name="recalc-worker", daemon=True
        )
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self):
        while not self._stop.is_set():
            conn = open_conn(self.db_path)
            try:
                job = conn.execute(
                    "SELECT id FROM recalc_job WHERE status='PENDING' "
                    "ORDER BY id LIMIT 1"
                ).fetchone()
                if job is None:
                    self._stop.wait(self.poll_interval)
                    continue
                # 模拟重算耗时：sleep 发生在写锁之外，期间请求照常记分
                if self.delay_seconds:
                    if self._stop.wait(self.delay_seconds):
                        return
                with write_lock:
                    try:
                        run_recalc(conn, job["id"])
                    except Exception as exc:  # 任务失败不杀死线程
                        with conn:
                            conn.execute(
                                "UPDATE recalc_job SET status='FAILED', "
                                "finished_at=datetime('now'), error=? WHERE id=?",
                                (str(exc), job["id"]),
                            )
            finally:
                conn.close()
