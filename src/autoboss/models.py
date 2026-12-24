"""Core domain models shared across all AutoBoss modules."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class CandidateState(StrEnum):
    """Lifecycle states of a candidate inside a recruiting job pipeline."""

    COLLECTED = "COLLECTED"
    L1_REJECTED = "L1_REJECTED"
    L1_PASSED = "L1_PASSED"
    L2_LOW = "L2_LOW"
    L2_SHORTLISTED = "L2_SHORTLISTED"
    L3_REVIEWED = "L3_REVIEWED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    GREETED = "GREETED"
    SKIPPED = "SKIPPED"


class EvaluationStage(StrEnum):
    """Funnel evaluation stage."""

    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class Tier(StrEnum):
    """Candidate quality tier."""

    S = "S"
    A = "A"
    B = "B"
    C = "C"


class ActionType(StrEnum):
    """Auditable platform actions counted against rate limits."""

    SEARCH = "SEARCH"
    DETAIL_VIEW = "DETAIL_VIEW"
    GREET = "GREET"


class WorkExperience(BaseModel):
    """Single work history entry."""

    company: str = ""
    title: str = ""
    start_date: str = ""
    end_date: str = ""
    duration_text: str = ""
    description: str = ""


class Education(BaseModel):
    """Single education entry."""

    school: str = ""
    major: str = ""
    degree: str = ""
    start_date: str = ""
    end_date: str = ""


class CandidateRecord(BaseModel):
    """Normalized candidate record stored in SQLite."""

    expect_id: str
    job_id: str
    source: str = "boss_recruiter"
    name: str = ""
    name_masked: str = ""
    gender: str = ""
    age: int | None = None
    years_experience: float | None = None
    education: str = ""
    school: str = ""
    city: str = ""
    expected_position: str = ""
    salary_text: str = ""
    salary_k_min: float | None = None
    salary_k_max: float | None = None
    active_status: str = ""
    apply_status: str = ""
    already_contacted: bool = False
    keyword_matched: str = ""
    skills: list[str] = Field(default_factory=list)
    summary_text: str = ""
    work_experiences: list[WorkExperience] = Field(default_factory=list)
    educations: list[Education] = Field(default_factory=list)
    raw_summary: dict[str, Any] = Field(default_factory=dict)
    detail_text: str = ""
    raw_detail: dict[str, Any] = Field(default_factory=dict)
    share_url: str = ""
    screenshot_paths: list[str] = Field(default_factory=list)
    state: CandidateState = CandidateState.COLLECTED
    first_seen_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class EvaluationResult(BaseModel):
    """Evaluation output produced by L1 rules, L2 text LLM, or L3 deep review."""

    eval_id: int | None = None
    expect_id: str
    job_id: str
    stage: EvaluationStage
    passed: bool
    score: float = 0.0
    tier: Tier | None = None
    model: str = ""
    match_highlights: list[str] = Field(default_factory=list)
    gaps_or_risks: list[str] = Field(default_factory=list)
    must_have_checks: dict[str, str] = Field(default_factory=dict)
    interview_questions: list[str] = Field(default_factory=list)
    greeting_draft: str = ""
    need_deep_dive: bool = False
    reject_reason: str = ""
    reasoning: str = ""
    token_usage: dict[str, int] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class MarketJobRecord(BaseModel):
    """Public job listing captured for market salary/skill calibration."""

    job_name: str
    company_name: str = ""
    city: str = ""
    salary_desc: str = ""
    salary_k_min: float | None = None
    salary_k_max: float | None = None
    experience: str = ""
    degree: str = ""
    skills: list[str] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class MarketAnalysis(BaseModel):
    """Aggregated market benchmark derived from MarketJobRecord list."""

    keyword: str
    city: str
    total_jobs: int
    salary_p25_k: float | None = None
    salary_p50_k: float | None = None
    salary_p75_k: float | None = None
    top_skills: list[tuple[str, int]] = Field(default_factory=list)
    suggested_keywords: list[str] = Field(default_factory=list)
    suggested_salary_range_k: tuple[float, float] | None = None


class RunStats(BaseModel):
    """Funnel counters and token accounting for a single pipeline run."""

    scanned: int = 0
    new_candidates: int = 0
    duplicates_skipped: int = 0
    l1_passed: int = 0
    l1_rejected: int = 0
    l2_shortlisted: int = 0
    l2_low: int = 0
    l3_reviewed: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    circuit_broken: bool = False
    circuit_break_reason: str = ""


class RunRecord(BaseModel):
    """Persistent execution record of one pipeline run."""

    run_id: str
    job_id: str
    mode: str = "full"
    started_at: datetime = Field(default_factory=utc_now)
    ended_at: datetime | None = None
    status: str = "RUNNING"
    stats: RunStats = Field(default_factory=RunStats)
    checkpoint: dict[str, Any] = Field(default_factory=dict)


class ActionRecord(BaseModel):
    """Audit log row for platform actions and daily/hourly quota enforcement."""

    action_id: int | None = None
    expect_id: str = ""
    job_id: str
    account_id: str = "default"
    action_type: ActionType
    status: str = "SUCCESS"
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class RiskCooldownLock(BaseModel):
    """Persistent account-level cooldown lock written when platform risk triggers."""

    account_id: str = "default"
    reason: str
    locked_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    job_id: str = ""


class CandidateDetailBundle(BaseModel):
    """Joined view of candidate record + latest evaluations for reporting & MCP."""

    candidate: CandidateRecord
    l1: EvaluationResult | None = None
    l2: EvaluationResult | None = None
    l3: EvaluationResult | None = None

    @property
    def best_score(self) -> float:
        if self.l3 is not None:
            return self.l3.score
        if self.l2 is not None:
            return self.l2.score
        return 0.0

    @property
    def best_tier(self) -> Tier | None:
        if self.l3 is not None and self.l3.tier is not None:
            return self.l3.tier
        if self.l2 is not None and self.l2.tier is not None:
            return self.l2.tier
        return None
