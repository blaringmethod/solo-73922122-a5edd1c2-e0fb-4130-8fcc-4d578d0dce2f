"""领域逻辑单元测试：直接打 SQLite + app.logic，不依赖网络。

运行：PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_logic -v

覆盖：余味作废规则、持久化有效标记的增量维护（补记/更正/删除）、
最近有效分回退、换试闻人双边更新、保存被退回照旧、
增量重判范围、旧库首次启动全量整理。
"""
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from app import logic
from app.db import enqueue_recalc, init_db, open_conn
from app.logic import (
    apply_sniff_change, compute_snapshot_hash, full_revalidate_all,
    judge_valid_sniff_ids, run_recalc,
)


class PerfumeLogicTest(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        init_db(self.db_path)
        self.conn = open_conn(self.db_path)
        # A 散味 10 分钟，B 散味 5 分钟，D 干扰样散味 2 分钟
        self.conn.execute(
            "INSERT INTO sample (name, dissipation_minutes, is_distractor) VALUES "
            "('A', 10, 0), ('B', 5, 0), ('D', 2, 1)"
        )
        self.conn.execute(
            "INSERT INTO round (name, sample_a_id, sample_b_id) VALUES "
            "('R1', 1, 2)"
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    # ----------  helpers：模拟路由的保存路径（数据改动 + 增量重判） ----------
    def add_sniff(self, judge, sample_id, minute, score, round_id=1):
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO sniff (round_id, judge, sample_id, sniff_minute, score) "
                "VALUES (?, ?, ?, ?, ?)",
                (round_id, judge, sample_id, minute, score),
            )
            new = self.conn.execute(
                "SELECT * FROM sniff WHERE id=?", (cur.lastrowid,)
            ).fetchone()
            apply_sniff_change(self.conn, old=None, new=new)
        return cur.lastrowid

    def edit_sniff(self, sniff_id, judge, sample_id, minute, score):
        with self.conn:
            old = self.conn.execute(
                "SELECT * FROM sniff WHERE id=?", (sniff_id,)
            ).fetchone()
            self.conn.execute(
                "UPDATE sniff SET judge=?, sample_id=?, sniff_minute=?, score=? "
                "WHERE id=?",
                (judge, sample_id, minute, score, sniff_id),
            )
            new = self.conn.execute(
                "SELECT * FROM sniff WHERE id=?", (sniff_id,)
            ).fetchone()
            apply_sniff_change(self.conn, old=old, new=new)

    def delete_sniff(self, sniff_id):
        with self.conn:
            old = self.conn.execute(
                "SELECT * FROM sniff WHERE id=?", (sniff_id,)
            ).fetchone()
            self.conn.execute("DELETE FROM sniff WHERE id=?", (sniff_id,))
            apply_sniff_change(self.conn, old=old, new=None)

    def valid_flag(self, judge, sample_id, minute):
        row = self.conn.execute(
            "SELECT valid FROM sniff WHERE judge=? AND sample_id=? AND sniff_minute=?",
            (judge, sample_id, minute),
        ).fetchone()
        return row["valid"] if row else None

    def all_flags(self):
        return {
            (r["judge"], r["sample_id"], r["sniff_minute"]): r["valid"]
            for r in self.conn.execute(
                "SELECT judge, sample_id, sniff_minute, valid FROM sniff"
            )
        }

    def result_map(self):
        self.conn.execute("DELETE FROM round_result")
        run_recalc(self.conn, job_id=self._new_job())
        row = self.conn.execute(
            "SELECT * FROM round_result WHERE round_id=1"
        ).fetchone()
        return row, json.loads(row["judges_json"])

    def _new_job(self):
        cur = self.conn.execute("INSERT INTO recalc_job (status) VALUES ('PENDING')")
        self.conn.commit()
        return cur.lastrowid

    # ---------- 余味作废判定（持久化标记） ----------
    def test_contaminated_score_void_but_still_lingers(self):
        # 张三：t=0 闻 A；t=5 闻 B（A 余味未散，作废）；B 自己 t=5 仍留余味
        self.add_sniff("张三", 1, 0, 80)
        self.add_sniff("张三", 2, 5, 30)
        # t=10 再闻 A：B 余味 [5,10)，t=10 边界刚好散净 → 有效
        self.add_sniff("张三", 1, 10, 90)
        self.assertEqual(self.valid_flag("张三", 1, 0), 1)
        self.assertEqual(self.valid_flag("张三", 2, 5), 0)   # 串味作废
        self.assertEqual(self.valid_flag("张三", 1, 10), 1)  # 边界分钟有效

    def test_voided_record_still_lingers(self):
        # 作废的 B@5 仍留余味 [5,10)，其窗口内的 D@7 也作废
        self.add_sniff("张三", 1, 0, 80)
        self.add_sniff("张三", 2, 5, 30)   # 被 A@0 作废
        self.add_sniff("张三", 3, 7, 10)   # 被作废的 B@5 的余味作废
        self.assertEqual(self.valid_flag("张三", 2, 5), 0)
        self.assertEqual(self.valid_flag("张三", 3, 7), 0)

    def test_distractor_contaminates_too(self):
        # 干扰样 D 散味 2 分钟：t=0 闻 D，t=1 闻 A → A 作废
        self.add_sniff("李四", 3, 0, 10)
        self.add_sniff("李四", 1, 1, 70)
        self.assertEqual(self.valid_flag("李四", 3, 0), 1)
        self.assertEqual(self.valid_flag("李四", 1, 1), 0)

    def test_same_sample_lingering_not_contamination(self):
        # 同样品多次闻不算串味，全部有效
        self.add_sniff("王五", 1, 0, 50)
        self.add_sniff("王五", 1, 3, 60)
        self.assertEqual(self.valid_flag("王五", 1, 0), 1)
        self.assertEqual(self.valid_flag("王五", 1, 3), 1)

    def test_judge_isolation(self):
        # 张三的余味不影响李四
        self.add_sniff("张三", 1, 0, 50)
        self.add_sniff("李四", 2, 1, 60)
        self.assertEqual(self.valid_flag("张三", 1, 0), 1)
        self.assertEqual(self.valid_flag("李四", 2, 1), 1)

    # ---------- 比较口径 ----------
    def test_comparison_uses_latest_valid_and_mean(self):
        # 张三：A 两次（取最近 t=10 的 75），B 一次 65 → diff +10
        self.add_sniff("张三", 1, 0, 80)
        self.add_sniff("张三", 1, 10, 75)
        self.add_sniff("张三", 2, 20, 65)
        # 李四：A 50，B 在 t=10（A 余味 [0,10) 边界散净）80 → diff -30
        self.add_sniff("李四", 1, 0, 50)
        self.add_sniff("李四", 2, 10, 80)
        row, judges = self.result_map()
        self.assertEqual(row["judge_count"], 2)
        self.assertAlmostEqual(row["mean_diff"], -10.0)
        self.assertEqual(judges["张三"], {"score_a": 75, "score_b": 65, "diff": 10})
        self.assertEqual(judges["李四"], {"score_a": 50, "score_b": 80, "diff": -30})

    def test_judge_missing_one_side_excluded(self):
        # 张三只闻了 A，不计入；李四两款都闻（B 在 t=10 避开 A 余味）
        self.add_sniff("张三", 1, 0, 80)
        self.add_sniff("李四", 1, 0, 50)
        self.add_sniff("李四", 2, 10, 70)
        row, judges = self.result_map()
        self.assertEqual(row["judge_count"], 1)
        self.assertIn("李四", judges)
        self.assertNotIn("张三", judges)
        self.assertAlmostEqual(row["mean_diff"], -20.0)

    def test_no_comparable_judge_prompt_state(self):
        self.add_sniff("张三", 1, 0, 80)  # 只有一款
        row, judges = self.result_map()
        self.assertEqual(row["judge_count"], 0)
        self.assertIsNone(row["mean_diff"])
        self.assertEqual(judges, {})

    def test_only_valid_scores_count(self):
        # 张三 B 的分被 A 余味作废 → 张三不可计入
        self.add_sniff("张三", 1, 0, 80)
        self.add_sniff("张三", 2, 3, 90)   # 3 < 0+10，作废
        row, judges = self.result_map()
        self.assertEqual(row["judge_count"], 0)

    # ---------- 移走一笔干扰样：被作废的分数恢复 ----------
    def test_delete_distractor_restores_validity(self):
        # 李四：D@0（干扰样，散味 2）→ A@1 被作废；B@12 有效
        d_id = self.add_sniff("李四", 3, 0, 10)
        self.add_sniff("李四", 1, 1, 70)
        self.add_sniff("李四", 2, 12, 60)
        self.assertEqual(self.valid_flag("李四", 1, 1), 0)
        row, _ = self.result_map()
        self.assertEqual(row["judge_count"], 0)  # A 无有效分，不可比

        # 移走干扰样这笔 → A@1 恢复有效，李四可比：70-60=+10
        self.delete_sniff(d_id)
        self.assertEqual(self.valid_flag("李四", 1, 1), 1)
        self.assertEqual(self.valid_flag("李四", 2, 12), 1)
        row, judges = self.result_map()
        self.assertEqual(row["judge_count"], 1)
        self.assertEqual(judges["李四"], {"score_a": 70, "score_b": 60, "diff": 10})
        self.assertAlmostEqual(row["mean_diff"], 10.0)

    # ---------- 最近有效分回退（直接查询，不逐笔倒查） ----------
    def test_latest_valid_fallback_on_delete(self):
        # 张三 A 两次有效：t=0 → 80，t=10 → 75；B@20=65 → diff +10
        self.add_sniff("张三", 1, 0, 80)
        a10 = self.add_sniff("张三", 1, 10, 75)
        self.add_sniff("张三", 2, 20, 65)
        row, judges = self.result_map()
        self.assertEqual(judges["张三"]["score_a"], 75)

        # 删除最近有效分 → 直接回退到更早的有效分 80
        self.delete_sniff(a10)
        row, judges = self.result_map()
        self.assertEqual(judges["张三"]["score_a"], 80)
        self.assertEqual(judges["张三"]["diff"], 15)

    def test_latest_valid_fallback_on_edit(self):
        # 张三 A 两次有效：t=0 → 80，t=10 → 75；B@20=65
        self.add_sniff("张三", 1, 0, 80)
        a10 = self.add_sniff("张三", 1, 10, 75)
        self.add_sniff("张三", 2, 20, 65)
        row, judges = self.result_map()
        self.assertEqual(judges["张三"]["diff"], 10)

        # 更正 A@10 → 移到 t=21，落入 B@20 余味窗口 [20,25) → 作废
        # 比较直接回退到更早的有效分 A@0=80
        self.edit_sniff(a10, "张三", 1, 21, 75)
        self.assertEqual(self.valid_flag("张三", 1, 21), 0)
        row, judges = self.result_map()
        self.assertEqual(judges["张三"]["score_a"], 80)
        self.assertEqual(judges["张三"]["diff"], 15)

    def test_all_scores_voided_judge_excluded(self):
        # 唯一有效分被更正作废且没有更早有效分 → 该评委不参加比较
        self.add_sniff("张三", 1, 0, 80)
        b5 = self.add_sniff("张三", 2, 5, 30)  # 已被 A@0 作废
        self.add_sniff("李四", 1, 0, 50)
        self.add_sniff("李四", 2, 10, 70)
        # 把张三的 A@0 移到 B@5 的余味窗口 [5,10) 内 → 也作废
        self.edit_sniff(self._sniff_id("张三", 1, 0), "张三", 1, 6, 80)
        row, judges = self.result_map()
        self.assertNotIn("张三", judges)  # 没有有效分，不参加比较
        self.assertEqual(row["judge_count"], 1)
        self.assertIn("李四", judges)

    def _sniff_id(self, judge, sample_id, minute):
        return self.conn.execute(
            "SELECT id FROM sniff WHERE judge=? AND sample_id=? AND sniff_minute=?",
            (judge, sample_id, minute),
        ).fetchone()["id"]

    # ---------- 换了试闻人：两人都按各自受影响时段更新 ----------
    def test_judge_change_updates_both_sides(self):
        # 张三：D@0（散味 2）使 A@1 作废；李四：A@1 本来有效
        d_id = self.add_sniff("张三", 3, 0, 10)
        self.add_sniff("张三", 1, 1, 70)
        self.add_sniff("李四", 1, 1, 60)
        self.assertEqual(self.valid_flag("张三", 1, 1), 0)
        self.assertEqual(self.valid_flag("李四", 1, 1), 1)

        # 把 D@0 改到李四名下：张三的 A@1 恢复，李四的 A@1 被 D 余味作废
        self.edit_sniff(d_id, "李四", 3, 0, 10)
        self.assertEqual(self.valid_flag("张三", 1, 1), 1)
        self.assertEqual(self.valid_flag("李四", 1, 1), 0)
        self.assertEqual(self.valid_flag("李四", 3, 0), 1)  # D 自己仍有效

    # ---------- 保存被退回：原标记和比较照旧 ----------
    def test_rejected_save_keeps_flags_and_results(self):
        self.add_sniff("张三", 1, 0, 80)
        self.add_sniff("张三", 2, 10, 70)
        row, _ = self.result_map()
        self.assertEqual(row["judge_count"], 1)
        flags_before = self.all_flags()
        results_before = self.conn.execute(
            "SELECT COUNT(*) c FROM round_result"
        ).fetchone()["c"]

        # 同人同分钟再记一笔 → 唯一约束拒绝，事务回滚
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_sniff("张三", 2, 0, 60)

        # 原标记和比较照旧
        self.assertEqual(self.all_flags(), flags_before)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) c FROM round_result").fetchone()["c"],
            results_before,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) c FROM sniff").fetchone()["c"], 2
        )

    # ---------- 增量重判范围：只动受影响的记录 ----------
    def test_incremental_rejudge_scope(self):
        id_a0 = self.add_sniff("张三", 1, 0, 80)   # 余味窗口 (0,10)
        id_a30 = self.add_sniff("张三", 1, 30, 85)

        calls = []
        real = logic.revalidate_sniff

        def spy(conn, sniff_id):
            calls.append(sniff_id)
            return real(conn, sniff_id)

        with mock.patch.object(logic, "revalidate_sniff", spy):
            # 补记 D@12（散味 2，窗口 (12,14) 内无其他记录）→ 只重判自己
            id_d = self.add_sniff("张三", 3, 12, 10)
            self.assertEqual(set(calls), {id_d})
            calls.clear()

            # 补记 B@13：落在 D@12 窗口内 → 重判自己（被 D 波及），不碰别人
            id_b13 = self.add_sniff("张三", 2, 13, 60)
            self.assertEqual(set(calls), {id_b13})
            self.assertEqual(self.valid_flag("张三", 2, 13), 0)
            calls.clear()

            # 更正 D@12 → t=20：原先窗口 (12,14) 波及 B@13，新窗口 (20,22) 无记录
            self.edit_sniff(id_d, "张三", 3, 20, 10)
            self.assertEqual(set(calls), {id_d, id_b13})
            self.assertEqual(self.valid_flag("张三", 2, 13), 1)  # 脱离余味恢复

        # 远离窗口的记录从未被重判
        self.assertNotIn(id_a0, calls)
        self.assertNotIn(id_a30, calls)

    # ---------- 增量维护的标记与全量重判一致 ----------
    def test_incremental_flags_match_full_rejudge(self):
        self.add_sniff("张三", 1, 0, 80)
        self.add_sniff("张三", 2, 5, 30)
        a10 = self.add_sniff("张三", 1, 10, 90)
        d_id = self.add_sniff("李四", 3, 0, 10)
        self.add_sniff("李四", 1, 1, 70)
        self.add_sniff("李四", 2, 12, 60)
        self.edit_sniff(a10, "张三", 1, 6, 85)   # 移入 B@5 余味窗口 → 作废
        self.delete_sniff(d_id)                  # 李四的 A@1 恢复
        flags_incremental = self.all_flags()

        full_revalidate_all(self.conn)
        self.conn.commit()
        self.assertEqual(self.all_flags(), flags_incremental)

    # ---------- 迟补/更正撤下旧结果、快照一致性 ----------
    def test_late_entry_withdraws_old_result_and_recomputes(self):
        self.add_sniff("李四", 1, 0, 50)
        self.add_sniff("李四", 2, 10, 70)
        row_before, _ = self.result_map()
        self.assertEqual(row_before["judge_count"], 1)
        hash_before = compute_snapshot_hash(self.conn)

        # 迟补张三的两笔 → 旧结果应被撤下
        with self.conn:
            self.add_sniff("张三", 1, 0, 90)
            self.add_sniff("张三", 2, 15, 80)
            enqueue_recalc(self.conn, force=True)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) c FROM round_result").fetchone()["c"], 0
        )
        self.assertNotEqual(compute_snapshot_hash(self.conn), hash_before)

        run_recalc(self.conn, job_id=self._new_job())
        row_after = self.conn.execute(
            "SELECT * FROM round_result WHERE round_id=1"
        ).fetchone()
        self.assertEqual(row_after["judge_count"], 2)

    def test_edit_then_old_snapshot_hidden(self):
        self.add_sniff("李四", 1, 0, 50)
        b10 = self.add_sniff("李四", 2, 10, 70)
        row, _ = self.result_map()
        self.assertAlmostEqual(row["mean_diff"], -20.0)

        with self.conn:
            self.edit_sniff(b10, "李四", 2, 10, 30)
            enqueue_recalc(self.conn, force=True)
        # 重算前：结果表为空（已撤下）
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) c FROM round_result").fetchone()["c"], 0
        )
        run_recalc(self.conn, job_id=self._new_job())
        row2, judges = self.result_map()
        self.assertEqual(judges["李四"]["score_b"], 30)
        self.assertAlmostEqual(row2["mean_diff"], 20.0)

    # ---------- 同一人同一分钟唯一 ----------
    def test_unique_judge_minute_per_round(self):
        self.add_sniff("张三", 1, 0, 50)
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_sniff("张三", 2, 0, 60)  # 同人同分钟换样品也不行

    def test_same_minute_allowed_for_different_judge(self):
        self.add_sniff("张三", 1, 0, 50)
        self.add_sniff("李四", 1, 0, 60)  # 不冲突
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) c FROM sniff").fetchone()["c"], 2
        )


# ---------------------------------------------------------------- 旧库迁移
OLD_SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE sample (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    dissipation_minutes INTEGER NOT NULL CHECK (dissipation_minutes >= 0),
    is_distractor INTEGER NOT NULL DEFAULT 0 CHECK (is_distractor IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE round (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    sample_a_id INTEGER NOT NULL REFERENCES sample(id),
    sample_b_id INTEGER NOT NULL REFERENCES sample(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (sample_a_id <> sample_b_id)
);
-- 旧版试闻表：没有 valid 列
CREATE TABLE sniff (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER NOT NULL REFERENCES round(id) ON DELETE CASCADE,
    judge TEXT NOT NULL,
    sample_id INTEGER NOT NULL REFERENCES sample(id),
    sniff_minute INTEGER NOT NULL CHECK (sniff_minute >= 0),
    score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 100),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (round_id, judge, sniff_minute)
);
CREATE TABLE recalc_job (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'RUNNING', 'DONE', 'FAILED')),
    enqueued_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT,
    finished_at TEXT,
    snapshot_hash TEXT,
    error TEXT
);
CREATE TABLE round_result (
    round_id INTEGER PRIMARY KEY REFERENCES round(id) ON DELETE CASCADE,
    job_id INTEGER NOT NULL REFERENCES recalc_job(id),
    snapshot_hash TEXT NOT NULL,
    sample_a_id INTEGER NOT NULL,
    sample_b_id INTEGER NOT NULL,
    judge_count INTEGER NOT NULL,
    mean_diff REAL,
    judges_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


class MigrationTest(unittest.TestCase):
    """旧库（无 valid 列）首次启动：自动迁移并全量整理。"""

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def test_old_db_first_startup_full_reorganization(self):
        # 造一个旧结构的库，含串味数据
        conn = sqlite3.connect(self.db_path)
        conn.executescript(OLD_SCHEMA_SQL)
        conn.execute(
            "INSERT INTO sample (name, dissipation_minutes, is_distractor) VALUES "
            "('A', 10, 0), ('B', 5, 0), ('D', 2, 1)"
        )
        conn.execute(
            "INSERT INTO round (name, sample_a_id, sample_b_id) VALUES ('R1', 1, 2)"
        )
        conn.execute(
            "INSERT INTO sniff (round_id, judge, sample_id, sniff_minute, score) "
            "VALUES (1, '张三', 1, 0, 80), (1, '张三', 2, 5, 30), "
            "      (1, '李四', 1, 0, 50), (1, '李四', 2, 10, 70)"
        )
        conn.commit()
        conn.close()

        # 首次启动：迁移 + 全量整理
        init_db(self.db_path)

        conn = open_conn(self.db_path)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(sniff)")]
        self.assertIn("valid", cols)
        # 全量重判：张三的 B@5 被 A@0 余味作废，其余有效
        flags = {
            (r["judge"], r["sample_id"], r["sniff_minute"]): r["valid"]
            for r in conn.execute(
                "SELECT judge, sample_id, sniff_minute, valid FROM sniff"
            )
        }
        self.assertEqual(flags[("张三", 2, 5)], 0)
        self.assertEqual(flags[("张三", 1, 0)], 1)
        self.assertEqual(flags[("李四", 1, 0)], 1)
        self.assertEqual(flags[("李四", 2, 10)], 1)
        # 全量重算：只有李四可比（50-70=-20），结果快照与当前数据一致
        row = conn.execute("SELECT * FROM round_result WHERE round_id=1").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["judge_count"], 1)
        self.assertAlmostEqual(row["mean_diff"], -20.0)
        self.assertEqual(row["snapshot_hash"], compute_snapshot_hash(conn))
        job = conn.execute(
            "SELECT * FROM recalc_job ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(job["status"], "DONE")
        conn.close()

    def test_fresh_db_needs_no_reorganization(self):
        init_db(self.db_path)  # 新库：建表即可，不排队任务
        conn = open_conn(self.db_path)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) c FROM recalc_job").fetchone()["c"], 0
        )
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(sniff)")]
        self.assertIn("valid", cols)
        conn.close()

    def test_migrated_db_not_reorganized_again(self):
        init_db(self.db_path)
        conn = open_conn(self.db_path)
        conn.execute(
            "INSERT INTO sample (name, dissipation_minutes, is_distractor) VALUES "
            "('A', 10, 0), ('B', 5, 0)"
        )
        conn.commit()
        conn.close()
        # 再次启动：结构已新，不应触发全量整理（不产生新任务）
        init_db(self.db_path)
        conn = open_conn(self.db_path)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) c FROM recalc_job").fetchone()["c"], 0
        )
        conn.close()


if __name__ == "__main__":
    unittest.main()
