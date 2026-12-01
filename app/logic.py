"""纯领域逻辑：余味作废判定、增量重判、快照哈希、比较结果计算与重算。

作废规则（按轮、按人）：
  某笔试闻 (judge, sample X, minute t) 若存在该 judge 在本轮的另一笔
  试闻 (sample Y, minute t0)，满足 t0 < t 且 t < t0 + Y.散味时长，
  则闻 X 时 Y 的余味未散，本笔分数作废。
  - 只看"别的样品"Y（Y 与 X 相同不算）；
  - 边界 t == t0 + 散味时长 视为余味刚好散净，有效；
  - 作废的记录本身仍留余味，同样参与后续判定。

有效标记持久化在 sniff.valid 列：
  - 记录保存（补记/更正/删除）时在同一事务内增量重判，只重判仍在的
    改动记录以及原先或现在余味所波及的同轮同人记录；换了试闻人时，
    新旧两人都按各自受影响的时段更新；
  - 保存被退回（如唯一约束冲突）时整体回滚，原标记照旧；
  - 旧库首次启动时全量整理（重判所有记录）。
成对比较取分与试闻表标记同源，都读 sniff.valid。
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


# ---------------------------------------------------------------- 作废判定
def judge_valid_sniff_ids(conn, round_id, judge):
    """返回该人在本轮有效试闻记录的 id 集合（全量判定，供旧库整理用）。"""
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


def revalidate_sniff(conn, sniff_id):
    """重判一笔试闻的有效标记：直接查询是否存在未散净的异样余味。

    余味判定与记录本身的有效/作废无关——作废记录同样留下余味。
    """
    row = conn.execute("SELECT * FROM sniff WHERE id = ?", (sniff_id,)).fetchone()
    if row is None:
        return  # 记录已不存在（如先改后删），无需重判
    hit = conn.execute(
        """
        SELECT 1 FROM sniff x JOIN sample sa ON sa.id = x.sample_id
        WHERE x.round_id = ? AND x.judge = ? AND x.id <> ?
          AND x.sample_id <> ?
          AND x.sniff_minute < ?
          AND ? < x.sniff_minute + sa.dissipation_minutes
        LIMIT 1
        """,
        (
            row["round_id"], row["judge"], row["id"], row["sample_id"],
            row["sniff_minute"], row["sniff_minute"],
        ),
    ).fetchone()
    conn.execute(
        "UPDATE sniff SET valid = ? WHERE id = ?",
        (0 if hit else 1, sniff_id),
    )


def _lingering_reach_ids(conn, round_id, judge, sample_id, minute):
    """某笔（现存或曾存在的）试闻的余味所波及的同轮同人记录 id 集合。

    余味窗口为开区间 (minute, minute + 散味时长)，边界分钟刚好散净不波及；
    同样品的记录不受余味影响。
    """
    sample = conn.execute(
        "SELECT dissipation_minutes FROM sample WHERE id = ?", (sample_id,)
    ).fetchone()
    if sample is None:
        return set()
    until = minute + sample["dissipation_minutes"]
    rows = conn.execute(
        """
        SELECT id FROM sniff
        WHERE round_id = ? AND judge = ? AND sample_id <> ?
          AND sniff_minute > ? AND sniff_minute < ?
        """,
        (round_id, judge, sample_id, minute, until),
    ).fetchall()
    return {r["id"] for r in rows}


def apply_sniff_change(conn, old, new):
    """一笔试闻保存（补记/更正/删除）后，增量重判受影响记录的有效标记。

    old / new 为改动前 / 后的记录行（含 round_id、judge、sample_id、
    sniff_minute、id），不存在的一侧传 None：
      - 补记：old=None, new=新行
      - 更正：old=旧行, new=新行
      - 删除：old=旧行, new=None

    只重判：
      - 仍在的改动记录本身；
      - 原先或现在的余味所波及的同轮同人记录
        （换了试闻人时，新旧两人各自受影响的时段都覆盖）。
    除此之外的记录有效性不受本笔影响（余味判定不依赖其他记录的有效标记，
    故无需连锁重判）。须在写事务内与数据改动一起提交；保存被退回时
    整体回滚，原标记照旧。
    """
    dirty = set()
    if new is not None:
        dirty.add(new["id"])  # 仍在的改动记录
    for params in (old, new):
        if params is None:
            continue
        dirty |= _lingering_reach_ids(
            conn, params["round_id"], params["judge"],
            params["sample_id"], params["sniff_minute"],
        )
    for sniff_id in dirty:
        revalidate_sniff(conn, sniff_id)


def full_revalidate_all(conn):
    """全量重判所有试闻记录的有效标记（旧库首次启动整理用）。"""
    pairs = conn.execute(
        "SELECT DISTINCT round_id, judge FROM sniff"
    ).fetchall()
    for pair in pairs:
        valid_ids = judge_valid_sniff_ids(conn, pair["round_id"], pair["judge"])
        conn.execute(
            "UPDATE sniff SET valid = 0 WHERE round_id = ? AND judge = ?",
            (pair["round_id"], pair["judge"]),
        )
        if valid_ids:
            placeholders = ",".join("?" for _ in valid_ids)
            conn.execute(
                f"UPDATE sniff SET valid = 1 WHERE id IN ({placeholders})",
                tuple(valid_ids),
            )


# ---------------------------------------------------------------- 比较计算
def latest_valid_scores(conn, round_id, judge, sample_ids):
    """直接查询该评委对各款香样目前最近的有效分（一次查询，不逐笔倒查）。

    原先采用的分数失效时，这里自然取到当前最近的有效分（回退到更早的
    有效记录）；某款没有有效分时，返回的映射里就没有该款的键。
    """
    placeholders = ",".join("?" for _ in sample_ids)
    rows = conn.execute(
        f"""
        SELECT s.sample_id, s.score
        FROM sniff s
        JOIN (
            SELECT sample_id, MAX(sniff_minute) AS latest
            FROM sniff
            WHERE round_id = ? AND judge = ? AND valid = 1
              AND sample_id IN ({placeholders})
            GROUP BY sample_id
        ) t ON t.sample_id = s.sample_id AND t.latest = s.sniff_minute
        WHERE s.round_id = ? AND s.judge = ? AND s.valid = 1
        """,
        (round_id, judge, *sample_ids, round_id, judge),
    ).fetchall()
    return {r["sample_id"]: r["score"] for r in rows}


def compute_round(conn, rnd):
    """按持久化有效标记计算一轮的比较结果。

    同一评委两款都有有效分才计入；每款取该评委目前最近的有效分
    （直接查询，最近有效分失效时回退到更早有效分）；没有有效分的
    评委不参加比较。分差 = A 最近有效分 - B 最近有效分，再取均值。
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
        scores = latest_valid_scores(conn, rnd["id"], judge, (sample_a, sample_b))
        if sample_a not in scores or sample_b not in scores:
            continue  # 两款未都打出有效分，该评委不参加比较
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


# ---------------------------------------------------------------- 重算
def run_recalc(conn, job_id, delay_seconds=0.0):
    """执行一次重算。delay 用于模拟耗时，演示"重算期间仍可记分"。

    有效标记已在记录保存时增量维护（旧库首次启动时已全量整理），
    重算只需按 sniff.valid 直接取分、重算各轮比较结果。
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
        snapshot_hash = compute_snapshot_hash(conn)
        for rnd in rounds:
            res = compute_round(conn, rnd)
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
