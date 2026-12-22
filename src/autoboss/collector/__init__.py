"""Core BOSS collectors and normalization helpers."""

from .base import CollectorProtocol, parse_age, parse_salary_range_k, parse_years_experience
from .boss_inbox import (
    INBOX_API_PATTERNS,
    INBOX_URL,
    BossInboxCollector,
    InboundCandidateInspection,
    InboundCandidateSummary,
    parse_inbox_header_metadata,
)
from .boss_market import (
    MARKET_API_PATTERN,
    BossMarketCollector,
    analyze_market_jobs,
    parse_market_jobs_payload,
    suggest_profile_updates,
)
from .boss_recruiter import (
    DETAIL_API_PATTERNS,
    LIST_API_PATTERNS,
    BossRecruiterCollector,
    parse_recruiter_detail_payload,
    parse_recruiter_list_payload,
)
from .demo import build_demo_candidates, build_demo_market_jobs
from .local_files import LocalResumeCollector
from .rate_limiter import (
    ApprovalRequiredError,
    CircuitBreakerError,
    QuotaExceededError,
    RateLimiter,
)

__all__ = [
    "ApprovalRequiredError",
    "BossInboxCollector",
    "BossMarketCollector",
    "BossRecruiterCollector",
    "CircuitBreakerError",
    "CollectorProtocol",
    "DETAIL_API_PATTERNS",
    "INBOX_API_PATTERNS",
    "INBOX_URL",
    "InboundCandidateInspection",
    "InboundCandidateSummary",
    "LIST_API_PATTERNS",
    "LocalResumeCollector",
    "MARKET_API_PATTERN",
    "QuotaExceededError",
    "RateLimiter",
    "analyze_market_jobs",
    "build_demo_candidates",
    "build_demo_market_jobs",
    "parse_age",
    "parse_inbox_header_metadata",
    "parse_market_jobs_payload",
    "parse_recruiter_detail_payload",
    "parse_recruiter_list_payload",
    "parse_salary_range_k",
    "parse_years_experience",
    "suggest_profile_updates",
]
