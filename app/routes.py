"""HTTP 路由与页面组装。"""
import json
import sqlite3

from flask import (
    Blueprint, flash, jsonify, redirect, render_template, request, url_for,
)

from .db import enqueue_recalc, get_db, write_lock
from .logic import apply_sniff_change, compute_snapshot_hash

bp = Blueprint("main", __name__)


# ---------------------------------------------------------------- 输入校验
def parse_int(form, key, label, lo=None, hi=None):
    raw = form.get(key, "")
    if str(raw).strip() == "":
        raise ValueError(f"{label}不能为空")
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise ValueError(f"{label}必须是整数")
    if lo is not None and value < lo:
        raise ValueError(f"{label}不能小于 {lo}")
    if hi is not None and value > hi:
        raise ValueError(f"{label}不能大于 {hi}")
    return value


def parse_text(form, key, label):
    value = (form.get(key) or "").strip()
    if not value:
        raise ValueError(f"{label}不能为空")
    return value


# ---------------------------------------------------------------- 状态组装
def build_status(conn):
    """组装页面/接口共用的比较状态。只展示与当前记录一致的结果。"""
    current_hash = compute_snapshot_hash(conn)
    job = conn.execute(
        "SELECT * FROM recalc_job ORDER BY id DESC LIMIT 1"
    ).fetchone()

    if job and job["status"] in ("PENDING", "RUNNING"):
        state = "recalculating"
    elif job and job["status"] == "DONE" and job["snapshot_hash"] == current_hash:
        state = "ready"
    elif job and job["status"] == "FAILED":
        state = "failed"
    else:
        # 无任务，或最近任务的快照与当前记录不一致（迟补/更正后尚未重算完）
        state = "stale"

    results = []
    if state == "ready":
        rows = conn.execute(
            "SELECT * FROM round_result ORDER BY round_id"
        ).fetchall()
        for rr in rows:
            if rr["snapshot_hash"] != current_hash:
                continue  # 双保险：只显示与当前记录一致的比较
            rnd = conn.execute(
                "SELECT * FROM round WHERE id=?", (rr["round_id"],)
            ).fetchone()
            sa = conn.execute(
                "SELECT name FROM sample WHERE id=?", (rr["sample_a_id"],)
            ).fetchone()
            sb = conn.execute(
                "SELECT name FROM sample WHERE id=?", (rr["sample_b_id"],)
            ).fetchone()
            judges = json.loads(rr["judges_json"])
            results.append({
                "round_id": rr["round_id"],
                "round_name": rnd["name"] if rnd else f"#{rr['round_id']}",
                "sample_a": sa["name"] if sa else f"#{rr['sample_a_id']}",
                "sample_b": sb["name"] if sb else f"#{rr['sample_b_id']}",
                "judge_count": rr["judge_count"],
                "mean_diff": rr["mean_diff"],
                "judges": judges,
            })
    return {"state": state, "results": results, "current_hash": current_hash,
            "job": dict(job) if job else None}


def build_page_context(conn):
    samples = conn.execute(
        "SELECT * FROM sample ORDER BY is_distractor, id"
    ).fetchall()
    rounds = conn.execute(
        "SELECT r.*, a.name AS sample_a_name, b.name AS sample_b_name "
        "FROM round r "
        "JOIN sample a ON a.id = r.sample_a_id "
        "JOIN sample b ON b.id = r.sample_b_id ORDER BY r.id"
    ).fetchall()
    sniffs = conn.execute(
        "SELECT s.*, sa.name AS sample_name, sa.is_distractor, r.name AS round_name "
        "FROM sniff s "
        "JOIN sample sa ON sa.id = s.sample_id "
        "JOIN round r ON r.id = s.round_id "
        "ORDER BY s.round_id, s.judge, s.sniff_minute, s.id"
    ).fetchall()

    # 有效/作废标记直接读试闻表的持久化 valid 列——与成对比较取分同源，
    # 保存记录时已增量重判，这里无需再算
    sniff_rows = [dict(s) for s in sniffs]
    return {
        "samples": samples,
        "rounds": rounds,
        "sniffs": sniff_rows,
        "status": build_status(conn),
    }


# ---------------------------------------------------------------- 页面
@bp.route("/", methods=["GET"])
def index():
    conn = get_db()
    ctx = build_page_context(conn)
    return render_template("index.html", **ctx)


@bp.route("/api/status", methods=["GET"])
def api_status():
    conn = get_db()
    return jsonify(build_status(conn))


# ---------------------------------------------------------------- 样品
@bp.route("/samples", methods=["POST"])
def create_sample():
    conn = get_db()
    try:
        name = parse_text(request.form, "name", "样品名称")
        dissipation = parse_int(
            request.form, "dissipation_minutes", "散味时长", lo=0
        )
        is_distractor = 1 if request.form.get("is_distractor") == "on" else 0
        with write_lock:
            conn.execute(
                "INSERT INTO sample (name, dissipation_minutes, is_distractor) "
                "VALUES (?, ?, ?)",
                (name, dissipation, is_distractor),
            )
            conn.commit()
        flash(f"已{'登记干扰样' if is_distractor else '添加香样'}：{name}", "ok")
    except (ValueError, sqlite3.IntegrityError) as exc:
        flash(f"样品录入失败：{exc}", "err")
    return redirect(url_for("main.index"))


# ---------------------------------------------------------------- 轮次
@bp.route("/rounds", methods=["POST"])
def create_round():
    conn = get_db()
    try:
        name = parse_text(request.form, "name", "轮次名称")
        sample_a = parse_int(request.form, "sample_a_id", "香样 A")
        sample_b = parse_int(request.form, "sample_b_id", "香样 B")
        if sample_a == sample_b:
            raise ValueError("两款待比较香样不能相同")
        exists = conn.execute(
            "SELECT COUNT(*) AS c FROM sample WHERE id IN (?, ?) AND is_distractor=0",
            (sample_a, sample_b),
        ).fetchone()["c"]
        if exists != 2:
            raise ValueError("两款待比较香样必须都是非干扰样")
        with write_lock:
            conn.execute(
                "INSERT INTO round (name, sample_a_id, sample_b_id) VALUES (?, ?, ?)",
                (name, sample_a, sample_b),
            )
            enqueue_recalc(conn)
            conn.commit()
        flash(f"已创建比较轮次：{name}", "ok")
    except (ValueError, sqlite3.IntegrityError) as exc:
        flash(f"轮次创建失败：{exc}", "err")
    return redirect(url_for("main.index"))


# ---------------------------------------------------------------- 试闻记录
def _parse_sniff_form(form, require_round=True):
    data = {
        "judge": parse_text(form, "judge", "试闻人"),
        "sample_id": parse_int(form, "sample_id", "样品"),
        "sniff_minute": parse_int(form, "sniff_minute", "试闻分钟", lo=0),
        "score": parse_int(form, "score", "分数", lo=0, hi=100),
    }
    if require_round:
        data["round_id"] = parse_int(form, "round_id", "轮次")
    return data


@bp.route("/sniffs", methods=["POST"])
def create_sniff():
    conn = get_db()
    try:
        data = _parse_sniff_form(request.form)
        with write_lock:
            cur = conn.execute(
                "INSERT INTO sniff (round_id, judge, sample_id, sniff_minute, score) "
                "VALUES (?, ?, ?, ?, ?)",
                (data["round_id"], data["judge"], data["sample_id"],
                 data["sniff_minute"], data["score"]),
            )
            new_row = conn.execute(
                "SELECT * FROM sniff WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            # 同一事务内增量重判受影响记录，再撤下旧比较并排队重算；
            # 任何一步失败整体回滚，原标记和比较照旧
            apply_sniff_change(conn, old=None, new=new_row)
            enqueue_recalc(conn)
            conn.commit()
        flash("试闻记录已保存，旧结果已撤下并排队重算", "ok")
    except (ValueError, sqlite3.IntegrityError) as exc:
        msg = str(exc)
        if "UNIQUE" in msg.upper():
            msg = "同一人在同一轮同一分钟只能记一笔"
        flash(f"试闻记录保存失败：{msg}", "err")
    return redirect(url_for("main.index"))


@bp.route("/sniffs/<int:sniff_id>/edit", methods=["POST"])
def edit_sniff(sniff_id):
    conn = get_db()
    try:
        data = _parse_sniff_form(request.form, require_round=False)
        with write_lock:
            old_row = conn.execute(
                "SELECT * FROM sniff WHERE id = ?", (sniff_id,)
            ).fetchone()
            if old_row is None:
                raise ValueError("记录不存在或已被删除")
            conn.execute(
                "UPDATE sniff SET judge=?, sample_id=?, sniff_minute=?, score=? "
                "WHERE id=?",
                (data["judge"], data["sample_id"], data["sniff_minute"],
                 data["score"], sniff_id),
            )
            new_row = conn.execute(
                "SELECT * FROM sniff WHERE id = ?", (sniff_id,)
            ).fetchone()
            # 原先与现在的余味波及记录都重判；换了试闻人时两人都更新
            apply_sniff_change(conn, old=old_row, new=new_row)
            enqueue_recalc(conn)
            conn.commit()
        flash("记录已更正，旧结果已撤下并排队重算", "ok")
    except (ValueError, sqlite3.IntegrityError) as exc:
        msg = str(exc)
        if "UNIQUE" in msg.upper():
            msg = "同一人在同一轮同一分钟只能记一笔"
        flash(f"更正失败：{msg}", "err")
    return redirect(url_for("main.index"))


@bp.route("/sniffs/<int:sniff_id>/delete", methods=["POST"])
def delete_sniff(sniff_id):
    conn = get_db()
    with write_lock:
        old_row = conn.execute(
            "SELECT * FROM sniff WHERE id = ?", (sniff_id,)
        ).fetchone()
        if old_row is None:
            flash("删除失败：记录不存在", "err")
        else:
            conn.execute("DELETE FROM sniff WHERE id=?", (sniff_id,))
            # 重判被删除记录原先余味波及的同轮同人记录
            apply_sniff_change(conn, old=old_row, new=None)
            enqueue_recalc(conn)
            flash("记录已删除，旧结果已撤下并排队重算", "ok")
        conn.commit()
    return redirect(url_for("main.index"))


# ---------------------------------------------------------------- 手动重算
@bp.route("/recalc", methods=["POST"])
def trigger_recalc():
    conn = get_db()
    with write_lock:
        enqueue_recalc(conn)
        conn.commit()
    flash("已触发重算", "ok")
    return redirect(url_for("main.index"))
