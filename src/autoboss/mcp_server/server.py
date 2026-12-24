"""FastMCP interface for Agent-driven BOSS Zhipin sourcing and screening."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

from fastmcp import FastMCP

from autoboss.config import (
    AppSettings,
    FilterL1Config,
    JobConfig,
    ProfileConfig,
    ScoringRubricConfig,
    SearchConfig,
    load_profile,
    load_settings,
)
from autoboss.models import (
    CandidateDetailBundle,
    CandidateRecord,
    CandidateState,
    EvaluationResult,
    EvaluationStage,
    Tier,
)
from autoboss.pipeline import (
    check_environment,
    clear_risk_lock,
    export_existing_reports,
    fetch_single_candidate_detail,
    greet_approved_candidates,
    inspect_inbound_candidate,
    launch_login_browser,
    list_inbound_candidates,
    open_repository,
    pipeline_status,
    run_market_calibration,
    run_screening_pipeline,
    save_agent_evaluation,
    save_job_profile,
    update_review_decisions,
)
from autoboss.screener.pii import mask_name, mask_text_pii

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SETTINGS = "config/settings.yaml"
DEFAULT_PROFILE = "config/profile.yaml"


def _workdir() -> Path:
    env_dir = os.environ.get("AUTOBOSS_WORKDIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return _REPO_ROOT


def _resolve_path(raw: str | Path) -> Path:
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (_workdir() / path)


def _load_resolved_settings(
    settings_path: str = DEFAULT_SETTINGS, account_id: str | None = None
) -> AppSettings:
    resolved_settings = _resolve_path(settings_path)
    dotenv = _workdir() / ".env"
    settings = load_settings(
        resolved_settings if resolved_settings.exists() else None,
        dotenv_path=dotenv if dotenv.exists() else None,
    )
    if account_id is not None and account_id.strip():
        settings.cdp.account_id = settings.cdp._validate_account_id(account_id)
    settings.cdp.user_data_dir = str(_resolve_path(settings.cdp.user_data_dir))
    settings.storage.db_path = str(_resolve_path(settings.storage.db_path))
    settings.storage.raw_dir = str(_resolve_path(settings.storage.raw_dir))
    settings.storage.screenshots_dir = str(_resolve_path(settings.storage.screenshots_dir))
    settings.storage.reports_dir = str(_resolve_path(settings.storage.reports_dir))
    return settings


def _load_resolved_profile(profile_path: str = DEFAULT_PROFILE) -> tuple[ProfileConfig, Path]:
    resolved = _resolve_path(profile_path)
    return load_profile(resolved), resolved


def _display_name(candidate: CandidateRecord) -> str:
    masked = candidate.name_masked
    if not masked or (candidate.name and candidate.name in masked):
        masked = mask_name(candidate.name, candidate.expect_id)
    return mask_text_pii(masked)


def _candidate_payload(bundle: CandidateDetailBundle, mask: bool) -> dict[str, Any]:
    payload = bundle.model_dump(mode="json", exclude={"candidate": {"raw_summary", "raw_detail"}})
    if not mask:
        return payload
    candidate = payload["candidate"]
    name = candidate.pop("name").strip()
    masked = _display_name(bundle.candidate)
    candidate["name_masked"] = masked

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            text = mask_text_pii(value)
            return text.replace(name, masked) if name else text
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            return {
                key: item
                if key in {"expect_id", "job_id", "name_masked", "screenshot_paths"}
                else clean(item)
                for key, item in value.items()
            }
        return value

    return clean(payload)


mcp = FastMCP("AutoBoss")


@mcp.tool()
async def autoboss_launch_browser(
    settings_path: str = DEFAULT_SETTINGS,
    start_url: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Launch isolated Chrome/Edge on CDP port 9222 for manual BOSS login (per account_id)."""
    return await launch_login_browser(
        _load_resolved_settings(settings_path, account_id=account_id), start_url=start_url
    )


@mcp.tool()
async def autoboss_check_environment(
    settings_path: str = DEFAULT_SETTINGS,
    profile_path: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Check CDP connectivity, BOSS login tab, account risk lock, hourly/daily quotas, and LLM."""
    profile = _load_resolved_profile(profile_path)[0] if profile_path else None
    return await check_environment(
        _load_resolved_settings(settings_path, account_id=account_id), profile
    )


@mcp.tool()
def autoboss_clear_risk_lock(
    confirm: bool = False,
    settings_path: str = DEFAULT_SETTINGS,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Inspect or clear an account's persistent risk cooldown lock (confirm=True after recovery)."""
    return clear_risk_lock(
        _load_resolved_settings(settings_path, account_id=account_id), confirm=confirm
    )


@mcp.tool()
def autoboss_configure_job(
    job_id: str,
    title: str,
    keywords: list[str],
    city: str = "",
    jd_summary: str = "",
    salary_min_k: float = 20.0,
    salary_max_k: float = 40.0,
    experience_min_years: float = 3.0,
    experience_max_years: float = 10.0,
    education_min: str = "本科",
    max_expected_salary_k: float | None = None,
    must_have: list[str] | None = None,
    nice_to_have: list[str] | None = None,
    red_flags: list[str] | None = None,
    max_pages_per_keyword: int = 3,
    l2_pass_threshold: float = 72.0,
    l3_top_k: int = 15,
    profile_path: str = DEFAULT_PROFILE,
    settings_path: str = DEFAULT_SETTINGS,
) -> dict[str, Any]:
    """Create or update a job screening profile YAML directly from natural-language requirements."""
    profile = ProfileConfig(
        job=JobConfig(
            id=job_id,
            title=title,
            city=city,
            salary_range_k=(salary_min_k, salary_max_k),
            experience_years=(experience_min_years, experience_max_years),
            education_min=education_min,
            jd_summary=jd_summary,
        ),
        search=SearchConfig(
            keywords=keywords,
            max_pages_per_keyword=max_pages_per_keyword,
        ),
        filter_l1=FilterL1Config(
            max_expected_salary_k=(
                max_expected_salary_k
                if max_expected_salary_k is not None
                else round(salary_max_k * 1.15, 1)
            ),
            min_years=max(0.0, experience_min_years - 1.0),
            min_education=education_min or None,
            exclude_active_status=["半年前活跃", "1年前活跃"],
            exclude_already_contacted=True,
        ),
        scoring_rubric=ScoringRubricConfig(
            must_have=must_have or [],
            nice_to_have=nice_to_have or [],
            red_flags=red_flags or [],
            l2_pass_threshold=l2_pass_threshold,
            l3_top_k=l3_top_k,
        ),
    )
    return save_job_profile(
        profile, _resolve_path(profile_path), _load_resolved_settings(settings_path)
    )


@mcp.tool()
async def autoboss_collect_candidates(
    profile_path: str = DEFAULT_PROFILE,
    settings_path: str = DEFAULT_SETTINGS,
    mode: Literal["boss", "local", "demo"] = "boss",
    local_dir: str | None = None,
    resume: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """Collect candidates and run L1 rule filtering (no external LLM API key needed).

    Returns sanitized L1-passed candidates so the calling AI Agent can directly review and score
    them via autoboss_save_evaluation.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    settings = _load_resolved_settings(settings_path)
    profile, resolved_profile = _load_resolved_profile(profile_path)
    result = await run_screening_pipeline(
        profile,
        settings,
        mode=mode,
        local_dir=_resolve_path(local_dir) if local_dir else None,
        resume=resume,
        skip_l2=True,
        skip_l3=True,
        export_reports=False,
        notify=False,
        profile_yaml=resolved_profile.read_text(encoding="utf-8"),
    )
    with open_repository(settings) as repo:
        l1_passed = repo.list_candidate_bundles(
            profile.job.id, states=[CandidateState.L1_PASSED], limit=limit
        )
    return {
        "run": result.run.model_dump(mode="json"),
        "l1_passed_count": len(l1_passed),
        "candidates": [
            _candidate_payload(bundle, settings.privacy.mask_pii_before_llm)
            for bundle in l1_passed
        ],
    }


@mcp.tool()
async def autoboss_fetch_candidate_detail(
    job_id: str,
    expect_id: str,
    profile_path: str = DEFAULT_PROFILE,
    settings_path: str = DEFAULT_SETTINGS,
    detail_url: str | None = None,
) -> dict[str, Any]:
    """Open one candidate detail page via CDP and capture detail JSON or Canvas PNG."""
    settings = _load_resolved_settings(settings_path)
    profile, _ = _load_resolved_profile(profile_path)
    if profile.job.id != job_id:
        raise ValueError("Profile does not match job_id")
    bundle = await fetch_single_candidate_detail(
        profile, settings, expect_id, detail_url=detail_url
    )
    return _candidate_payload(bundle, settings.privacy.mask_pii_before_llm)


@mcp.tool()
def autoboss_save_evaluation(
    job_id: str,
    expect_id: str,
    score: float,
    tier: Literal["S", "A", "B", "C"],
    stage: Literal["L2", "L3"] = "L2",
    passed: bool = True,
    match_highlights: list[str] | None = None,
    gaps_or_risks: list[str] | None = None,
    must_have_checks: dict[str, str] | None = None,
    interview_questions: list[str] | None = None,
    greeting_draft: str = "",
    reasoning: str = "",
    pass_threshold: float = 72.0,
    settings_path: str = DEFAULT_SETTINGS,
) -> dict[str, Any]:
    """Save the Agent's screening score, tier, highlights, risks and greeting draft."""
    clamped = max(0.0, min(100.0, float(score)))
    settings = _load_resolved_settings(settings_path)
    ev = EvaluationResult(
        expect_id=expect_id,
        job_id=job_id,
        stage=EvaluationStage(stage),
        passed=passed,
        score=clamped,
        tier=Tier(tier),
        model="mcp_agent",
        match_highlights=match_highlights or [],
        gaps_or_risks=gaps_or_risks or [],
        must_have_checks=must_have_checks or {},
        interview_questions=interview_questions or [],
        greeting_draft=greeting_draft,
        need_deep_dive=(stage == "L2" and passed),
        reasoning=reasoning,
    )
    bundle = save_agent_evaluation(settings, ev, pass_threshold=pass_threshold)
    return _candidate_payload(bundle, settings.privacy.mask_pii_before_llm)


@mcp.tool()
def autoboss_pipeline_status(
    job_id: str, settings_path: str = DEFAULT_SETTINGS, profile_path: str | None = None
) -> dict[str, Any]:
    """Return state counts, latest run and today's job quotas."""
    profile = _load_resolved_profile(profile_path)[0] if profile_path else None
    if profile and profile.job.id != job_id:
        raise ValueError("Profile does not match job_id")
    return pipeline_status(_load_resolved_settings(settings_path), job_id, profile)


@mcp.tool()
async def autoboss_run_screening(
    profile_path: str = DEFAULT_PROFILE,
    settings_path: str = DEFAULT_SETTINGS,
    mode: Literal["boss", "local", "demo"] = "boss",
    local_dir: str | None = None,
    use_mock_llm: bool = False,
    resume: bool = False,
    skip_l3: bool = False,
    export_reports: bool = True,
    notify: bool = False,
) -> dict[str, Any]:
    """Run full automated L1->L2->L3 screening pipeline (requires LLM API key unless mock/demo)."""
    settings = _load_resolved_settings(settings_path)
    profile, resolved_profile = _load_resolved_profile(profile_path)
    result = await run_screening_pipeline(
        profile,
        settings,
        mode=mode,
        local_dir=_resolve_path(local_dir) if local_dir else None,
        use_mock_llm=use_mock_llm,
        resume=resume,
        skip_l3=skip_l3,
        export_reports=export_reports,
        notify=notify,
        profile_yaml=resolved_profile.read_text(encoding="utf-8"),
    )
    payload = result.model_dump(mode="json", exclude={"top_candidates"})
    payload["top_candidates"] = [
        _candidate_payload(bundle, settings.privacy.mask_pii_before_llm)
        for bundle in result.top_candidates
    ]
    return payload


@mcp.tool()
def autoboss_list_candidates(
    job_id: str,
    settings_path: str = DEFAULT_SETTINGS,
    states: list[CandidateState] | None = None,
    min_score: float | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List ranked candidate summaries, optionally filtering by state and score."""
    if limit < 1:
        raise ValueError("limit must be positive")
    settings = _load_resolved_settings(settings_path)
    with open_repository(settings) as repo:
        bundles = repo.list_candidate_bundles(job_id, states, min_score, limit)
    candidates = [
        {
            "expect_id": b.candidate.expect_id,
            "name_masked": _display_name(b.candidate)
            if settings.privacy.mask_pii_before_llm
            else b.candidate.name_masked,
            "state": b.candidate.state.value,
            "score": b.best_score,
            "tier": b.best_tier.value if b.best_tier else None,
            "salary_text": b.candidate.salary_text,
            "years_experience": b.candidate.years_experience,
            "education": b.candidate.education,
        }
        for b in bundles
    ]
    return {"count": len(candidates), "candidates": candidates}


@mcp.tool()
def autoboss_get_candidate_detail(
    job_id: str, expect_id: str, settings_path: str = DEFAULT_SETTINGS
) -> dict[str, Any]:
    """Read one candidate and the latest evaluation from each stage."""
    settings = _load_resolved_settings(settings_path)
    with open_repository(settings) as repo:
        bundle = repo.get_candidate_bundle(job_id, expect_id)
    if bundle is None:
        return {"error": "not_found", "expect_id": expect_id}
    return _candidate_payload(bundle, settings.privacy.mask_pii_before_llm)


@mcp.tool()
def autoboss_review_decision(
    job_id: str,
    expect_ids: list[str],
    decision: Literal["approve", "reject", "skip"],
    settings_path: str = DEFAULT_SETTINGS,
) -> dict[str, list[str]]:
    """Record a human review decision for the specified candidates without sending messages."""
    with open_repository(_load_resolved_settings(settings_path)) as repo:
        return update_review_decisions(repo, job_id, expect_ids, decision)


@mcp.tool()
def autoboss_export_report(
    profile_path: str = DEFAULT_PROFILE,
    settings_path: str = DEFAULT_SETTINGS,
    output_dir: str | None = None,
) -> dict[str, str]:
    """Export ranked Markdown and CSV reports from saved evaluations."""
    profile, _ = _load_resolved_profile(profile_path)
    return export_existing_reports(
        profile,
        _load_resolved_settings(settings_path),
        _resolve_path(output_dir) if output_dir else None,
    )


@mcp.tool()
async def autoboss_greet_approved(
    profile_path: str = DEFAULT_PROFILE,
    settings_path: str = DEFAULT_SETTINGS,
    expect_ids: list[str] | None = None,
    dry_run: bool = True,
    custom_message: str = "",
) -> dict[str, Any]:
    """Preview approved greetings. Set dry_run=false only to explicitly send via Chrome."""
    profile, _ = _load_resolved_profile(profile_path)
    entries = await greet_approved_candidates(
        profile,
        _load_resolved_settings(settings_path),
        expect_ids=expect_ids,
        dry_run=dry_run,
        custom_message=custom_message,
    )
    return {"dry_run": dry_run, "count": len(entries), "results": entries}


@mcp.tool()
async def autoboss_list_inbound_candidates(
    tab: Literal["new_greetings", "all", "chatting"] = "new_greetings",
    unread_only: bool = False,
    job_filter: str = "",
    since_days: int | None = None,
    max_age: int | None = None,
    initiated_only: bool = False,
    max_candidates: int = 50,
    max_scrolls: int = 12,
    save_to_job_id: str | None = None,
    profile_path: str | None = None,
    settings_path: str = DEFAULT_SETTINGS,
) -> dict[str, Any]:
    """List proactively-messaged candidates in BOSS inbox (supports since_days/max_age filters)."""
    settings = _load_resolved_settings(settings_path)
    profile = _load_resolved_profile(profile_path)[0] if profile_path else None
    result = await list_inbound_candidates(
        settings,
        tab=tab,
        unread_only=unread_only,
        job_filter=job_filter,
        since_days=since_days,
        max_age=max_age,
        initiated_only=initiated_only,
        max_candidates=max_candidates,
        max_scrolls=max_scrolls,
        save_to_job_id=save_to_job_id,
        profile=profile,
    )
    mask = settings.privacy.mask_pii_before_llm
    serialized: list[dict[str, Any]] = []
    for item in result["candidates"]:
        row = item.model_dump(mode="json")
        if mask:
            raw_name = str(row.pop("name", "")).strip()
            masked = row.get("name_masked") or mask_name(raw_name, item.data_id)
            row["name_masked"] = mask_text_pii(masked)
            msg = mask_text_pii(str(row.get("last_message", "")))
            row["last_message"] = msg.replace(raw_name, row["name_masked"]) if raw_name else msg
        serialized.append(row)
    return {
        "tab": result["tab"],
        "tab_label": result["tab_label"],
        "unread_only": result["unread_only"],
        "job_filter": result["job_filter"],
        "since_days": result.get("since_days"),
        "max_age": result.get("max_age"),
        "initiated_only": result.get("initiated_only"),
        "new_greeting_total": result["new_greeting_total"],
        "count": len(serialized),
        "saved_to_job_id": result["saved_to_job_id"],
        "saved_new_candidates": result["saved_new_candidates"],
        "candidates": serialized,
    }


@mcp.tool()
async def autoboss_inspect_inbound_candidate(
    data_id: str,
    job_id: str = "",
    profile_path: str | None = None,
    open_resume_detail: bool = True,
    capture_screenshot: bool = True,
    include_attachment_resume: bool = True,
    max_scroll_captures: int = 8,
    settings_path: str = DEFAULT_SETTINGS,
) -> dict[str, Any]:
    """Read-only inspect inbound candidate chat, geek/info, historyMsg and tiled Canvas resume."""
    settings = _load_resolved_settings(settings_path)
    profile = _load_resolved_profile(profile_path)[0] if profile_path else None
    inspection = await inspect_inbound_candidate(
        settings,
        data_id,
        job_id=job_id,
        profile=profile,
        open_resume_detail=open_resume_detail,
        capture_screenshot=capture_screenshot,
        include_attachment_resume=include_attachment_resume,
        max_scroll_captures=max_scroll_captures,
    )
    payload = inspection.model_dump(mode="json", exclude={"candidate"})
    if settings.privacy.mask_pii_before_llm:
        raw_name = str(payload.pop("name", "")).strip()
        masked = payload.get("name_masked") or mask_name(raw_name, data_id)
        payload["name_masked"] = mask_text_pii(masked)

        def clean_text(value: str) -> str:
            cleaned = mask_text_pii(value)
            return cleaned.replace(raw_name, payload["name_masked"]) if raw_name else cleaned

        payload["header_summary"] = clean_text(payload["header_summary"])
        payload["detail_text"] = clean_text(payload["detail_text"])
        payload["messages"] = [clean_text(m) for m in payload["messages"]]
        for exp in payload.get("work_experiences") or []:
            if isinstance(exp, dict):
                for field in ("company", "title", "description"):
                    if field in exp and isinstance(exp[field], str):
                        exp[field] = clean_text(exp[field])
        for edu in payload.get("educations") or []:
            if isinstance(edu, dict):
                for field in ("school", "major", "degree"):
                    if field in edu and isinstance(edu[field], str):
                        edu[field] = clean_text(edu[field])
    return payload


@mcp.tool()
async def autoboss_market_calibration(
    keyword: str,
    city: str,
    settings_path: str = DEFAULT_SETTINGS,
    profile_path: str | None = None,
    pages: int = 3,
    demo: bool = False,
) -> dict[str, Any]:
    """Analyze public or demo jobs for salary percentiles, skills and optional profile changes."""
    return await run_market_calibration(
        keyword,
        city,
        _load_resolved_settings(settings_path),
        profile=_load_resolved_profile(profile_path)[0] if profile_path else None,
        pages=pages,
        demo=demo,
    )


def main() -> None:
    mcp.run()
