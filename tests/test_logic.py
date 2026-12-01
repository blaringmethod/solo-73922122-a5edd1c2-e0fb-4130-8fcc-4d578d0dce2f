"""领域逻辑单元测试：直接打 SQLite + app.logic，不依赖网络。

运行：PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_logic -v
"""
import os
import tempfile
import unittest

from app.db import enqueue_recalc, init_db, open_conn
from app.logic import (
    compute_snapshot_hash, judge_valid_sniff_ids, run_recalc,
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

    def sniff(self, judge, sample_id, minute, score):
        self.conn.execute(
            "INSERT INTO sniff (round_id, judge, sample_id, sniff_minute, score) "
            "VALUES (1, ?, ?, ?, ?)",
            (judge, sample_id, minute, score),
        )
        self.conn.commit()

    def result_map(self):
        self.conn.execute("DELETE FROM round_result")
        run_recalc(self.conn, job_id=self._new_job())
        row = self.conn.execute("SELECT * FROM round_result WHERE round_id=1").fetchone()
        import json
        return row, json.loads(row["judges_json"])

    def _new_job(self):
        cur = self.conn.execute("INSERT INTO recalc_job (status) VALUES ('PENDING')")
        self.conn.commit()
        return cur.lastrowid

    # ---------- 余味作废判定 ----------
    def test_contaminated_score_void_but_still_lingers(self):
        # 张三：t=0 闻 A；t=5 闻 B（A 余味未散，作废）；B 自己 t=5 仍留余味
        self.sniff("张三", 1, 0, 80)
        self.sniff("张三", 2, 5, 30)
        # t=10 再闻 A：B 余味 [5,10)，t=10 边界刚好散净 → 有效
        self.sniff("张三", 1, 10, 90)
        valid = judge_valid_sniff_ids(self.conn, 1, "张三")
        rows = self.conn.execute(
            "SELECT id, sample_id, sniff_minute FROM sniff ORDER BY id"
        ).fetchall()
        by_key = {(r["sample_id"], r["sniff_minute"]): r["id"] for r in rows}
        self.assertIn(by_key[(1, 0)], valid)
        self.assertNotIn(by_key[(2, 5)], valid)   # 串味作废
        self.assertIn(by_key[(1, 10)], valid)      # 边界分钟有效

    def test_distractor_contaminates_too(self):
        # 干扰样 D 散味 2 分钟：t=0 闻 D，t=1 闻 A → A 作废
        self.sniff("李四", 3, 0, 10)
        self.sniff("李四", 1, 1, 70)
        valid = judge_valid_sniff_ids(self.conn, 1, "李四")
        rows = self.conn.execute("SELECT id, sample_id FROM sniff ORDER BY id").fetchall()
        d_id = next(r["id"] for r in rows if r["sample_id"] == 3)
        a_id = next(r["id"] for r in rows if r["sample_id"] == 1)
        self.assertIn(d_id, valid)
        self.assertNotIn(a_id, valid)

    def test_same_sample_lingering_not_contamination(self):
        # 同样品多次闻不算串味，全部有效
        self.sniff("王五", 1, 0, 50)
        self.sniff("王五", 1, 3, 60)
        valid = judge_valid_sniff_ids(self.conn, 1, "王五")
        self.assertEqual(len(valid), 2)

    def test_judge_isolation(self):
        # 张三的余味不影响李四
        self.sniff("张三", 1, 0, 50)
        self.sniff("李四", 2, 1, 60)
        valid_z = judge_valid_sniff_ids(self.conn, 1, "张三")
        valid_l = judge_valid_sniff_ids(self.conn, 1, "李四")
        self.assertEqual(len(valid_z), 1)
        self.assertEqual(len(valid_l), 1)

    # ---------- 比较口径 ----------
    def test_comparison_uses_latest_valid_and_mean(self):
        # 张三：A 两次（取最近 t=10 的 75），B 一次 65 → diff +10
        self.sniff("张三", 1, 0, 80)
        self.sniff("张三", 1, 10, 75)
        self.sniff("张三", 2, 20, 65)
        # 李四：A 50，B 在 t=10（A 余味 [0,10) 边界散净）80 → diff -30
        self.sniff("李四", 1, 0, 50)
        self.sniff("李四", 2, 10, 80)
        row, judges = self.result_map()
        self.assertEqual(row["judge_count"], 2)
        self.assertAlmostEqual(row["mean_diff"], -10.0)
        self.assertEqual(judges["张三"], {"score_a": 75, "score_b": 65, "diff": 10})
        self.assertEqual(judges["李四"], {"score_a": 50, "score_b": 80, "diff": -30})

    def test_judge_missing_one_side_excluded(self):
        # 张三只闻了 A，不计入；李四两款都闻（B 在 t=10 避开 A 余味）
        self.sniff("张三", 1, 0, 80)
        self.sniff("李四", 1, 0, 50)
        self.sniff("李四", 2, 10, 70)
        row, judges = self.result_map()
        self.assertEqual(row["judge_count"], 1)
        self.assertIn("李四", judges)
        self.assertNotIn("张三", judges)
        self.assertAlmostEqual(row["mean_diff"], -20.0)

    def test_no_comparable_judge_prompt_state(self):
        self.sniff("张三", 1, 0, 80)  # 只有一款
        row, judges = self.result_map()
        self.assertEqual(row["judge_count"], 0)
        self.assertIsNone(row["mean_diff"])
        self.assertEqual(judges, {})

    def test_only_valid_scores_count(self):
        # 张三 B 的分被 A 余味作废 → 张三不可计入
        self.sniff("张三", 1, 0, 80)
        self.sniff("张三", 2, 3, 90)   # 3 < 0+10，作废
        row, judges = self.result_map()
        self.assertEqual(row["judge_count"], 0)

    # ---------- 迟补/更正撤下旧结果、快照一致性 ----------
    def test_late_entry_withdraws_old_result_and_recomputes(self):
        self.sniff("李四", 1, 0, 50)
        self.sniff("李四", 2, 10, 70)
        row_before, _ = self.result_map()
        self.assertEqual(row_before["judge_count"], 1)
        hash_before = compute_snapshot_hash(self.conn)

        # 迟补张三的两笔 → 旧结果应被撤下
        with self.conn:
            self.conn.execute(
                "INSERT INTO sniff (round_id, judge, sample_id, sniff_minute, score) "
                "VALUES (1, '张三', 1, 0, 90), (1, '张三', 2, 15, 80)"
            )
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
        self.sniff("李四", 1, 0, 50)
        self.sniff("李四", 2, 10, 70)
        row, _ = self.result_map()
        self.assertAlmostEqual(row["mean_diff"], -20.0)

        with self.conn:
            self.conn.execute(
                "UPDATE sniff SET score=30 WHERE judge='李四' AND sample_id=2"
            )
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
        import sqlite3
        self.sniff("张三", 1, 0, 50)
        with self.assertRaises(sqlite3.IntegrityError):
            self.sniff("张三", 2, 0, 60)  # 同人同分钟换样品也不行

    def test_same_minute_allowed_for_different_judge(self):
        self.sniff("张三", 1, 0, 50)
        self.sniff("李四", 1, 0, 60)  # 不冲突
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) c FROM sniff").fetchone()["c"], 2
        )


if __name__ == "__main__":
    unittest.main()
