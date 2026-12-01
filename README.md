# 调香工作室 · 评香比较网页

Flask + SQLite 的双人试闻评分系统：每轮选两款待比较香样，支持登记干扰样，
自动排除串味作废分数，按人计算两款香样最近有效分的分差均值。

## 启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- SQLite 数据库持久化在命名卷 `perfume-data`（容器内 `/data/perfume.db`）。
- `RECALC_DELAY`（docker-compose.yml，默认 3 秒）模拟后台重算耗时，
  便于观察“重算期间仍可记分”；生产想即时出结果可设为 `0`。
- 单 gunicorn worker + 多线程：后台重算线程与请求线程同进程，靠写锁串行化。

本地无 Docker 时的运行方式：

```bash
pip install -r requirements.txt
PERFUME_DB=/tmp/perfume.db python -m flask --app wsgi run --port 8000
```

## 业务规则

1. **样品**：每个样品有散味时长（分钟）。干扰样可录入、会留余味，但不能选为比较对象。
2. **轮次**：每轮指定两款非干扰香样 A、B。
3. **试闻记录**：记下试闻人、样品、试闻分钟、分数。
   数据库 `UNIQUE(round_id, judge, sniff_minute)` 保证同一人同一轮同一分钟只记一笔。
4. **串味作废**：闻样品 X 时，若该人此前闻过的**另一款样品** Y 的余味还没散净
   （`当前分钟 < 早前分钟 + Y.散味时长`），X 这笔分数作废。
   - 边界分钟（相等）视为余味刚好散净，有效；
   - 同样品的多次试闻不算串味；
   - 作废记录本身仍会留下余味，参与后续判定；
   - 干扰样的余味同样会导致后续分数作废。
5. **比较口径**：同一人对两款都打过有效分才计入；每款取该人**最近一次**有效分；
   分差 = A − B，再对所有可计的人取均值。无人可比时页面明确提示。
6. **迟补/更正/删除**：任何数据变更都会立刻撤下旧结果（清空结果表）并排队后台重算；
   重算期间照常记分。结果表带数据快照哈希，页面只显示与当前记录哈希一致的比较，
   过期/不一致结果一律不展示。

## 页面与接口

- `GET /`：单页应用（样品登记、轮次创建、试闻录入/更正/删除、比较结果，每 2 秒轮询刷新）
- `POST /samples`、`POST /rounds`、`POST /sniffs`、
  `POST /sniffs/<id>/edit`、`POST /sniffs/<id>/delete`、`POST /recalc`
- `GET /api/status`：重算状态（`ready` / `recalculating` / `stale` / `failed`）与当前结果

## 测试

```bash
# 领域逻辑单测（12 项）
PYTHONPATH=<flask 安装目录> python3 -m unittest tests.test_logic -v

# HTTP 端到端实测（无延迟 20 项 / 3 秒重算延迟 27 项）
PYTHONPATH=<flask 安装目录> python3 tests/e2e_test.py
PYTHONPATH=<flask 安装目录> RECALC_DELAY=3 python3 tests/e2e_test.py
```

## 目录结构

```
app/
  __init__.py     应用工厂，启动后台重算线程
  schema.py       SQLite 建表语句
  db.py           连接管理、重算入队（撤旧结果 + PENDING 任务）
  logic.py        纯领域逻辑：作废判定、快照哈希、比较计算、重算事务
  worker.py       后台重算工作线程
  routes.py       HTTP 路由与页面组装
  templates/      Jinja2 模板
  static/         样式
tests/
  test_logic.py   单元测试
  e2e_test.py     真实 HTTP 端到端实测脚本
Dockerfile, docker-compose.yml, requirements.txt, wsgi.py
```
