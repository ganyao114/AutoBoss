import os
from datetime import timedelta

import pytest

from autoboss.config import JobConfig, ProfileConfig
from autoboss.models import (
    ActionRecord,
    ActionType,
    CandidateRecord,
    CandidateState,
    EvaluationResult,
    EvaluationStage,
    RunRecord,
    utc_now,
)
from autoboss.storage import AutoBossRepository, Database


@pytest.fixture
def repo(tmp_path):
    db = Database(tmp_path / "nested" / "db.sqlite")
    try:
        db.init_schema()
        yield AutoBossRepository(db)
    finally:
        db.close()


def test_schema_and_rollback(repo):
    db = repo.db
    db.init_schema()
    assert db.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(RuntimeError), db.transaction():
        repo.upsert_candidate(CandidateRecord(job_id="j", expect_id="a"))
        raise RuntimeError
    assert repo.get_candidate_bundle("j", "a") is None


def test_profile_and_run(repo):
    profile = ProfileConfig(job=JobConfig(id="j", title="t"))
    repo.upsert_job(profile)
    profile.job.title = "other"
    repo.upsert_job(profile, "yaml")
    (row,) = repo.db.conn.execute("SELECT * FROM jobs")
    assert (row["title"], row["profile_hash"], row["profile_yaml"]) == (
        "other",
        profile.profile_hash(),
        "yaml",
    )
    assert repo.get_latest_run("j") is None
    run = repo.start_run(RunRecord(job_id="j", run_id="1"))
    run.stats.scanned = 10
    run.checkpoint = {"cursor": [1, "中文"]}
    run.status = "PAUSED"
    run.ended_at = utc_now()
    repo.update_run(run)
    repo.start_run(RunRecord(job_id="j", run_id="2", started_at=utc_now() - timedelta(days=1)))
    assert repo.get_latest_run("j") == run
    assert repo.get_pipeline_stats("j")["latest_run"]["stats"]["scanned"] == 10


def test_candidate_merge(repo):
    c = CandidateRecord(
        job_id="j",
        expect_id="a",
        name="王",
        skills=["C++"],
        work_experiences=[{"company": "公司"}],
        educations=[{"degree": "本科"}],
        raw_summary={"age": 33},
        already_contacted=True,
    )
    assert repo.upsert_candidate(c) == (c, True)
    assert repo.get_candidate("j", "a") == c
    assert repo.update_candidate_state("j", "a", CandidateState.APPROVED)
    assert repo.update_candidate_detail(
        "j", "a", detail_text="详细", raw_detail={"x": 1}, screenshot_paths=["x.png"]
    )
    assert repo.update_candidate_detail("j", "a", share_url="link")
    merged, new = repo.upsert_candidate(
        CandidateRecord(
            job_id="j",
            expect_id="a",
            city="上海",
            detail_text="",
            screenshot_paths=[],
            raw_detail={},
        )
    )
    assert not new and merged == repo.get_candidate("j", "a")
    assert merged.first_seen_at == c.first_seen_at
    assert merged.city == "上海" and merged.already_contacted
    assert (merged.detail_text, merged.raw_detail, merged.screenshot_paths, merged.share_url) == (
        "详细",
        {"x": 1},
        ["x.png"],
        "link",
    )
    assert not repo.update_candidate_detail("k", "a")
    assert not repo.update_candidate_state("k", "a", CandidateState.GREETED)
    assert repo.upsert_candidate(CandidateRecord(job_id="k", expect_id="a"))[1]
    assert repo.list_candidates("j", [CandidateState.APPROVED]) == [merged]
    assert repo.list_candidates("j", []) == []
    assert repo.get_pipeline_stats("j")["by_state"] == {"APPROVED": 1}


def test_latest_and_ranking(repo):
    now = utc_now()
    for key in "abc":
        repo.upsert_candidate(CandidateRecord(job_id="j", expect_id=key))

    def save(key, stage, score, when=now):
        return repo.save_evaluation(
            EvaluationResult(
                job_id="j",
                expect_id=key,
                stage=stage,
                score=score,
                passed=True,
                created_at=when,
                token_usage={"prompt": 7},
                tier="A",
            )
        )

    save("c", "L1", 100)
    assert not repo.is_recently_evaluated("j", "c", 30)
    save("a", "L2", 99)
    save("a", "L3", 95)
    latest = save("a", "L3", 60)
    save("a", "L3", 100, now - timedelta(days=1))
    save("b", "L2", 85, now - timedelta(days=31))
    assert latest.eval_id and repo.get_latest_evaluations("j", "a")[EvaluationStage.L3] == latest
    assert repo.get_candidate_bundle("j", "a").best_score == 60
    assert repo.is_recently_evaluated("j", "a", 30)
    assert not repo.is_recently_evaluated("j", "a", 0)
    assert not repo.is_recently_evaluated("j", "b", 30)
    assert not repo.is_recently_evaluated("other", "a", 30)
    assert [b.best_score for b in repo.list_candidate_bundles("j")] == [85, 60, 0]
    assert repo.list_candidate_bundles("j", limit=1)[0].candidate.expect_id == "b"
    assert len(repo.list_candidate_bundles("j", [CandidateState.COLLECTED], min_score=80)) == 1
    assert repo.get_pipeline_stats("j")["total_evaluations"] == 6


def test_quota(repo, monkeypatch):
    now = utc_now()
    monkeypatch.setattr("autoboss.storage.repository.utc_now", lambda: now)
    for job, when in [("j", now), ("k", now), ("j", now - timedelta(days=2))]:
        assert repo.record_action(
            ActionRecord(job_id=job, created_at=when, action_type="GREET")
        ).action_id
    assert repo.count_actions_since("j", ActionType.GREET, now) == 1
    assert repo.get_pipeline_stats("j")["actions_today"]["GREET"] == 1


def test_retention(repo, tmp_path):
    raw, shots = tmp_path / "raw", tmp_path / "shots"
    for root in (raw, shots):
        (root / "nested").mkdir(parents=True)
        old = root / "nested" / "old"
        old.touch()
        os.utime(old, (1000000000, 1000000000))
        (root / "new").touch()
    assert repo.purge_old_artifacts(raw, shots, 14) == {"raw": 1, "screenshots": 1}
    assert (raw / "new").exists() and (shots / "new").exists()
    assert not (raw / "nested" / "old").exists()


def test_transient_failures(repo):
    repo.upsert_candidate(CandidateRecord(job_id="j", expect_id="a"))
    failure = EvaluationResult(
        job_id="j",
        expect_id="a",
        stage="L2",
        passed=False,
        reject_reason="llm_error: timeout",
        tier="C",
    )
    repo.save_evaluation(failure)
    assert not repo.is_recently_evaluated("j", "a", 30)
    repo.save_evaluation(
        EvaluationResult(job_id="j", expect_id="a", stage="L2", passed=True, score=98, tier="S")
    )
    repo.save_evaluation(
        failure.model_copy(update={"stage": EvaluationStage.L3, "created_at": utc_now()})
    )
    assert set(repo.get_latest_evaluations("j", "a")) == {EvaluationStage.L2}
    (bundle,) = repo.list_candidate_bundles("j", min_score=95)
    assert (bundle.best_score, bundle.best_tier, bundle.l3) == (98, "S", None)


def test_failed_actions_do_not_consume_quota(repo):
    for status in ("FAILED", "PENDING", "UNKNOWN", "SUCCESS"):
        repo.record_action(ActionRecord(job_id="j", action_type="GREET", status=status))
    assert repo.get_pipeline_stats("j")["actions_today"]["GREET"] == 3
