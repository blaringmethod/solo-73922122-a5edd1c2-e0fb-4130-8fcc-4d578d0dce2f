"""纯领域逻辑：余味作废判定、快照哈希、比较结果计算与重算。

作废规则（按轮、按人）：
  某笔试闻 (judge, sample X, minute t) 若存在该 judge 在本轮的另一笔
  试闻 (sample Y, minute t0)，满足 t0 < t 且 t < t0 + Y.散味时长，
  则闻 X 时 Y 的余味未散，本笔分数作废。
  - 只看"别的样品"Y（Y 与 X 相同不算）；
  - 边界 t == t0 + 散味时长 视为余味刚好散净，有效；
  - 作废的记录本身仍留余味，同样参与后续判定。
"""
import hashlib
import json


def compute_snapshot_hash(conn):
    """当前全部基础数据（样品/轮/试闻）的确定性哈希。"""
    payload = {
        "samples": [
            (r["id"], r["name"], r["dissipation_minutes"], r["is_distractor"])
            for r in conn.execute(
                "SELECT id, name, dissipation_minutes, is_distractor "
                "FROM sample ORDER BY id"
            )
        ],
        "rounds": [
            (r["id"], r["name"], r["sample_a_id"], r["sample_b_id"])
            for r in conn.execute(
                "SELECT id, name, sample_a_id, sample_b_id FROM round ORDER BY id"
            )
        ],
        "sniffs": [
            (r["id"], r["round_id"], r["judge"], r["sample_id"],
             r["sniff_minute"], r["score"])
            for r in conn.execute(
                "SELECT id, round_id, judge, sample_id, sniff_minute, score "
                "FROM sniff ORDER BY id"
            )
        ],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def judge_valid_sniff_ids(conn, round_id, judge):
    """返回该人在本轮有效试闻记录的 id 集合。"""
    rows = conn.execute(
        """
        SELECT s.id, s.sample_id, s.sniff_minute, sa.dissipation_minutes
        FROM sniff s JOIN sample sa ON sa.id = s.sample_id
        WHERE s.round_id = ? AND s.judge = ?
        ORDER BY s.sniff_minute, s.id
        """,
        (round_id, judge),
    ).fetchall()

    valid = set()
    for row in rows:
        contaminated = False
        for earlier in rows:
            if earlier["id"] == row["id"]:
                continue
            if earlier["sample_id"] == row["sample_id"]:
                continue  # 同一样品的余味不算串味
            if earlier["sniff_minute"] >= row["sniff_minute"]:
                continue
            # 闻当前样品时，早前别的样品余味尚未散净
            if row["sniff_minute"] < earlier["sniff_minute"] + earlier["dissipation_minutes"]:
                contaminated = True
                break
        if not contaminated:
            valid.add(row["id"])
    return valid


def compute_round(conn, rnd, valid_ids_by_judge):
    """计算一轮的比较结果。

    同一人两款都有有效分时才可计入；每款取该人最近（分钟最大）的有效分。
    分差 = A 最近有效分 - B 最近有效分，再对所有可计的人取均值。
    """
    sample_a, sample_b = rnd["sample_a_id"], rnd["sample_b_id"]
    per_judge = {}
    judges = [
        r["judge"]
        for r in conn.execute(
            "SELECT DISTINCT judge FROM sniff WHERE round_id = ? ORDER BY judge",
            (rnd["id"],),
        )
    ]
    for judge in judges:
        valid_ids = valid_ids_by_judge.get(judge, set())
        if not valid_ids:
            continue
        placeholders = ",".join("?" for _ in valid_ids)
        rows = conn.execute(
            f"""
            SELECT sample_id, MAX(sniff_minute) AS minute
            FROM sniff
            WHERE id IN ({placeholders}) AND sample_id IN (?, ?)
            GROUP BY sample_id
            """,
            (*valid_ids, sample_a, sample_b),
        ).fetchall()
        latest_minute = {r["sample_id"]: r["minute"] for r in rows}
        if sample_a not in latest_minute or sample_b not in latest_minute:
            continue  # 两款未都打出有效分，不可计入
        scores = {}
        for sid, minute in latest_minute.items():
            score_row = conn.execute(
                "SELECT score FROM sniff WHERE round_id = ? AND judge = ? "
                "AND sample_id = ? AND sniff_minute = ?",
                (rnd["id"], judge, sid, minute),
            ).fetchone()
            scores[sid] = score_row["score"]
        diff = scores[sample_a] - scores[sample_b]
        per_judge[judge] = {
            "score_a": scores[sample_a],
            "score_b": scores[sample_b],
            "diff": diff,
        }

    judges_json = json.dumps(per_judge, ensure_ascii=False, sort_keys=True)
    if per_judge:
        mean_diff = sum(v["diff"] for v in per_judge.values()) / len(per_judge)
    else:
        mean_diff = None
    return {
        "round_id": rnd["id"],
        "sample_a_id": sample_a,
        "sample_b_id": sample_b,
        "judge_count": len(per_judge),
        "mean_diff": mean_diff,
        "judges_json": judges_json,
    }


def run_recalc(conn, job_id, delay_seconds=0.0):
    """执行一次重算。delay 用于模拟耗时，演示"重算期间仍可记分"。

    整个计算在一个写事务内完成：先抢 RUNNING，提交时统一写结果，
    保证 round_result 里的快照哈希与行内容严格一致。
    """
    import time

    if delay_seconds:
        time.sleep(delay_seconds)

    with conn:  # 写事务
        job = conn.execute(
            "SELECT * FROM recalc_job WHERE id = ?", (job_id,)
        ).fetchone()
        if job is None or job["status"] != "PENDING":
            return  # 任务已被处理或不存在
        conn.execute(
            "UPDATE recalc_job SET status='RUNNING', started_at=datetime('now') "
            "WHERE id=?",
            (job_id,),
        )

        rounds = conn.execute("SELECT * FROM round ORDER BY id").fetchall()
        results = []
        for rnd in rounds:
            judges = [
                r["judge"]
                for r in conn.execute(
                    "SELECT DISTINCT judge FROM sniff WHERE round_id=? ORDER BY judge",
                    (rnd["id"],),
                )
            ]
            valid_map = {
                judge: judge_valid_sniff_ids(conn, rnd["id"], judge)
                for judge in judges
            }
            results.append(compute_round(conn, rnd, valid_map))

        snapshot_hash = compute_snapshot_hash(conn)
        for res in results:
            conn.execute(
                """
                INSERT INTO round_result
                    (round_id, job_id, snapshot_hash, sample_a_id, sample_b_id,
                     judge_count, mean_diff, judges_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    res["round_id"], job_id, snapshot_hash,
                    res["sample_a_id"], res["sample_b_id"],
                    res["judge_count"], res["mean_diff"], res["judges_json"],
                ),
            )
        conn.execute(
            "UPDATE recalc_job SET status='DONE', finished_at=datetime('now'), "
            "snapshot_hash=? WHERE id=?",
            (snapshot_hash, job_id),
        )
