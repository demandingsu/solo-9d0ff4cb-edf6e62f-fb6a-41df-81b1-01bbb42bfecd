"""SQLite 持久化层。

每个业务请求开一个短连接；写事务统一以 ``BEGIN IMMEDIATE`` 开始，
让 SQLite 的写锁把“登记 / 换队”的并发提交线性化——
后入账的事务一定能看到先入账事务提交后的状态，即“按各自入账时的状态判断”。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    aliases     TEXT NOT NULL,          -- JSON 数组，1..3 个简称，按报名顺序
    alternate   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS matches (
    id               TEXT PRIMARY KEY,
    home_team_id     TEXT NOT NULL REFERENCES teams(id),
    away_team_id     TEXT NOT NULL REFERENCES teams(id),
    registered_at    TEXT,              -- 上屏登记时间（NULL = 未上屏）
    reg_home_short   TEXT,              -- 导播提交并核验通过的画面简称
    reg_away_short   TEXT,
    reg_payload      TEXT               -- 登记时完整提交 JSON（审计）
);

CREATE TABLE IF NOT EXISTS team_names (
    team_id     TEXT PRIMARY KEY REFERENCES teams(id),
    short       TEXT NOT NULL,          -- 现用队名表中该队的唯一简称
    locked      INTEGER NOT NULL DEFAULT 0,  -- 上屏登记后锁定为 1
    locked_at   TEXT
);

CREATE TABLE IF NOT EXISTS events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,  -- 入账序号，单调递增
    type        TEXT NOT NULL,          -- setup / register / swap / swap_rejected / seed / reset
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    payload     TEXT NOT NULL,          -- 提交内容 JSON
    result      TEXT                    -- 入账结果 JSON
);

CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);

-- ------------------------------------------------------------------ --
-- 票局（ballot session）与口播稿。比赛/队伍引用只存文本快照：
-- 重载或清空赛程时赛程表会被整单替换，但旧票局与旧稿需要保留下来
-- 供“按编号查稿”回显“已作废”，因此不设指向 teams/matches 的外键。
-- ------------------------------------------------------------------ --
CREATE TABLE IF NOT EXISTS ballot_sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id      TEXT NOT NULL,
    seats         INTEGER NOT NULL,          -- 3..15
    home_team_id  TEXT NOT NULL,             -- 开局时的场上双方快照
    away_team_id  TEXT NOT NULL,
    home_short    TEXT NOT NULL,
    away_short    TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'open',   -- open / closed
    opened_at     TEXT NOT NULL,
    closed_at     TEXT,
    close_reason  TEXT
);

CREATE TABLE IF NOT EXISTS ballots (
    session_id  INTEGER NOT NULL REFERENCES ballot_sessions(id) ON DELETE CASCADE,
    seat        INTEGER NOT NULL,            -- 1..seats
    team_id     TEXT NOT NULL,               -- 只允许场上两队之一
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (session_id, seat)           -- 每席只计当前一票
);

CREATE TABLE IF NOT EXISTS scripts (
    number          INTEGER PRIMARY KEY AUTOINCREMENT,  -- 口播稿编号，单调递增
    session_id      INTEGER NOT NULL REFERENCES ballot_sessions(id),
    match_id        TEXT NOT NULL,
    home_team_id    TEXT NOT NULL,           -- 对阵快照
    away_team_id    TEXT NOT NULL,
    home_short      TEXT NOT NULL,
    away_short      TEXT NOT NULL,
    winner_team_id  TEXT NOT NULL,
    winner_short    TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'valid',  -- valid / voided
    issued_at       TEXT NOT NULL,
    voided_at       TEXT,
    voided_reason   TEXT
);

CREATE INDEX IF NOT EXISTS idx_scripts_session
    ON scripts(session_id, status);
CREATE INDEX IF NOT EXISTS idx_ballot_sessions_match
    ON ballot_sessions(match_id, status);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        path,
        timeout=30.0,
        isolation_level=None,  # 自动提交；事务由我们显式 BEGIN IMMEDIATE / COMMIT
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection | None = None, db_path: str | None = None) -> None:
    own = conn is None
    conn = conn or connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        if own:
            conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """立即获取写锁的事务上下文；异常回滚，正常提交（入账）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
