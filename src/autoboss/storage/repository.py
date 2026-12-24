"""Persistence for job-scoped recruiting workflows."""

import json
import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from autoboss.config import ProfileConfig
from autoboss.models import (
    ActionRecord,
    ActionType,
    CandidateDetailBundle,
    CandidateRecord,
    CandidateState,
    EvaluationResult,
    EvaluationStage,
    RiskCooldownLock,
    RunRecord,
    utc_now,
)

from .db import Database


def local_midnight_utc() -> datetime:
    # Resolve the local offset at midnight, even on daylight-saving change days.
    midnight = datetime.combine(utc_now().astimezone().date(), datetime.min.time())
    return midnight.astimezone(UTC)


def _linked_directory(path: Path) -> bool:
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        return True
    if os.name == "nt" and not hasattr(path, "is_junction"):
        # Python 3.11 os.walk may follow Windows junctions even with followlinks=False.
        try:
            return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return True
    return False


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _columns(record: RunRecord | CandidateRecord) -> dict[str, Any]:
    values = {}
    for key, value in record.model_dump(mode="json").items():
        if isinstance(value, dict | list):
            values[key + "_json"] = json.dumps(value, ensure_ascii=False)
        elif isinstance(original := getattr(record, key), datetime):
            values[key] = _timestamp(original)
        else:
            values[key] = value
    return values


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    return {
        key.removesuffix("_json"): json.loads(value) if key.endswith("_json") else value
        for key, value in dict(row).items()
    }


def _state_filter(states: list[CandidateState] | None) -> tuple[str, list[str]]:
    if states is None:
        return "", []
    if not states:
        return " AND 0", []
    return f" AND c.state IN ({','.join('?' for _ in states)})", [s.value for s in states]


class AutoBossRepository:
    def __init__(self, db: Database):
        self.db = db
        self.conn = db.conn

    def upsert_job(self, profile: ProfileConfig, profile_yaml: str = "") -> None:
        now = _timestamp(utc_now())
        self.conn.execute(
            """INSERT INTO jobs(job_id,title,profile_hash,profile_yaml,created_at,updated_at)
               VALUES (?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET
               title=excluded.title, profile_hash=excluded.profile_hash,
               profile_yaml=excluded.profile_yaml, updated_at=excluded.updated_at""",
            (profile.job.id, profile.job.title, profile.profile_hash(), profile_yaml, now, now),
        )

    def start_run(self, run: RunRecord) -> RunRecord:
        self.conn.execute(
            """INSERT INTO runs(run_id,job_id,mode,started_at,ended_at,status,
                                stats_json,checkpoint_json)
               VALUES (:run_id,:job_id,:mode,:started_at,:ended_at,:status,
                       :stats_json,:checkpoint_json)""",
            _columns(run),
        )
        return run

    def update_run(self, run: RunRecord) -> None:
        self.conn.execute(
            """UPDATE runs SET mode=:mode, started_at=:started_at, ended_at=:ended_at,
               status=:status, stats_json=:stats_json, checkpoint_json=:checkpoint_json
               WHERE run_id=:run_id AND job_id=:job_id""",
            _columns(run),
        )

    def get_latest_run(self, job_id: str, mode: str | None = None) -> RunRecord | None:
        row = self.conn.execute(
            "SELECT * FROM runs WHERE job_id=? AND (? IS NULL OR mode=?) "
            "ORDER BY started_at DESC,rowid DESC LIMIT 1",
            (job_id, mode, mode),
        ).fetchone()
        return RunRecord.model_validate(_decode(row)) if row else None

    def upsert_candidate(self, candidate: CandidateRecord) -> tuple[CandidateRecord, bool]:
        with self.db.transaction():
            old = self.get_candidate(candidate.job_id, candidate.expect_id)
            if old is None:
                values = _columns(candidate)
                self.conn.execute(
                    f"INSERT INTO candidates ({','.join(values)}) "
                    f"VALUES ({','.join('?' for _ in values)})",
                    tuple(values.values()),
                )
                return candidate, True

            changes = {
                key: value
                for key, value in candidate.model_dump(exclude_unset=True).items()
                if value is not None
                and value not in ("", [], {})
                and key not in {"first_seen_at", "updated_at", "expect_id", "job_id"}
            }
            if candidate.state == CandidateState.COLLECTED:
                changes.pop("state", None)
            changes["updated_at"] = utc_now()
            merged = CandidateRecord.model_validate(old.model_dump() | changes)
            values = _columns(merged)
            assignments = ", ".join(
                f"{key}=:{key}" for key in values if key not in {"expect_id", "job_id"}
            )
            self.conn.execute(
                f"UPDATE candidates SET {assignments} "
                "WHERE job_id=:job_id AND expect_id=:expect_id",
                values,
            )
            return merged, False

    def get_candidate(self, job_id: str, expect_id: str) -> CandidateRecord | None:
        row = self.conn.execute(
            "SELECT * FROM candidates WHERE job_id=? AND expect_id=?", (job_id, expect_id)
        ).fetchone()
        return CandidateRecord.model_validate(_decode(row)) if row else None

    def list_candidates(
        self, job_id: str, states: list[CandidateState] | None = None, limit: int = 200
    ) -> list[CandidateRecord]:
        clause, args = _state_filter(states)
        rows = self.conn.execute(
            f"SELECT c.* FROM candidates c WHERE c.job_id=?{clause} "
            "ORDER BY updated_at DESC, expect_id LIMIT ?",
            (job_id, *args, limit),
        )
        return [CandidateRecord.model_validate(_decode(row)) for row in rows]

    def update_candidate_state(self, job_id: str, expect_id: str, state: CandidateState) -> bool:
        return (
            self.conn.execute(
                "UPDATE candidates SET state=?,updated_at=? WHERE job_id=? AND expect_id=?",
                (state.value, _timestamp(utc_now()), job_id, expect_id),
            ).rowcount
            > 0
        )

    def transition_candidate_state(
        self,
        job_id: str,
        expect_id: str,
        expected_states: set[CandidateState],
        new_state: CandidateState,
    ) -> bool:
        if not expected_states:
            return False
        placeholders = ",".join("?" for _ in expected_states)
        return (
            self.conn.execute(
                "UPDATE candidates SET state=?, updated_at=? WHERE expect_id=? AND job_id=? "
                f"AND state IN ({placeholders})",
                (new_state.value, _timestamp(utc_now()), expect_id, job_id, *expected_states),
            ).rowcount
            == 1
        )

    def update_candidate_detail(
        self,
        job_id: str,
        expect_id: str,
        *,
        detail_text: str = "",
        raw_detail: dict | None = None,
        share_url: str = "",
        screenshot_paths: list[str] | None = None,
    ) -> bool:
        return (
            self.conn.execute(
                """UPDATE candidates SET detail_text=coalesce(?,detail_text),
               raw_detail_json=coalesce(?,raw_detail_json), share_url=coalesce(?,share_url),
               screenshot_paths_json=coalesce(?,screenshot_paths_json), updated_at=?
               WHERE job_id=? AND expect_id=?""",
                (
                    detail_text or None,
                    json.dumps(raw_detail) if raw_detail else None,
                    share_url or None,
                    json.dumps(screenshot_paths) if screenshot_paths else None,
                    _timestamp(utc_now()),
                    job_id,
                    expect_id,
                ),
            ).rowcount
            > 0
        )

    def is_recently_evaluated(self, job_id: str, expect_id: str, cooldown_days: int) -> bool:
        if cooldown_days <= 0:
            return False
        cutoff = _timestamp(utc_now() - timedelta(days=cooldown_days))
        return (
            self.conn.execute(
                "SELECT 1 FROM evaluations WHERE job_id=? AND expect_id=? "
                "AND created_at>=? AND ((stage IN ('L2','L3') "
                "AND reject_reason NOT LIKE 'llm_error%') "
                "OR (stage='L1' AND passed=0)) LIMIT 1",
                (job_id, expect_id, cutoff),
            ).fetchone()
            is not None
        )

    def save_evaluation(self, ev: EvaluationResult) -> EvaluationResult:
        cursor = self.conn.execute(
            """INSERT INTO evaluations(expect_id,job_id,stage,passed,score,tier,model,
               result_json,reject_reason,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                ev.expect_id,
                ev.job_id,
                ev.stage,
                ev.passed,
                ev.score,
                ev.tier,
                ev.model,
                ev.model_dump_json(exclude={"eval_id"}),
                ev.reject_reason,
                _timestamp(ev.created_at),
            ),
        )
        return ev.model_copy(update={"eval_id": cursor.lastrowid})

    def get_latest_evaluations(
        self, job_id: str, expect_id: str
    ) -> dict[EvaluationStage, EvaluationResult]:
        rows = self.conn.execute(
            """SELECT eval_id,result_json FROM evaluations WHERE eval_id IN (
                 SELECT eval_id FROM (
                   SELECT eval_id,row_number() OVER (
                     PARTITION BY stage ORDER BY created_at DESC,eval_id DESC) AS rn
                   FROM evaluations WHERE job_id=? AND expect_id=?
                     AND reject_reason NOT LIKE 'llm_error%'
                 ) WHERE rn=1
               )""",
            (job_id, expect_id),
        )
        latest = {}
        for row in rows:
            ev = EvaluationResult.model_validate_json(row["result_json"])
            ev.eval_id = row["eval_id"]
            latest[ev.stage] = ev
        return latest

    def get_candidate_bundle(self, job_id: str, expect_id: str) -> CandidateDetailBundle | None:
        bundles = self._bundles(job_id, " AND c.expect_id=?", [expect_id], None, 1)
        return bundles[0] if bundles else None

    def list_candidate_bundles(
        self,
        job_id: str,
        states: list[CandidateState] | None = None,
        min_score: float | None = None,
        limit: int = 200,
    ) -> list[CandidateDetailBundle]:
        clause, args = _state_filter(states)
        return self._bundles(job_id, clause, args, min_score, limit)

    def _bundles(
        self, job_id: str, clause: str, args: list[str], min_score: float | None, limit: int
    ) -> list[CandidateDetailBundle]:
        # Look up each stage using the evaluation_stage index, in one SQLite snapshot.
        joins = " ".join(
            f"""LEFT JOIN evaluations {stage} ON {stage}.eval_id=(
                SELECT eval_id FROM evaluations
                WHERE expect_id=c.expect_id AND job_id=c.job_id AND stage='{stage}'
                  AND reject_reason NOT LIKE 'llm_error%'
                ORDER BY created_at DESC,eval_id DESC LIMIT 1
            )"""
            for stage in ("L1", "L2", "L3")
        )
        score = "coalesce(L3.score,L2.score,0)"
        rows = self.conn.execute(
            f"""SELECT c.*, L1.eval_id AS l1_id, L1.result_json AS l1,
                       L2.eval_id AS l2_id, L2.result_json AS l2,
                       L3.eval_id AS l3_id, L3.result_json AS l3
                FROM candidates c {joins}
                WHERE c.job_id=?{clause} AND (? IS NULL OR {score}>=?)
                ORDER BY {score} DESC,c.updated_at DESC,c.expect_id LIMIT ?""",
            (job_id, *args, min_score, min_score, limit),
        )
        bundles = []
        for row in rows:
            fields = _decode(row)
            evaluations = {}
            for stage in ("l1", "l2", "l3"):
                payload = fields.pop(stage)
                eval_id = fields.pop(stage + "_id")
                if payload is not None:
                    ev = EvaluationResult.model_validate_json(payload)
                    ev.eval_id = eval_id
                    evaluations[stage] = ev
            bundles.append(
                CandidateDetailBundle(
                    candidate=CandidateRecord.model_validate(fields), **evaluations
                )
            )
        return bundles

    def record_action(self, action: ActionRecord) -> ActionRecord:
        cursor = self.conn.execute(
            """INSERT INTO actions(
                   expect_id,job_id,account_id,action_type,status,payload_json,created_at
               ) VALUES(?,?,?,?,?,?,?)""",
            (
                action.expect_id,
                action.job_id,
                action.account_id or "default",
                action.action_type,
                action.status,
                json.dumps(action.payload, ensure_ascii=False),
                _timestamp(action.created_at),
            ),
        )
        return action.model_copy(update={"action_id": cursor.lastrowid})

    def count_actions_since(
        self,
        job_id: str,
        action_type: ActionType,
        since: datetime,
        *,
        account_id: str | None = None,
    ) -> int:
        if account_id is not None:
            return self.conn.execute(
                "SELECT count(*) FROM actions WHERE account_id=? AND action_type=? "
                "AND created_at>=? AND status != 'FAILED'",
                (account_id or "default", action_type, _timestamp(since)),
            ).fetchone()[0]
        return self.conn.execute(
            "SELECT count(*) FROM actions WHERE job_id=? AND action_type=? AND created_at>=? "
            "AND status != 'FAILED'",
            (job_id, action_type, _timestamp(since)),
        ).fetchone()[0]

    def set_risk_lock(
        self,
        account_id: str,
        reason: str,
        duration_hours: float,
        *,
        job_id: str = "",
    ) -> RiskCooldownLock:
        if duration_hours < 0:
            raise ValueError("duration_hours cannot be negative")
        acct = (account_id or "default").strip() or "default"
        now = utc_now()
        expires = now + timedelta(hours=duration_hours)
        with self.db.transaction():
            existing = self.get_active_risk_lock(acct)
            if existing is not None and existing.expires_at > expires:
                expires = existing.expires_at
            self.conn.execute(
                """INSERT INTO risk_locks(account_id,reason,locked_at,expires_at,job_id)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(account_id) DO UPDATE SET
                   reason=excluded.reason, locked_at=excluded.locked_at,
                   expires_at=excluded.expires_at, job_id=excluded.job_id""",
                (acct, reason, _timestamp(now), _timestamp(expires), job_id),
            )
        return RiskCooldownLock(
            account_id=acct, reason=reason, locked_at=now, expires_at=expires, job_id=job_id
        )

    def get_active_risk_lock(self, account_id: str = "default") -> RiskCooldownLock | None:
        acct = (account_id or "default").strip() or "default"
        row = self.conn.execute(
            "SELECT account_id,reason,locked_at,expires_at,job_id "
            "FROM risk_locks WHERE account_id=?",
            (acct,),
        ).fetchone()
        if not row:
            return None
        lock = RiskCooldownLock.model_validate(dict(row))
        if lock.expires_at <= utc_now():
            return None
        return lock

    def clear_risk_lock(self, account_id: str = "default") -> bool:
        acct = (account_id or "default").strip() or "default"
        return (
            self.conn.execute("DELETE FROM risk_locks WHERE account_id=?", (acct,)).rowcount > 0
        )

    def get_pipeline_stats(self, job_id: str, *, account_id: str = "default") -> dict[str, Any]:
        midnight = local_midnight_utc()
        one_hour_ago = utc_now() - timedelta(hours=1)
        acct = (account_id or "default").strip() or "default"
        latest = self.get_latest_run(job_id)
        lock = self.get_active_risk_lock(acct)
        counts = dict(
            self.conn.execute(
                "SELECT state,count(*) FROM candidates WHERE job_id=? GROUP BY state", (job_id,)
            )
        )
        return {
            "job_id": job_id,
            "account_id": acct,
            "total_candidates": sum(counts.values()),
            "by_state": counts,
            "actions_today": {
                a.value: self.count_actions_since(job_id, a, midnight) for a in ActionType
            },
            "account_actions_today": {
                a.value: self.count_actions_since(job_id, a, midnight, account_id=acct)
                for a in ActionType
            },
            "account_actions_last_hour": {
                ActionType.SEARCH.value: self.count_actions_since(
                    job_id, ActionType.SEARCH, one_hour_ago, account_id=acct
                )
            },
            "risk_lock": lock.model_dump(mode="json") if lock else None,
            "total_evaluations": self.conn.execute(
                "SELECT count(*) FROM evaluations WHERE job_id=?", (job_id,)
            ).fetchone()[0],
            "latest_run": latest.model_dump(mode="json") if latest else None,
        }

    def purge_old_artifacts(
        self, raw_dir: Path, screenshots_dir: Path, older_than_days: int
    ) -> dict[str, int]:
        if older_than_days < 0:
            raise ValueError("older_than_days cannot be negative")
        cutoff = (utc_now() - timedelta(days=older_than_days)).timestamp()
        counts = {"raw": 0, "screenshots": 0}
        for key, root in (("raw", raw_dir), ("screenshots", screenshots_dir)):
            if _linked_directory(root):
                continue
            for directory, dirs, files in os.walk(root):
                folder = Path(directory)
                dirs[:] = [d for d in dirs if not _linked_directory(folder / d)]
                for name in files:
                    path = folder / name
                    if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink()
                        counts[key] += 1
        return counts
