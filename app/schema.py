"""SQLite schema for the perfume-evaluation web app."""

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- 香样（含干扰样，用 is_distractor 区分）
CREATE TABLE IF NOT EXISTS sample (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    -- 散味时长（分钟），闻过该样品后余味持续的时长
    dissipation_minutes INTEGER NOT NULL CHECK (dissipation_minutes >= 0),
    is_distractor INTEGER NOT NULL DEFAULT 0 CHECK (is_distractor IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 每轮比较：指定两款待比较香样；干扰样由当轮试闻记录自然体现
CREATE TABLE IF NOT EXISTS round (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    sample_a_id INTEGER NOT NULL REFERENCES sample(id),
    sample_b_id INTEGER NOT NULL REFERENCES sample(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (sample_a_id <> sample_b_id)
);

-- 试闻记录。同一人在同一轮同一分钟只允许记一笔（跨样品也不行）
CREATE TABLE IF NOT EXISTS sniff (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER NOT NULL REFERENCES round(id) ON DELETE CASCADE,
    judge TEXT NOT NULL,
    sample_id INTEGER NOT NULL REFERENCES sample(id),
    sniff_minute INTEGER NOT NULL CHECK (sniff_minute >= 0),
    score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 100),
    -- 有效标记：1=有效 0=作废（余味未散）。持久化保存，
    -- 试闻表页面标记与成对比较取分都以此列为准，保证两者一致。
    -- 记录保存时增量重判维护；旧库首次启动时全量整理。
    valid INTEGER NOT NULL DEFAULT 1 CHECK (valid IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (round_id, judge, sniff_minute)
);

-- 后台重算任务
CREATE TABLE IF NOT EXISTS recalc_job (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'RUNNING', 'DONE', 'FAILED')),
    enqueued_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT,
    finished_at TEXT,
    snapshot_hash TEXT,
    error TEXT
);

-- 每轮比较的结果，只保存与某次 DONE 任务快照一致的结果
CREATE TABLE IF NOT EXISTS round_result (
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
