"""Passive market sampling and non-mutating profile suggestions."""

from collections import Counter
from statistics import quantiles
from typing import Any

from autoboss.cdp.client import CDPClient
from autoboss.cdp.network_sniffer import CDPNetworkSniffer
from autoboss.config import AppSettings, ProfileConfig
from autoboss.models import ActionRecord, ActionType, MarketAnalysis, MarketJobRecord

from .base import (
    BOSS_CITY_CODES,
    PassiveCollector,
    field_text,
    parse_salary_range_k,
    skill_names,
)
from .boss_recruiter import merge_query
from .rate_limiter import RateLimiter

MARKET_API_PATTERN = r"wapi/zpgeek/search/joblist\b"


def parse_market_jobs_payload(payload: dict[str, Any]) -> list[MarketJobRecord]:
    jobs = []
    for item in (payload.get("zpData") or {}).get("jobList") or []:
        if not isinstance(item, dict) or not (title := field_text(item, "jobName")):
            continue
        salary = field_text(item, "salaryDesc")
        low, high = parse_salary_range_k(salary)
        jobs.append(
            MarketJobRecord(
                job_name=title,
                company_name=field_text(item, "brandName"),
                city=field_text(item, "cityName"),
                salary_desc=salary,
                salary_k_min=low,
                salary_k_max=high,
                experience=field_text(item, "jobExperience"),
                degree=field_text(item, "jobDegree"),
                skills=skill_names(item.get("skills")),
                raw=item,
            )
        )
    return jobs


def analyze_market_jobs(jobs: list[MarketJobRecord], keyword: str, city: str) -> MarketAnalysis:
    salaries = []
    skills: Counter[str] = Counter()
    for job in jobs:
        if job.salary_k_min is not None and job.salary_k_max is not None:
            salaries.append((job.salary_k_min + job.salary_k_max) / 2)
        # Count postings mentioning a skill, including postings without a numeric salary.
        skills.update(list(dict.fromkeys(s.strip().casefold() for s in job.skills if s.strip())))
    top = skills.most_common(20)
    analysis = MarketAnalysis(
        keyword=keyword,
        city=city,
        total_jobs=len(jobs),
        top_skills=top,
        suggested_keywords=[s for s, _ in top[:10]],
    )
    if salaries:
        quartiles = (
            quantiles(salaries, n=4, method="inclusive") if len(salaries) > 1 else salaries * 3
        )
        analysis.salary_p25_k, analysis.salary_p50_k, analysis.salary_p75_k = quartiles
        analysis.suggested_salary_range_k = quartiles[0], quartiles[2]
    return analysis


def suggest_profile_updates(profile: ProfileConfig, analysis: MarketAnalysis) -> dict[str, Any]:
    existing = {word.strip().casefold() for word in profile.search.keywords}
    high = analysis.salary_p75_k
    return {
        "new_keywords": [s for s in analysis.suggested_keywords if s.casefold() not in existing],
        "suggested_salary_range_k": analysis.suggested_salary_range_k,
        "suggested_max_expected_salary_k": round(high * 1.10, 2) if high is not None else None,
        "top_skills": analysis.top_skills.copy(),
    }


class BossMarketCollector(PassiveCollector):
    def __init__(
        self,
        cdp: CDPClient,
        sniffer: CDPNetworkSniffer,
        rate_limiter: RateLimiter,
        settings: AppSettings,
    ):
        super().__init__(cdp, sniffer, rate_limiter)
        self.settings = settings

    async def scan_market(
        self, keyword: str, city: str, pages: int = 3
    ) -> tuple[list[MarketJobRecord], MarketAnalysis]:
        if pages < 1:
            raise ValueError("pages must be positive")
        self._check()
        self.rate_limiter.check_quota(ActionType.SEARCH)
        self.rate_limiter.repo.record_action(
            ActionRecord(
                job_id=self.rate_limiter.job_id,
                account_id=self.rate_limiter.account_id,
                action_type=ActionType.SEARCH,
                payload={"source": "market_scan", "keyword": keyword, "city": city},
            )
        )
        url = merge_query(
            self.settings.cdp.boss_market_url, query=keyword, city=BOSS_CITY_CODES.get(city, city)
        )
        jobs: list[MarketJobRecord] = []
        seen: set[str] = set()
        async for payload in self._pages(url, MARKET_API_PATTERN, pages):
            for job in parse_market_jobs_payload(payload):
                key = field_text(job.raw, "encryptJobId", "jobId")
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                jobs.append(job)
        return jobs, analyze_market_jobs(jobs, keyword, city)
