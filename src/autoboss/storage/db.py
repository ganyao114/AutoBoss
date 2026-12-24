"""SQLite schema and transaction boundaries."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY, title TEXT, profile_hash TEXT, profile_yaml TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, job_id TEXT, mode TEXT, started_at TEXT, ended_at TEXT,
    status TEXT, stats_json TEXT, checkpoint_json TEXT
);
CREATE TABLE IF NOT EXISTS candidates (
    expect_id TEXT, job_id TEXT, source TEXT, name TEXT, name_masked TEXT, gender TEXT,
    age INTEGER, years_experience REAL, education TEXT, school TEXT, city TEXT,
    expected_position TEXT, salary_text TEXT, salary_k_min REAL, salary_k_max REAL,
    active_status TEXT, apply_status TEXT, already_contacted INTEGER, keyword_matched TEXT,
    skills_json TEXT, summary_text TEXT, work_experiences_json TEXT, educations_json TEXT,
    raw_summary_json TEXT, detail_text TEXT, raw_detail_json TEXT, share_url TEXT,
    screenshot_paths_json TEXT, state TEXT, first_seen_at TEXT, updated_at TEXT,
    PRIMARY KEY (expect_id, job_id)
);
CREATE TABLE IF NOT EXISTS evaluations (
    eval_id INTEGER PRIMARY KEY AUTOINCREMENT, expect_id TEXT, job_id TEXT,
    stage TEXT, passed INTEGER, score REAL, tier TEXT, model TEXT, result_json TEXT,
    reject_reason TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    action_id INTEGER PRIMARY KEY AUTOINCREMENT, expect_id TEXT, job_id TEXT,
    account_id TEXT NOT NULL DEFAULT 'default',
    action_type TEXT, status TEXT, payload_json TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS risk_locks (
    account_id TEXT PRIMARY KEY, reason TEXT NOT NULL,
    locked_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    job_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS candidate_state ON candidates(job_id, state);
CREATE INDEX IF NOT EXISTS evaluation_stage
    ON evaluations(expect_id, job_id, stage, created_at DESC, eval_id DESC);
CREATE INDEX IF NOT EXISTS action_time ON actions(job_id, action_type, created_at);
CREATE INDEX IF NOT EXISTS run_time ON runs(job_id, started_at);
"""


class Database:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")

    def init_schema(self) -> None:
        with self.transaction() as conn:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            # Safe forward migration for existing DBs created before account_id existed.
            action_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(actions)").fetchall()
            }
            if "account_id" not in action_cols:
                conn.execute(
                    "ALTER TABLE actions ADD COLUMN account_id TEXT NOT NULL DEFAULT 'default'"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS action_account_time "
                "ON actions(account_id, action_type, created_at)"
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Reserve the writer before read-modify-write. Nested calls use savepoints."""
        nested = self.conn.in_transaction
        self.conn.execute("SAVEPOINT autoboss" if nested else "BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.execute("RELEASE autoboss" if nested else "COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                if nested:
                    self.conn.execute("ROLLBACK TO autoboss")
                    self.conn.execute("RELEASE autoboss")
                else:
                    self.conn.rollback()
            raise

    def close(self) -> None:
        self.conn.close()
