import pytest
from pydantic import ValidationError

from autoboss.config import JobConfig, RateLimitConfig, load_profile, load_settings
from autoboss.models import CandidateDetailBundle, CandidateRecord, EvaluationResult, Tier


def test_profile(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("job: {id: j, title: 工程师}\nsearch: {keywords: [Python]}", encoding="utf8")
    profile = load_profile(path)
    assert profile.job.title == "工程师"
    assert profile.search.keywords == ["Python"]
    assert profile.profile_hash() == load_profile(path).profile_hash()
    profile.job.title = "New title"
    assert profile.profile_hash() != load_profile(path).profile_hash()
    with pytest.raises(ValidationError):
        JobConfig(id="j", title="x", salary_range_k=(50, 10))
    with pytest.raises(ValidationError):
        RateLimitConfig(scroll_delay_sec=(-1, 2))


def test_settings_precedence(tmp_path, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text("cdp: {port: 9223}")
    env = tmp_path / ".env"
    env.write_text("AUTOBOSS_CDP_PORT=9224\nAUTOBOSS_LLM_API_KEY=test-only")
    monkeypatch.setenv("AUTOBOSS_CDP_PORT", "9225")
    monkeypatch.setenv("AUTOBOSS_LLM_API_KEY", "ignored")
    monkeypatch.delenv("AUTOBOSS_LLM_API_KEY")
    settings = load_settings(path, dotenv_path=env)
    assert settings.cdp.port == 9225
    assert settings.llm.api_key == "test-only"


def test_bundle_priority():
    candidate = CandidateRecord(job_id="j", expect_id="e")
    assert candidate.first_seen_at.tzinfo is not None
    bundle = CandidateDetailBundle(candidate=candidate)
    assert bundle.best_score == 0
    bundle.l1 = EvaluationResult(job_id="j", expect_id="e", stage="L1", passed=True, score=100)
    assert bundle.best_score == 0
    bundle.l2 = EvaluationResult(
        job_id="j", expect_id="e", stage="L2", passed=True, score=90, tier="A"
    )
    assert bundle.best_tier == Tier.A
    bundle.l3 = EvaluationResult(
        job_id="j", expect_id="e", stage="L3", passed=False, score=50, tier="C"
    )
    assert (bundle.best_score, bundle.best_tier) == (50, Tier.C)
