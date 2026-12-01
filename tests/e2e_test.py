"""端到端实测：启动真实 Flask 服务（gunicorn 同栈），走完整 HTTP 流程。

用法：
  PYTHONPATH=/tmp/pylibs python3 tests/e2e_test.py            # 无延迟模式
  PYTHONPATH=/tmp/pylibs RECALC_DELAY=3 python3 tests/e2e_test.py  # 重算耗时模式

覆盖：样品/轮次/试闻录入、串味作废、同人同分钟唯一约束、迟补改变比较结果、
更正/删除撤下旧结果、移走干扰样后作废分恢复、更正后回退到更早有效分、
保存被退回时标记与比较照旧、重算期间继续记分、只显示与当前记录一致的比较。
"""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import http.cookiejar

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BASE = "http://127.0.0.1"  # 端口运行时动态分配（端口 0），由 PORT 变量拼接

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def wait_for_server(client, deadline=30):
    for _ in range(deadline * 5):
        try:
            client.open(BASE + "/", timeout=2).read()
            return True
        except Exception:
            time.sleep(0.2)
    return False


def post(client, path, data):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(BASE + path, data=body, method="POST")
    try:
        resp = client.open(req, timeout=15)
        return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def get(client, path):
    return client.open(BASE + path, timeout=15).read().decode("utf-8", "replace")


def wait_state(client, expected_states, timeout=30):
    """轮询 /api/status 直到进入预期状态集合，返回最终 status。"""
    end = time.time() + timeout
    last = None
    while time.time() < end:
        data = json.loads(get(client, "/api/status"))
        last = data
        if data["state"] in expected_states:
            return data
        time.sleep(0.25)
    return last


def first_round_result(client):
    data = json.loads(get(client, "/api/status"))
    assert data["state"] == "ready", f"期望 ready，实际 {data['state']}"
    return data["results"][0]


def round_result(client, round_id):
    data = json.loads(get(client, "/api/status"))
    assert data["state"] == "ready", f"期望 ready，实际 {data['state']}"
    for r in data["results"]:
        if r["round_id"] == round_id:
            return r
    raise AssertionError(f"轮次 {round_id} 没有结果：{data['results']}")


def main():
    DELAY = float(os.environ.get("RECALC_DELAY", "0"))
    tmp = tempfile.mkdtemp(prefix="perfume-e2e-")
    db_path = os.path.join(tmp, "e2e.db")
    os.environ["PERFUME_DB"] = db_path
    os.environ["RECALC_DELAY"] = str(DELAY)

    # 进程内启动真实 HTTP 服务（werkzeug make_server + 后台重算线程），
    # 与 gunicorn 单 worker 多线程部署同构；沙箱禁止向子进程发信号，故用线程。
    global BASE
    from werkzeug.serving import make_server
    from app import create_app
    flask_app = create_app(db_path=db_path, recalc_delay=DELAY)
    httpd = make_server("127.0.0.1", 0, flask_app, threaded=True)
    BASE = f"http://127.0.0.1:{httpd.server_port}"
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    cj = http.cookiejar.CookieJar()
    client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    try:
        if not wait_for_server(client):
            print("服务启动失败")
            return 1

        print(f"== 场景0：服务就绪（RECALC_DELAY={DELAY}s）==")
        check("首页可访问", "评香比较" in get(client, "/"))

        print("== 场景1：登记样品（含干扰样）与轮次 ==")
        post(client, "/samples", {"name": "Aurora", "dissipation_minutes": 10})
        post(client, "/samples", {"name": "Boreal", "dissipation_minutes": 5})
        post(client, "/samples",
             {"name": "Disturb", "dissipation_minutes": 2, "is_distractor": "on"})
        post(client, "/rounds",
             {"name": "第1轮", "sample_a_id": 1, "sample_b_id": 2})
        page = get(client, "/")
        check("样品与轮次已展示", "Aurora" in page and "Boreal" in page
              and "Disturb" in page and "第1轮" in page)

        print("== 场景2：试闻录入与串味作废 ==")
        # 李四：t=0 Aurora 50，t=5 Boreal 70（间隔≥10? 否，5<0+10 → Boreal 作废）
        post(client, "/sniffs", {"round_id": 1, "judge": "李四",
                               "sample_id": 1, "sniff_minute": 0, "score": 50})
        post(client, "/sniffs", {"round_id": 1, "judge": "李四",
                               "sample_id": 2, "sniff_minute": 5, "score": 70})
        wait_state(client, {"ready"})
        page = get(client, "/")
        check("作废记录标注“作废·余味未散”", "作废·余味未散" in page)
        check("有效记录标注“有效”", page.count("tag valid") >= 1)

        print("== 场景3：同一人同一分钟唯一约束 ==")
        before = sniff_count(db_path)
        status, body = post(client, "/sniffs",
                            {"round_id": 1, "judge": "李四", "sample_id": 2,
                             "sniff_minute": 0, "score": 60})
        check("同人同分钟第二笔被拒（记录数不变）", sniff_count(db_path) == before)
        # post() 已跟随 302，返回的首页正文里带 flash 提示
        check("页面提示同人同分钟限制",
              "同一人在同一轮同一分钟只能记一笔" in body)
        # 不同人同分钟允许
        post(client, "/sniffs", {"round_id": 1, "judge": "王五",
                               "sample_id": 1, "sniff_minute": 0, "score": 66})
        check("不同人同分钟可录入（记录数+1）", sniff_count(db_path) == before + 1)

        print("== 场景4：补成两人可比，验证均值口径 ==")
        # 李四在 t=10 再闻 Boreal：Aurora 余味 [0,10)，边界散净 → 有效，最近有效分 88
        post(client, "/sniffs", {"round_id": 1, "judge": "李四",
                               "sample_id": 2, "sniff_minute": 10, "score": 88})
        # 王五补 Boreal t=20 → 60；其 Aurora 最近有效分 66
        post(client, "/sniffs", {"round_id": 1, "judge": "王五",
                               "sample_id": 2, "sniff_minute": 20, "score": 60})
        wait_state(client, {"ready"})
        res = first_round_result(client)
        check("两人参与比较", res["judge_count"] == 2, str(res))
        # 李四 50-88=-38；王五 66-60=+6；均值 -16
        check("分差均值=-16.00", abs(res["mean_diff"] + 16.0) < 1e-9,
              f"实际 {res['mean_diff']}")
        check("每款取最近有效分(李四 B=88)",
              res["judges"]["李四"]["score_b"] == 88)
        check("页面展示均值", "-16.00" in get(client, "/"))

        print("== 场景5：迟补改变比较结果 ==")
        # 迟补张三：Aurora t=0 90；Boreal t=15 80 → diff +10
        post(client, "/sniffs", {"round_id": 1, "judge": "张三",
                               "sample_id": 1, "sniff_minute": 0, "score": 90})
        # 录入后到重算完成之间，页面不得再展示旧均值
        page_during = get(client, "/")
        check("迟补后旧结果立即撤下", "-16.00" not in page_during)
        post(client, "/sniffs", {"round_id": 1, "judge": "张三",
                               "sample_id": 2, "sniff_minute": 15, "score": 80})
        wait_state(client, {"ready"})
        res = first_round_result(client)
        check("迟补后三人参与", res["judge_count"] == 3, str(res))
        # (-38 + 6 + 10)/3 = -22/3 ≈ -7.3333
        check("迟补改变均值为 -7.33", abs(res["mean_diff"] + 22 / 3) < 1e-9,
              f"实际 {res['mean_diff']}")
        check("张三出现在参与名单", "张三" in get(client, "/"))

        print("== 场景6：无人可比提示 ==")
        # 新建一轮并只录一款
        post(client, "/rounds", {"name": "第2轮", "sample_a_id": 1, "sample_b_id": 2})
        post(client, "/sniffs", {"round_id": 2, "judge": "赵六",
                               "sample_id": 1, "sniff_minute": 0, "score": 70})
        wait_state(client, {"ready"})
        page = get(client, "/")
        check("无人可比时提示", "无人可比" in page)

        print("== 场景7：更正记录改变结果 ==")
        # 更正张三的 Boreal 80 → 50：其 diff 变 +40；总均值 (-38+6+40)/3 = 8/3
        sniff_id = conn_id(db_path, "张三", 2)
        post(client, f"/sniffs/{sniff_id}/edit",
             {"judge": "张三", "sample_id": 2,
              "sniff_minute": 15, "score": 50})
        check("更正后旧结果撤下", "重算进行中" in get(client, "/")
              or "已撤下旧结果" in get(client, "/"))
        wait_state(client, {"ready"})
        res = first_round_result(client)
        check("更正后均值=2.67", abs(res["mean_diff"] - 8 / 3) < 1e-9,
              f"实际 {res['mean_diff']}")

        print("== 场景8：删除记录 ==")
        post(client, f"/sniffs/{sniff_id}/delete", {})
        wait_state(client, {"ready"})
        res = first_round_result(client)
        check("删除后回到两人", res["judge_count"] == 2, str(res))
        check("删除后均值恢复 -16.00", abs(res["mean_diff"] + 16.0) < 1e-9,
              f"实际 {res['mean_diff']}")

        print("== 场景9：移走一笔干扰样，被作废的分数恢复 ==")
        # 第3轮隔离验证：孙八 Disturb@0 → Aurora@1 被余味作废；Boreal@12 有效
        post(client, "/rounds", {"name": "第3轮", "sample_a_id": 1, "sample_b_id": 2})
        post(client, "/sniffs", {"round_id": 3, "judge": "孙八",
                               "sample_id": 3, "sniff_minute": 0, "score": 10})
        post(client, "/sniffs", {"round_id": 3, "judge": "孙八",
                               "sample_id": 1, "sniff_minute": 1, "score": 70})
        post(client, "/sniffs", {"round_id": 3, "judge": "孙八",
                               "sample_id": 2, "sniff_minute": 12, "score": 60})
        wait_state(client, {"ready"})
        check("干扰样致 Aurora 分作废（库内标记）",
              valid_flag(db_path, "孙八", 1, 1) == 0)
        check("A 无有效分 → 孙八不参加比较",
              round_result(client, 3)["judge_count"] == 0)
        # 移走这笔干扰样 → Aurora@1 恢复有效，孙八可比：70-60=+10
        disturb_id = conn_id(db_path, "孙八", 3)
        post(client, f"/sniffs/{disturb_id}/delete", {})
        wait_state(client, {"ready"})
        check("移走干扰样后 Aurora@1 恢复有效",
              valid_flag(db_path, "孙八", 1, 1) == 1)
        res3 = round_result(client, 3)
        check("孙八参加比较", res3["judge_count"] == 1, str(res3))
        check("均值=+10.00", abs(res3["mean_diff"] - 10.0) < 1e-9,
              f"实际 {res3['mean_diff']}")

        print("== 场景10：改一笔试闻，回退到更早有效分 ==")
        # 孙八再闻 Aurora@20=90（有效）→ 最近有效分变 90，均值 +30
        post(client, "/sniffs", {"round_id": 3, "judge": "孙八",
                               "sample_id": 1, "sniff_minute": 20, "score": 90})
        wait_state(client, {"ready"})
        res3 = round_result(client, 3)
        check("新最近有效分生效（均值 +30.00）",
              abs(res3["mean_diff"] - 30.0) < 1e-9, f"实际 {res3['mean_diff']}")
        # 把这笔更正到 t=13：落入 Boreal@12 余味窗口 [12,17) → 作废
        # → 比较直接回退到更早的有效分 Aurora@1=70，不逐笔倒查
        a20_id = conn_id(db_path, "孙八", 1)  # 孙八最近一笔 Aurora
        post(client, f"/sniffs/{a20_id}/edit",
             {"judge": "孙八", "sample_id": 1, "sniff_minute": 13, "score": 90})
        wait_state(client, {"ready"})
        check("更正后该笔作废", valid_flag(db_path, "孙八", 1, 13) == 0)
        check("更早有效分仍有效", valid_flag(db_path, "孙八", 1, 1) == 1)
        res3 = round_result(client, 3)
        check("回退到更早有效分（均值回到 +10.00）",
              abs(res3["mean_diff"] - 10.0) < 1e-9, f"实际 {res3['mean_diff']}")
        check("取分与标记一致（score_a=70）",
              res3["judges"]["孙八"]["score_a"] == 70, str(res3))

        print("== 场景11：保存被退回，原标记和比较照旧 ==")
        n_before = sniff_count(db_path)
        status, body = post(client, "/sniffs",
                            {"round_id": 3, "judge": "孙八", "sample_id": 2,
                             "sniff_minute": 1, "score": 55})  # 与 Aurora@1 同分钟
        check("被拒后记录数不变", sniff_count(db_path) == n_before)
        data = json.loads(get(client, "/api/status"))
        check("被拒后状态仍 ready（未触发重算）", data["state"] == "ready",
              str(data["state"]))
        res3 = [r for r in data["results"] if r["round_id"] == 3]
        check("被拒后旧比较照旧（均值仍 +10.00）",
              len(res3) == 1 and abs(res3[0]["mean_diff"] - 10.0) < 1e-9,
              str(res3))
        check("被拒后原标记照旧（Aurora@1 仍有效）",
              valid_flag(db_path, "孙八", 1, 1) == 1)

        if DELAY > 0:
            print("== 场景12：重算期间仍可记分，只显示一致结果 ==")
            t0 = time.time()
            post(client, "/sniffs", {"round_id": 1, "judge": "钱七",
                                   "sample_id": 1, "sniff_minute": 0, "score": 77})
            # 立刻应处于重算态且无旧结果
            mid = json.loads(get(client, "/api/status"))
            check("重算中状态为 recalculating/stale",
                  mid["state"] in ("recalculating", "stale"), str(mid))
            check("重算中旧均值不展示", "-16.00" not in get(client, "/"))
            # 重算窗口内再记一笔（钱七 Boreal t=20 → 71，可比）
            n = sniff_count(db_path)
            post(client, "/sniffs", {"round_id": 1, "judge": "钱七",
                                   "sample_id": 2, "sniff_minute": 20, "score": 71})
            check("重算期间录入被接受（记录数+1）", sniff_count(db_path) == n + 1)
            wait_state(client, {"ready"}, timeout=40)
            elapsed = time.time() - t0
            res = first_round_result(client)
            # 钱七 77-71=+6；三人：-38,+6,+6 → 均值 -26/3
            check("重算期间记分纳入最终结果", res["judge_count"] == 3, str(res))
            check("最终均值=-8.67", abs(res["mean_diff"] + 26 / 3) < 1e-9,
                  f"实际 {res['mean_diff']}")
            check(f"重算确实耗时({DELAY}s)", elapsed >= DELAY * 0.9,
                  f"实际 {elapsed:.1f}s")
            # 快照一致性直查库
            conn = sqlite3.connect(db_path)
            job = conn.execute(
                "SELECT snapshot_hash FROM recalc_job WHERE status='DONE' "
                "ORDER BY id DESC LIMIT 1").fetchone()
            rr = conn.execute(
                "SELECT DISTINCT snapshot_hash FROM round_result").fetchall()
            check("结果表快照与完成任务一致",
                  all(r[0] == job[0] for r in rr) and len(rr) >= 1)
            conn.close()

        print(f"\n通过 {PASS} 项，失败 {FAIL} 项")
        return 1 if FAIL else 0
    finally:
        worker = flask_app.config.get("WORKER")
        if worker:
            worker.stop()
        httpd.shutdown()
        server_thread.join(timeout=10)


def sniff_count(db_path):
    conn = sqlite3.connect(db_path)
    n = conn.execute("SELECT COUNT(*) FROM sniff").fetchone()[0]
    conn.close()
    return n


def conn_id(db_path, judge, sample_id):
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT id FROM sniff WHERE judge=? AND sample_id=? ORDER BY id DESC LIMIT 1",
        (judge, sample_id)).fetchone()
    conn.close()
    return row[0]


def valid_flag(db_path, judge, sample_id, minute):
    """直查库内持久化的有效标记（与页面标记、比较取分同源）。"""
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT valid FROM sniff WHERE judge=? AND sample_id=? AND sniff_minute=?",
        (judge, sample_id, minute)).fetchone()
    conn.close()
    return row[0] if row else None


if __name__ == "__main__":
    sys.exit(main())
