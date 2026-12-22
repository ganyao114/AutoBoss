"""Offline workflow tests with real SQLite, screeners, and reports."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from autoboss import pipeline
from autoboss.cdp import CDPClient
from autoboss.collector import (
    ApprovalRequiredError,
    BossRecruiterCollector,
    CircuitBreakerError,
    QuotaExceededError,
    build_demo_candidates,
)
from autoboss.config import AppSettings, load_profile
from autoboss.models import ActionRecord, ActionType, CandidateState
from autoboss.pipeline import (
    greet_approved_candidates,
    open_repository,
    run_market_calibration,
    run_screening_pipeline,
    update_review_decisions,
)
from autoboss.screener import MockLLMClient


@pytest.fixture
def profile():
    return load_profile("config/profile.example.yaml")


@pytest.fixture
def settings(tmp_path):
    return AppSettings(
        storage={
            "db_path": str(tmp_path / "db.sqlite"),
            "raw_dir": str(tmp_path / "raw"),
            "reports_dir": str(tmp_path / "reports"),
            "screenshots_dir": str(tmp_path / "images"),
        }
    )


async def test_demo_persistence_and_cooldown(profile, settings, monkeypatch):
    images = []
    complete = MockLLMClient.complete_json

    async def capture(self, **kwargs):
        images.extend(kwargs.get("image_paths") or [])
        return await complete(self, **kwargs)

    monkeypatch.setattr(MockLLMClient, "complete_json", capture)
    result = await run_screening_pipeline(profile, settings, mode="demo")
    stats = result.run.stats
    assert result.run.status == "COMPLETED" and result.run.ended_at
    assert stats.scanned == stats.new_candidates == 10
    assert (stats.l1_rejected, stats.l1_passed) == (4, 6)
    assert (stats.l2_low, stats.l2_shortlisted, stats.l3_reviewed) == (2, 4, 4)
    assert stats.prompt_tokens and stats.completion_tokens and not stats.errors
    assert images and all(Path(p).is_file() for p in images)
    assert not result.notified
    for filename in (result.markdown_report_path, result.csv_report_path):
        assert Path(filename).stat().st_size > 0
        assert "sample_cand_02" in Path(filename).read_text(encoding="utf-8-sig")
    with open_repository(settings) as repo:
        assert repo.get_latest_run(profile.job.id) == result.run
        bundles = repo.list_candidate_bundles(profile.job.id)
        assert len(bundles) == 10
        assert all(b.l1 and bool(b.l2) == b.l1.passed for b in bundles)
        assert sum(bool(b.l3 and b.l3.greeting_draft) for b in bundles) == 4
    again = await run_screening_pipeline(profile, settings, mode="demo", export_reports=False)
    assert again.run.stats.duplicates_skipped == 10
    assert again.run.stats.new_candidates == again.run.stats.prompt_tokens == 0
    assert not again.markdown_report_path
    with open_repository(settings) as repo:
        assert repo.get_pipeline_stats(profile.job.id)["total_evaluations"] == 20


async def test_local_files(profile, settings, tmp_path):
    settings.llm.api_key = "mock-must-win"
    for ext in ("txt", "md"):
        (tmp_path / f"cv.{ext}").write_text(
            f"姓名：李明 {ext}\n本科 5年工作经验 上海 Python AI Agent MCP 生产环境 RAG",
            encoding="utf-8",
        )
    result = await run_screening_pipeline(
        profile, settings, mode="local", local_dir=tmp_path, use_mock_llm=True, skip_l3=True
    )
    assert result.run.stats.new_candidates == 2
    assert all(b.l2 and not b.l3 for b in result.top_candidates)
    assert result.run.stats.errors == 0
    with pytest.raises(ValueError, match="local_dir"):
        await run_screening_pipeline(profile, settings, mode="local")
    with pytest.raises(ValueError, match="mode"):
        await run_screening_pipeline(profile, settings, mode="other")


async def test_review_and_preview(profile, settings, monkeypatch):
    result = await run_screening_pipeline(profile, settings, mode="demo")
    first, second, third = [b.candidate.expect_id for b in result.top_candidates[:3]]
    job = profile.job.id
    with open_repository(settings) as repo:
        assert update_review_decisions(repo, job, [first, "absent"], "approve") == {
            "updated": [first],
            "not_found": ["absent"],
        }
        update_review_decisions(repo, job, [second], "reject")
        update_review_decisions(repo, job, [third], "skip")
    discover = AsyncMock(side_effect=AssertionError("unexpected Chrome connection"))
    monkeypatch.setattr(pipeline, "select_target_ws_url", discover)
    entries = await greet_approved_candidates(profile, settings, expect_ids=[first, second, third])
    assert entries == [
        {
            "expect_id": first,
            "message": result.top_candidates[0].l3.greeting_draft,
            "dry_run": True,
            "sent": False,
        }
    ]
    assert await greet_approved_candidates(profile, settings, expect_ids=[]) == []
    assert (
        await greet_approved_candidates(profile, settings, expect_ids=[second], dry_run=False) == []
    )
    discover.assert_not_called()
    with open_repository(settings) as repo:
        assert repo.get_candidate(job, first).state == CandidateState.APPROVED
        assert repo.get_pipeline_stats(job)["actions_today"]["GREET"] == 0
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(BossRecruiterCollector, "send_greeting", send)
    skipped = await greet_approved_candidates(
        profile,
        settings,
        dry_run=False,
        custom_message="Hello",
        cdp_client=MagicMock(spec=CDPClient),
    )
    send.assert_not_awaited()
    assert skipped[0]["status"] == "skipped_non_boss"


async def test_partial_collection_and_resume(profile, settings, monkeypatch):
    client = MagicMock(spec=CDPClient)
    exc = CircuitBreakerError("captcha")
    exc.checkpoint = {"keyword_idx": 2, "collected": 2}
    exc.partial_candidates = build_demo_candidates(profile.job.id)[:2]
    for candidate in exc.partial_candidates:
        candidate.source = "boss_recruiter"
    collect = AsyncMock(side_effect=[exc, ([], {"keyword_idx": 1}), ([], {})])
    monkeypatch.setattr(BossRecruiterCollector, "fetch_candidate_detail", AsyncMock())
    factory = MagicMock(wraps=pipeline.create_llm_client)
    monkeypatch.setattr(pipeline, "create_llm_client", factory)
    monkeypatch.setattr(BossRecruiterCollector, "collect_candidates", collect)
    opts = dict(cdp_client=client, use_mock_llm=True)
    result = await run_screening_pipeline(profile, settings, **opts)
    factory.assert_not_called()
    assert result.run.status == "CIRCUIT_BROKEN"
    assert result.run.stats.circuit_break_reason == "captcha"
    assert result.run.stats.scanned == 2 and not result.run.stats.l3_reviewed
    with open_repository(settings) as repo:
        saved = repo.get_latest_run(profile.job.id)
        assert saved.checkpoint["next_keyword_idx"] == 2
        assert len(repo.list_candidates(profile.job.id, [CandidateState.COLLECTED])) == 2
        repo.start_run(pipeline.RunRecord(job_id=profile.job.id, run_id="other", mode="local"))
    resumed = await run_screening_pipeline(profile, settings, resume=True, **opts)
    assert resumed.run.stats.l1_passed + resumed.run.stats.l1_rejected == 2
    assert collect.await_args.kwargs["start_keyword_idx"] == 2
    await run_screening_pipeline(profile, settings, resume=True, **opts)
    assert collect.await_args.kwargs["start_keyword_idx"] == 0
    client.close.assert_not_called()


@pytest.mark.parametrize(
    "error", [CircuitBreakerError("risk"), QuotaExceededError(ActionType.DETAIL_VIEW, 1, 1)]
)
async def test_detail_halt_and_owned_cleanup(profile, settings, monkeypatch, error):
    client = MagicMock(spec=CDPClient)
    monkeypatch.setattr(pipeline, "select_target_ws_url", AsyncMock(return_value=("ws://mock", {})))
    monkeypatch.setattr(pipeline, "CDPClient", MagicMock(return_value=client))
    monkeypatch.setattr(
        BossRecruiterCollector,
        "collect_candidates",
        AsyncMock(return_value=(build_demo_candidates(profile.job.id), {"keyword_idx": 1})),
    )
    fetch = AsyncMock(side_effect=error)
    monkeypatch.setattr(BossRecruiterCollector, "fetch_candidate_detail", fetch)
    result = await run_screening_pipeline(profile, settings, use_mock_llm=True)
    assert result.run.stats.circuit_broken == isinstance(error, CircuitBreakerError)
    assert result.run.stats.l3_reviewed == 0
    fetch.assert_awaited_once()
    client.close.assert_awaited_once()


async def test_market(profile, settings):
    data = await run_market_calibration("AI Agent", "上海", settings, profile=profile, demo=True)
    market = data["analysis"]
    assert market["total_jobs"] == 12
    assert market["salary_p25_k"] <= market["salary_p50_k"] <= market["salary_p75_k"]
    assert data["suggestions"]["top_skills"] == market["top_skills"]


async def test_exhausted_quota_never_opens_browser(profile, settings, monkeypatch):
    profile.rate_limit.daily_max_greetings = 1
    result = await run_screening_pipeline(profile, settings, mode="demo")
    ids = [b.candidate.expect_id for b in result.top_candidates[:2]]
    with open_repository(settings) as repo:
        update_review_decisions(repo, profile.job.id, ids, "approve")
    assert len(await greet_approved_candidates(profile, settings)) == 1
    with open_repository(settings) as repo:
        repo.record_action(ActionRecord(job_id=profile.job.id, action_type=ActionType.GREET))
    discover = AsyncMock(side_effect=AssertionError("quota exhausted"))
    monkeypatch.setattr(pipeline, "select_target_ws_url", discover)
    assert await greet_approved_candidates(profile, settings) == []
    assert await greet_approved_candidates(profile, settings, dry_run=False) == []
    discover.assert_not_called()


async def test_failure_closes_model_and_finalizes_run(profile, settings, monkeypatch):
    client = MockLLMClient()
    close = AsyncMock()
    monkeypatch.setattr(client, "aclose", close)
    monkeypatch.setattr(pipeline, "create_llm_client", MagicMock(return_value=client))
    monkeypatch.setattr(
        pipeline.L2TextScreener,
        "evaluate_batch",
        AsyncMock(side_effect=RuntimeError("batch failed")),
    )
    with pytest.raises(RuntimeError, match="batch failed"):
        await run_screening_pipeline(profile, settings, mode="demo")
    close.assert_awaited_once()
    with open_repository(settings) as repo:
        run = repo.get_latest_run(profile.job.id)
        assert run.status == "FAILED" and run.ended_at


async def test_resume_shortlist_and_failed_l3(profile, settings, monkeypatch):
    records = build_demo_candidates(profile.job.id)
    for cand in records:
        cand.source = "boss_recruiter"
    collect = AsyncMock(side_effect=[(records, {"keyword_idx": 5}), ([], {}), ([], {})])
    monkeypatch.setattr(BossRecruiterCollector, "collect_candidates", collect)
    fetch = AsyncMock(side_effect=CircuitBreakerError("risk"))
    monkeypatch.setattr(BossRecruiterCollector, "fetch_candidate_detail", fetch)
    opts = dict(cdp_client=MagicMock(spec=CDPClient), use_mock_llm=True, export_reports=False)
    first = await run_screening_pipeline(profile, settings, **opts)
    assert first.run.status == "CIRCUIT_BROKEN"
    fetch.side_effect = None
    with monkeypatch.context() as patch:

        async def fail(self, cand):
            return pipeline.EvaluationResult(
                job_id=cand.job_id,
                expect_id=cand.expect_id,
                stage="L3",
                passed=False,
                reject_reason="llm_error: timeout",
                tier="C",
            )

        patch.setattr(pipeline.L3DeepReviewer, "evaluate_one", fail)
        second = await run_screening_pipeline(profile, settings, resume=True, **opts)
        assert collect.await_args.kwargs["start_keyword_idx"] == 0
        assert second.run.stats.errors == first.run.stats.l2_shortlisted > 0
        assert second.top_candidates[0].best_score > 0
    third = await run_screening_pipeline(profile, settings, resume=True, **opts)
    assert third.run.stats.l3_reviewed == first.run.stats.l2_shortlisted
    assert not third.run.stats.l2_shortlisted


async def test_preserve_decisions(profile, settings):
    profile.search.dedup_cooldown_days = 0
    result = await run_screening_pipeline(profile, settings, mode="demo")
    job = profile.job.id
    states = [
        CandidateState.APPROVED,
        CandidateState.GREETED,
        CandidateState.REJECTED,
        CandidateState.SKIPPED,
    ]
    ids = [b.candidate.expect_id for b in result.top_candidates[:4]]
    with open_repository(settings) as repo:
        for eid, state in zip(ids, states, strict=True):
            repo.update_candidate_state(job, eid, state)
        assert update_review_decisions(repo, job, [ids[1]], "approve")["skipped"] == [ids[1]]
    await run_screening_pipeline(profile, settings, mode="demo")
    with open_repository(settings) as repo:
        assert [repo.get_candidate(job, eid).state for eid in ids] == states


async def test_resume_l1_without_repeat(profile, settings, monkeypatch):
    job = profile.job.id
    cand = build_demo_candidates(job)[0]
    cand.source = "boss_recruiter"
    cand.state = CandidateState.L1_PASSED
    with open_repository(settings) as repo:
        repo.upsert_candidate(cand)
    monkeypatch.setattr(
        BossRecruiterCollector, "collect_candidates", AsyncMock(return_value=([], {}))
    )
    result = await run_screening_pipeline(
        profile,
        settings,
        resume=True,
        skip_l3=True,
        use_mock_llm=True,
        cdp_client=MagicMock(spec=CDPClient),
    )
    assert result.run.stats.l1_passed == 0
    assert result.top_candidates[0].l2 is not None


@pytest.mark.parametrize(
    "halt", [CircuitBreakerError("risk"), QuotaExceededError(ActionType.GREET, 1, 1)]
)
async def test_greeting_partial_results(profile, settings, monkeypatch, halt):
    with open_repository(settings) as repo:
        for cand in build_demo_candidates(profile.job.id)[:4]:
            cand.source = "boss_recruiter"
            cand.state = CandidateState.APPROVED
            repo.upsert_candidate(cand)
    send = AsyncMock(side_effect=[True, ApprovalRequiredError("revoked"), halt])
    monkeypatch.setattr(BossRecruiterCollector, "send_greeting", send)
    results = await greet_approved_candidates(
        profile, settings, dry_run=False, cdp_client=MagicMock(spec=CDPClient)
    )
    assert [r["sent"] for r in results] == [True, False, False]
    assert results[-1]["status"] == type(halt).__name__


async def test_browser_patterns(profile, settings, monkeypatch):
    client = MagicMock(spec=CDPClient)
    sniffers = MagicMock(wraps=pipeline.CDPNetworkSniffer)
    monkeypatch.setattr(pipeline, "CDPNetworkSniffer", sniffers)
    monkeypatch.setattr(
        BossRecruiterCollector, "collect_candidates", AsyncMock(return_value=([], {}))
    )
    await run_screening_pipeline(profile, settings, cdp_client=client)
    assert sniffers.call_args.kwargs["patterns"] == (
        *pipeline.LIST_API_PATTERNS,
        *pipeline.DETAIL_API_PATTERNS,
    )
    scan = AsyncMock(return_value=([], MagicMock()))
    monkeypatch.setattr(pipeline.BossMarketCollector, "scan_market", scan)
    await run_market_calibration("AI", "上海", settings, cdp_client=client)
    assert sniffers.call_args.kwargs["patterns"] == (pipeline.MARKET_API_PATTERN,)


def test_null_limits_and_report_filename(profile, settings, tmp_path):
    with open_repository(settings) as repo:
        repo.upsert_job(profile, "rate_limit: null")
    assert pipeline.pipeline_status(settings, profile.job.id)["remaining_today"]["GREET"] > 0
    for char in '/\\:*?"<>|':
        profile.job.id = "bad" + char
        with pytest.raises(ValueError, match="Unsafe"):
            pipeline.export_existing_reports(profile, settings, tmp_path)
