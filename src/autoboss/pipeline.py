"""Job-scoped screening, review and reporting workflows."""

import re
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, closing, contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import yaml
from pydantic import BaseModel, Field
from pydantic_core import to_jsonable_python

from autoboss.cdp import (
    CDPClient,
    CDPCommandError,
    CDPConnectionError,
    CDPNetworkSniffer,
    check_cdp_endpoint,
    launch_browser,
    select_target_ws_url,
)
from autoboss.collector import (
    DETAIL_API_PATTERNS,
    INBOX_API_PATTERNS,
    LIST_API_PATTERNS,
    MARKET_API_PATTERN,
    ApprovalRequiredError,
    BossInboxCollector,
    BossMarketCollector,
    BossRecruiterCollector,
    CircuitBreakerError,
    InboundCandidateInspection,
    LocalResumeCollector,
    QuotaExceededError,
    RateLimiter,
    analyze_market_jobs,
    build_demo_candidates,
    build_demo_market_jobs,
    suggest_profile_updates,
)
from autoboss.collector.boss_recruiter import ApprovalChangedAfterSend
from autoboss.config import AppSettings, ProfileConfig, RateLimitConfig
from autoboss.models import (
    ActionType,
    CandidateDetailBundle,
    CandidateRecord,
    CandidateState,
    EvaluationResult,
    EvaluationStage,
    RunRecord,
    RunStats,
    utc_now,
)
from autoboss.reporter import (
    export_candidates_csv,
    send_webhook_notification,
    write_markdown_report,
)
from autoboss.screener import (
    L1RuleScreener,
    L2TextScreener,
    L3DeepReviewer,
    LLMClient,
    create_llm_client,
)
from autoboss.storage import AutoBossRepository, Database

_SCREENABLE = set(CandidateState) - {
    CandidateState.APPROVED,
    CandidateState.REJECTED,
    CandidateState.GREETED,
    CandidateState.SKIPPED,
}


class PipelineResult(BaseModel):
    run: RunRecord
    markdown_report_path: str = ""
    csv_report_path: str = ""
    top_candidates: list[CandidateDetailBundle] = Field(default_factory=list)
    notified: bool = False


@contextmanager
def open_repository(settings: AppSettings) -> Iterator[AutoBossRepository]:
    with closing(Database(settings.storage.db_path)) as db:
        db.init_schema()
        yield AutoBossRepository(db)


@asynccontextmanager
async def _browser(
    settings: AppSettings,
    client: CDPClient | None,
    patterns: tuple[str, ...] = (*LIST_API_PATTERNS, *DETAIL_API_PATTERNS),
) -> AsyncIterator[tuple[CDPClient, CDPNetworkSniffer]]:
    async with AsyncExitStack() as stack:
        if client is None:
            cfg = settings.cdp
            url, _ = await select_target_ws_url(
                cfg.host, cfg.port, timeout_sec=cfg.connect_timeout_sec
            )
            client = CDPClient(
                url,
                connect_timeout_sec=cfg.connect_timeout_sec,
                request_timeout_sec=cfg.request_timeout_sec,
            )
            stack.push_async_callback(client.close)
            await client.connect()
        sniffer = CDPNetworkSniffer(client, patterns=patterns)
        stack.push_async_callback(sniffer.stop)
        # Collectors start interception immediately before their first browser action.
        yield client, sniffer


def _queue_candidates(
    profile: ProfileConfig,
    repo: AutoBossRepository,
    run: RunRecord,
    candidates: list[CandidateRecord],
    resume: bool,
) -> tuple[list[CandidateRecord], list[CandidateRecord], list[EvaluationResult]]:
    stats = run.stats
    stats.scanned = len(candidates)
    queued = {}
    passed = []
    shortlist = []
    pending = set()
    if resume and not stats.circuit_broken:
        states = [CandidateState.COLLECTED, CandidateState.L1_PASSED, CandidateState.L2_SHORTLISTED]
        source = {"boss": "boss_recruiter", "local": "local_file", "demo": "demo"}[run.mode]
        for bundle in repo.list_candidate_bundles(run.job_id, states, limit=-1):
            cand = bundle.candidate
            if cand.source != source:
                continue
            pending.add(cand.expect_id)
            if cand.state == CandidateState.COLLECTED:
                queued[cand.expect_id] = cand
            elif cand.state == CandidateState.L2_SHORTLISTED and bundle.l2:
                shortlist.append(bundle.l2)
            else:
                passed.append(cand)

    for cand in candidates:
        if (
            cand.expect_id in pending
            or cand.expect_id in queued
            or repo.is_recently_evaluated(
                run.job_id, cand.expect_id, profile.search.dedup_cooldown_days
            )
        ):
            stats.duplicates_skipped += 1
            continue
        cand.state = CandidateState.COLLECTED
        stored, new = repo.upsert_candidate(cand)
        if stored.state not in _SCREENABLE:
            stats.duplicates_skipped += 1
            continue
        queued[cand.expect_id] = stored
        stats.new_candidates += int(new)
    return list(queued.values()), passed, shortlist


def _collect_l1(
    profile: ProfileConfig,
    repo: AutoBossRepository,
    stats: RunStats,
    queued: list[CandidateRecord],
) -> list[CandidateRecord]:
    rules = L1RuleScreener(profile)
    passed = []
    for cand in queued:
        ev = rules.evaluate(cand)
        if ev.passed:
            stats.l1_passed += 1
            state = CandidateState.L1_PASSED
        else:
            stats.l1_rejected += 1
            state = CandidateState.L1_REJECTED
        if _save(repo, stats, ev, state) and ev.passed:
            passed.append(cand)
    return passed


def _save(
    repo: AutoBossRepository, stats: RunStats, ev: EvaluationResult, state: CandidateState
) -> bool:
    failed = ev.reject_reason.startswith("llm_error")
    with repo.db.transaction():
        repo.save_evaluation(ev)
        if not failed:
            if not repo.transition_candidate_state(ev.job_id, ev.expect_id, _SCREENABLE, state):
                return False
    stats.prompt_tokens += ev.token_usage.get("prompt_tokens", 0)
    stats.completion_tokens += ev.token_usage.get("completion_tokens", 0)
    stats.errors += int(failed)
    return not failed


def _mark_break(run: RunRecord, exc: CircuitBreakerError) -> None:
    run.stats.circuit_broken = True
    run.stats.circuit_break_reason = exc.reason
    run.checkpoint.update(exc.checkpoint)


async def _screen(
    profile: ProfileConfig,
    settings: AppSettings,
    repo: AutoBossRepository,
    run: RunRecord,
    passed: list[CandidateRecord],
    shortlist: list[EvaluationResult],
    llm: LLMClient,
    collector: BossRecruiterCollector | None,
    skip_l3: bool,
) -> None:
    stats = run.stats
    evaluations = (
        await L2TextScreener(profile, llm, settings).evaluate_batch(passed) if passed else []
    )
    for ev in evaluations:
        state = CandidateState.L2_SHORTLISTED if ev.passed else CandidateState.L2_LOW
        if not _save(repo, stats, ev, state):
            continue
        if ev.passed:
            stats.l2_shortlisted += 1
            shortlist.append(ev)
        else:
            stats.l2_low += 1

    if skip_l3 or stats.circuit_broken:
        return
    reviewer = L3DeepReviewer(profile, llm, settings)
    shortlist.sort(key=lambda ev: ev.score, reverse=True)
    for ev in shortlist[: profile.scoring_rubric.l3_top_k]:
        cand = repo.get_candidate(run.job_id, ev.expect_id)
        if cand is None or cand.state != CandidateState.L2_SHORTLISTED:
            continue
        if collector is not None:
            try:
                await collector.fetch_candidate_detail(cand)
            except QuotaExceededError:
                break
            except CircuitBreakerError as exc:
                _mark_break(run, exc)
                break
            except CDPCommandError:
                stats.errors += 1
                continue
            cand = repo.get_candidate(run.job_id, ev.expect_id)
            if cand is None or cand.state != CandidateState.L2_SHORTLISTED:
                continue
        review = await reviewer.evaluate_one(cand)
        if _save(repo, stats, review, CandidateState.L3_REVIEWED):
            stats.l3_reviewed += 1


def _reports(
    profile: ProfileConfig,
    bundles: list[CandidateDetailBundle],
    run: RunRecord | None,
    output_dir: Path,
) -> dict[str, str]:
    job_id = profile.job.id
    if Path(job_id).name != job_id or re.search(r'[/\\:*?"<>|]', job_id):
        raise ValueError("Unsafe job ID for report filename")
    stem = f"{job_id}_{utc_now():%Y%m%d_%H%M%S_%f}"
    return {
        "markdown_report_path": str(
            write_markdown_report(output_dir / f"{stem}.md", profile, bundles, run)
        ),
        "csv_report_path": str(export_candidates_csv(output_dir / f"{stem}.csv", bundles)),
    }


def export_existing_reports(
    profile: ProfileConfig, settings: AppSettings, output_dir: Path | None = None
) -> dict[str, str]:
    with open_repository(settings) as repo:
        bundles = repo.list_candidate_bundles(profile.job.id, limit=500)
        run = repo.get_latest_run(profile.job.id)
    return _reports(profile, bundles, run, output_dir or Path(settings.storage.reports_dir))


async def run_screening_pipeline(
    profile: ProfileConfig,
    settings: AppSettings,
    *,
    mode: str = "boss",
    local_dir: Path | None = None,
    use_mock_llm: bool = False,
    resume: bool = False,
    skip_l2: bool = False,
    skip_l3: bool = False,
    export_reports: bool = True,
    notify: bool = True,
    profile_yaml: str = "",
    cdp_client: CDPClient | None = None,
) -> PipelineResult:
    if mode not in {"boss", "local", "demo"}:
        raise ValueError(f"Unknown mode: {mode}")
    if mode == "local" and local_dir is None:
        raise ValueError("local_dir is required in local mode")
    job_id = profile.job.id
    storage = settings.storage
    with open_repository(settings) as repo:
        repo.upsert_job(profile, profile_yaml)
        previous = repo.get_latest_run(job_id, mode="boss") if resume and mode == "boss" else None
        start = previous.checkpoint.get("next_keyword_idx", 0) if previous else 0
        total_targets = len(profile.search.keywords or [""]) * max(1, len(profile.search.cities))
        if previous and (previous.status == "COMPLETED" or start >= total_targets):
            start = 0
        run = RunRecord(run_id=uuid4().hex, job_id=job_id, mode=mode)
        repo.start_run(run)
        stats = run.stats
        try:
            async with AsyncExitStack() as stack:
                collector = None
                quota_exhausted = False
                if mode == "demo":
                    candidates = build_demo_candidates(
                        job_id, screenshots_dir=Path(storage.screenshots_dir)
                    )
                elif mode == "local":
                    candidates = LocalResumeCollector().collect_from_dir(
                        local_dir, job_id, keywords=profile.search.keywords
                    )
                else:
                    run.checkpoint["next_keyword_idx"] = start
                    limiter = RateLimiter(
                        profile.rate_limit, repo, job_id, account_id=settings.cdp.account_id
                    )
                    try:
                        # Fail fast before connecting to Chrome when locked or out of quota.
                        limiter.check_risk_signal(None)
                        limiter.check_quota(ActionType.SEARCH)
                        client, sniffer = await stack.enter_async_context(
                            _browser(settings, cdp_client)
                        )
                        collector = BossRecruiterCollector(client, sniffer, repo, limiter, settings)
                        candidates, run.checkpoint = await collector.collect_candidates(
                            profile, start_keyword_idx=start, raw_dir=Path(storage.raw_dir)
                        )
                    except CircuitBreakerError as exc:
                        _mark_break(run, exc)
                        candidates = exc.partial_candidates
                    except QuotaExceededError as exc:
                        quota_exhausted = True
                        stats.circuit_break_reason = str(exc)
                        run.checkpoint.update(exc.checkpoint)
                        candidates = exc.partial_candidates
                    if "keyword_idx" in run.checkpoint:
                        run.checkpoint["next_keyword_idx"] = run.checkpoint["keyword_idx"]

                # Commit the cursor together with the candidates it covers.
                with repo.db.transaction():
                    queued, passed, shortlist = _queue_candidates(
                        profile, repo, run, candidates, resume
                    )
                    if stats.circuit_broken:
                        run.status = "CIRCUIT_BROKEN"
                    elif quota_exhausted and not candidates:
                        run.status = "QUOTA_EXCEEDED"
                    repo.update_run(run)
                if stats.circuit_broken or (quota_exhausted and not candidates):
                    return PipelineResult(run=run)
                passed.extend(_collect_l1(profile, repo, stats, queued))
                if not skip_l2 and (passed or (shortlist and not skip_l3)):
                    mock = use_mock_llm or (mode == "demo" and not settings.llm.api_key.strip())
                    async with aclosing(create_llm_client(settings.llm, use_mock=mock)) as llm:
                        await _screen(
                            profile, settings, repo, run, passed, shortlist, llm, collector, skip_l3
                        )

            run.status = (
                "CIRCUIT_BROKEN"
                if stats.circuit_broken
                else ("QUOTA_EXCEEDED" if quota_exhausted else "COMPLETED")
            )
            run.ended_at = utc_now()
            bundles = repo.list_candidate_bundles(job_id, limit=500)
            paths = (
                _reports(profile, bundles, run, Path(storage.reports_dir)) if export_reports else {}
            )
            result = PipelineResult(
                run=run, top_candidates=bundles[: profile.scoring_rubric.l3_top_k], **paths
            )
            if notify:
                result.notified = await send_webhook_notification(
                    settings.notifier,
                    f"{profile.job.title} - {run.status}",
                    [
                        f"Scanned: {stats.scanned}",
                        f"Shortlisted: {stats.l2_shortlisted}",
                        f"Reviewed: {stats.l3_reviewed}",
                    ],
                )
            return result
        except BaseException:
            run.status = "FAILED"
            stats.errors += 1
            raise
        finally:
            run.ended_at = utc_now()
            repo.update_run(run)


def update_review_decisions(
    repo: AutoBossRepository, job_id: str, expect_ids: list[str], decision: str
) -> dict[str, list[str]]:
    states = {
        "approve": CandidateState.APPROVED,
        "reject": CandidateState.REJECTED,
        "skip": CandidateState.SKIPPED,
    }
    if decision not in states:
        raise ValueError("Expected approve, reject or skip")
    result = {"updated": [], "not_found": []}
    with repo.db.transaction():
        for eid in expect_ids:
            if decision == "approve":
                candidate = repo.get_candidate(job_id, eid)
                if candidate and candidate.state == CandidateState.GREETED:
                    result.setdefault("skipped", []).append(eid)
                    continue
            updated = repo.update_candidate_state(job_id, eid, states[decision])
            result["updated" if updated else "not_found"].append(eid)
    return result


async def greet_approved_candidates(
    profile: ProfileConfig,
    settings: AppSettings,
    *,
    expect_ids: list[str] | None = None,
    dry_run: bool = True,
    custom_message: str = "",
    cdp_client: CDPClient | None = None,
) -> list[dict[str, Any]]:
    job_id = profile.job.id
    results = []
    with open_repository(settings) as repo:
        limiter = RateLimiter(
            profile.rate_limit, repo, job_id, account_id=settings.cdp.account_id
        )
        if not dry_run:
            limiter.check_risk_signal(None)
        selected = set(expect_ids) if expect_ids is not None else None
        approved = repo.list_candidate_bundles(job_id, states=[CandidateState.APPROVED], limit=-1)
        async with AsyncExitStack() as stack:
            collector = None
            for bundle in approved:
                cand = bundle.candidate
                if selected is not None and cand.expect_id not in selected:
                    continue
                try:
                    remaining = limiter.check_quota(ActionType.GREET)
                except QuotaExceededError:
                    break
                if dry_run and len(results) >= remaining:
                    break
                if not dry_run and cand.source in {"demo", "local_file"}:
                    results.append(
                        {
                            "expect_id": cand.expect_id,
                            "dry_run": False,
                            "sent": False,
                            "status": "skipped_non_boss",
                            "source": cand.source,
                        }
                    )
                    continue
                draft = bundle.l3.greeting_draft if bundle.l3 else ""
                message = (
                    custom_message.strip()
                    or draft.strip()
                    or (f"您好！我们正在招聘{profile.job.title}，方便和您聊聊这个机会吗？")
                )
                entry = {
                    "expect_id": cand.expect_id,
                    "message": message,
                    "dry_run": dry_run,
                    "sent": False,
                }
                results.append(entry)
                if dry_run:
                    continue
                if collector is None:
                    client, sniffer = await stack.enter_async_context(
                        _browser(settings, cdp_client)
                    )
                    collector = BossRecruiterCollector(client, sniffer, repo, limiter, settings)
                try:
                    entry["sent"] = await collector.send_greeting(cand, message, dry_run=False)
                except ApprovalRequiredError as exc:
                    entry.update(
                        status="approval_changed",
                        error=str(exc),
                        sent=isinstance(exc, ApprovalChangedAfterSend),
                    )
                except (CircuitBreakerError, QuotaExceededError) as exc:
                    entry.update(status=type(exc).__name__, error=str(exc))
                    break
    return results


async def run_market_calibration(
    keyword: str,
    city: str,
    settings: AppSettings,
    *,
    profile: ProfileConfig | None = None,
    pages: int = 3,
    demo: bool = False,
    cdp_client: CDPClient | None = None,
) -> dict[str, Any]:
    if pages < 1:
        raise ValueError("pages must be positive")
    if demo:
        jobs = build_demo_market_jobs(keyword, city)
        analysis = analyze_market_jobs(jobs, keyword, city)
    else:
        with open_repository(settings) as repo:
            limiter = RateLimiter(
                profile.rate_limit if profile else RateLimitConfig(),
                repo,
                profile.job.id if profile else "market",
                account_id=settings.cdp.account_id,
            )
            limiter.check_risk_signal(None)
            limiter.check_quota(ActionType.SEARCH)
            async with _browser(settings, cdp_client, (MARKET_API_PATTERN,)) as (client, sniffer):
                collector = BossMarketCollector(client, sniffer, limiter, settings)
                _, analysis = await collector.scan_market(keyword, city, pages)
    return {
        "analysis": analysis.model_dump(mode="json"),
        "suggestions": to_jsonable_python(suggest_profile_updates(profile, analysis))
        if profile
        else {},
    }


def pipeline_status(
    settings: AppSettings, job_id: str, profile: ProfileConfig | None = None
) -> dict[str, Any]:
    account_id = settings.cdp.account_id
    with open_repository(settings) as repo:
        status = repo.get_pipeline_stats(job_id, account_id=account_id)
        limits = profile.rate_limit if profile else RateLimitConfig()
        if profile is None:
            row = repo.conn.execute(
                "SELECT profile_yaml FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row and row[0]:
                saved = yaml.safe_load(row[0])
                if isinstance(saved, dict) and saved.get("rate_limit") is not None:
                    limits = RateLimitConfig.model_validate(saved["rate_limit"])
        limiter = RateLimiter(limits, repo, job_id, account_id=account_id)
        snap = limiter.quota_snapshot()
        status["quota_scope"] = snap["quota_scope"]
        status["remaining_today"] = snap["remaining_today"]
        status["search_remaining_hour"] = snap["search_remaining_hour"]
        status["search_remaining_today"] = snap["search_remaining_today"]
        status["risk_lock"] = snap["risk_lock"]
        return status


def clear_risk_lock(settings: AppSettings, *, confirm: bool = False) -> dict[str, Any]:
    """Inspect or explicitly clear an account's persistent risk cooldown lock."""
    account_id = settings.cdp.account_id
    with open_repository(settings) as repo:
        active = repo.get_active_risk_lock(account_id)
        if not confirm:
            return {
                "account_id": account_id,
                "cleared": False,
                "risk_lock": active.model_dump(mode="json") if active else None,
                "message": (
                    "Pass confirm=True only after resolving BOSS verification and resting."
                    if active
                    else "No active risk cooldown lock."
                ),
            }
        cleared = repo.clear_risk_lock(account_id)
        return {
            "account_id": account_id,
            "cleared": cleared,
            "risk_lock": None,
            "message": (
                f"Cleared risk cooldown lock for account '{account_id}'."
                if cleared
                else f"No risk cooldown lock was stored for account '{account_id}'."
            ),
        }


async def check_environment(settings: AppSettings, profile: ProfileConfig | None) -> dict[str, Any]:
    cfg = settings.cdp
    result: dict[str, Any] = {
        "cdp": False,
        "login_tab": False,
        "account_id": cfg.account_id,
        "user_data_dir": cfg.resolved_user_data_dir(),
        "profile": profile.job.id if profile else None,
        "llm_provider": settings.llm.provider,
        "api_key_set": bool(settings.llm.api_key.strip()),
        "models": [settings.llm.model_l2, settings.llm.model_l3],
    }
    try:
        async with aclosing(create_llm_client(settings.llm)):
            result["llm_configured"] = True
    except ValueError:
        result["llm_configured"] = False
    try:
        info = await check_cdp_endpoint(cfg.host, cfg.port)
        result["cdp"] = True
        result["login_tab"] = any(
            tab.get("type") == "page"
            and urlsplit(tab.get("url", "")).hostname == urlsplit(cfg.boss_recruiter_url).hostname
            and urlsplit(tab.get("url", "")).path.startswith(("/web/chat/", "/web/boss/"))
            for tab in info["tabs"]
        )
        result["open_urls"] = [
            tab.get("url", "") for tab in info["tabs"] if tab.get("type") == "page"
        ]
    except CDPConnectionError as exc:
        result["cdp_error"] = str(exc)
    if profile:
        pstatus = pipeline_status(settings, profile.job.id, profile)
        result["remaining_today"] = pstatus["remaining_today"]
        result["search_remaining_hour"] = pstatus["search_remaining_hour"]
        result["search_remaining_today"] = pstatus["search_remaining_today"]
        result["risk_lock"] = pstatus["risk_lock"]
    else:
        with open_repository(settings) as repo:
            limiter = RateLimiter(RateLimitConfig(), repo, "default", account_id=cfg.account_id)
            snap = limiter.quota_snapshot()
            result["remaining_today"] = snap["remaining_today"]
            result["search_remaining_hour"] = snap["search_remaining_hour"]
            result["search_remaining_today"] = snap["search_remaining_today"]
            result["risk_lock"] = snap["risk_lock"]
    result["database"] = settings.storage.db_path
    return result


async def launch_login_browser(
    settings: AppSettings, *, start_url: str | None = None
) -> dict[str, Any]:
    """Launch an isolated Chrome/Edge window for manual BOSS Zhipin login if not already running."""
    cfg = settings.cdp
    target_url = start_url or cfg.boss_recruiter_url
    try:
        info = await check_cdp_endpoint(cfg.host, cfg.port, timeout_sec=3.0)
        login_tab = any(
            tab.get("type") == "page"
            and urlsplit(tab.get("url", "")).hostname == urlsplit(cfg.boss_recruiter_url).hostname
            and urlsplit(tab.get("url", "")).path.startswith(("/web/chat/", "/web/boss/"))
            for tab in info["tabs"]
        )
        return {
            "launched": False,
            "already_running": True,
            "pid": None,
            "account_id": cfg.account_id,
            "user_data_dir": cfg.resolved_user_data_dir(),
            "cdp_host": cfg.host,
            "cdp_port": cfg.port,
            "login_tab": login_tab,
            "start_url": target_url,
            "message": "调试浏览器已在运行，请在已打开的浏览器窗口中完成 BOSS 直聘登录。",
        }
    except CDPConnectionError:
        proc = launch_browser(cfg, start_url=target_url)
        return {
            "launched": True,
            "already_running": False,
            "pid": proc.pid,
            "account_id": cfg.account_id,
            "user_data_dir": cfg.resolved_user_data_dir(),
            "cdp_host": cfg.host,
            "cdp_port": cfg.port,
            "login_tab": False,
            "start_url": target_url,
            "message": (
                "已启动独立调试浏览器，请在弹出的窗口中扫码登录 BOSS 直聘招聘者端，"
                "登录完成后告知我即可。"
            ),
        }


def save_job_profile(
    profile: ProfileConfig, profile_path: Path, settings: AppSettings
) -> dict[str, Any]:
    """Persist a validated ProfileConfig to YAML and upsert the job into SQLite."""
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    yaml_text = yaml.safe_dump(
        profile.model_dump(mode="json"),
        allow_unicode=True,
        sort_keys=False,
    )
    profile_path.write_text(yaml_text, encoding="utf-8")
    with open_repository(settings) as repo:
        repo.upsert_job(profile, yaml_text)
    return {
        "profile_path": str(profile_path),
        "job_id": profile.job.id,
        "title": profile.job.title,
        "city": profile.job.city,
        "keywords": profile.search.keywords,
    }


async def fetch_single_candidate_detail(
    profile: ProfileConfig,
    settings: AppSettings,
    expect_id: str,
    *,
    detail_url: str | None = None,
    cdp_client: CDPClient | None = None,
) -> CandidateDetailBundle:
    """Fetch full detail JSON and/or Canvas screenshot for one candidate via CDP."""
    job_id = profile.job.id
    with open_repository(settings) as repo:
        cand = repo.get_candidate(job_id, expect_id)
        if cand is None:
            raise ValueError(f"Candidate not found: {expect_id}")
        if cand.source == "boss_recruiter":
            limiter = RateLimiter(
                profile.rate_limit, repo, job_id, account_id=settings.cdp.account_id
            )
            limiter.check_risk_signal(None)
            limiter.check_quota(ActionType.DETAIL_VIEW)
            async with _browser(settings, cdp_client) as (client, sniffer):
                collector = BossRecruiterCollector(client, sniffer, repo, limiter, settings)
                await collector.fetch_candidate_detail(cand, detail_url=detail_url)
        bundle = repo.get_candidate_bundle(job_id, expect_id)
        if bundle is None:
            raise ValueError(f"Candidate disappeared after detail fetch: {expect_id}")
        return bundle


def save_agent_evaluation(
    settings: AppSettings,
    evaluation: EvaluationResult,
    *,
    pass_threshold: float = 72.0,
) -> CandidateDetailBundle:
    """Persist an AI Agent's own L2/L3 evaluation into SQLite and advance candidate state."""
    with open_repository(settings) as repo:
        cand = repo.get_candidate(evaluation.job_id, evaluation.expect_id)
        if cand is None:
            raise ValueError(f"Candidate not found: {evaluation.expect_id}")
        repo.save_evaluation(evaluation)
        if cand.state in _SCREENABLE:
            if evaluation.stage == EvaluationStage.L3:
                new_state = CandidateState.L3_REVIEWED
            elif evaluation.stage == EvaluationStage.L2:
                new_state = (
                    CandidateState.L2_SHORTLISTED
                    if (evaluation.passed and evaluation.score >= pass_threshold)
                    else CandidateState.L2_LOW
                )
            else:
                new_state = (
                    CandidateState.L1_PASSED if evaluation.passed else CandidateState.L1_REJECTED
                )
            repo.update_candidate_state(evaluation.job_id, evaluation.expect_id, new_state)
        bundle = repo.get_candidate_bundle(evaluation.job_id, evaluation.expect_id)
        if bundle is None:
            raise ValueError(f"Candidate not found after save: {evaluation.expect_id}")
        return bundle


async def list_inbound_candidates(
    settings: AppSettings,
    *,
    tab: str = "new_greetings",
    unread_only: bool = False,
    job_filter: str = "",
    since_days: int | None = None,
    max_age: int | None = None,
    initiated_only: bool = False,
    max_candidates: int = 50,
    max_scrolls: int = 12,
    save_to_job_id: str | None = None,
    profile: ProfileConfig | None = None,
    cdp_client: CDPClient | None = None,
) -> dict[str, Any]:
    """Read inbound candidates from the logged-in BOSS Zhipin chat inbox via CDP."""
    job_id = save_to_job_id or (profile.job.id if profile else "")
    limits = profile.rate_limit if profile else RateLimitConfig()
    with open_repository(settings) as repo:
        limiter = RateLimiter(
            limits, repo, job_id or "inbox", account_id=settings.cdp.account_id
        )
        limiter.check_risk_signal(None)
        async with _browser(settings, cdp_client, INBOX_API_PATTERNS) as (client, sniffer):
            collector = BossInboxCollector(client, sniffer, repo, limiter, settings)
            result = await collector.list_inbound_candidates(
                tab=tab,
                unread_only=unread_only,
                job_filter=job_filter,
                since_days=since_days,
                max_age=max_age,
                initiated_only=initiated_only,
                max_candidates=max_candidates,
                max_scrolls=max_scrolls,
            )
        saved_new = 0
        if job_id:
            if profile:
                repo.upsert_job(profile)
            for item in result["candidates"]:
                record = CandidateRecord(
                    expect_id=item.data_id,
                    job_id=job_id,
                    source="boss_inbox",
                    name=item.name,
                    name_masked=item.name_masked,
                    age=item.age,
                    expected_position=item.job_title,
                    active_status=f"主动消息({item.time_text})" if item.time_text else "主动消息",
                    summary_text=item.last_message,
                    state=CandidateState.COLLECTED,
                )
                _, is_new = repo.upsert_candidate(record)
                saved_new += int(is_new)
        result["saved_to_job_id"] = job_id or None
        result["saved_new_candidates"] = saved_new
        return result


async def inspect_inbound_candidate(
    settings: AppSettings,
    data_id: str,
    *,
    job_id: str = "",
    profile: ProfileConfig | None = None,
    open_resume_detail: bool = True,
    capture_screenshot: bool = True,
    include_attachment_resume: bool = True,
    max_scroll_captures: int = 8,
    cdp_client: CDPClient | None = None,
) -> InboundCandidateInspection:
    """Open one inbound candidate in BOSS chat inbox (read-only) to extract resume & messages."""
    resolved_job_id = job_id or (profile.job.id if profile else "")
    limits = profile.rate_limit if profile else RateLimitConfig()
    with open_repository(settings) as repo:
        limiter = RateLimiter(
            limits, repo, resolved_job_id or "inbox", account_id=settings.cdp.account_id
        )
        limiter.check_risk_signal(None)
        limiter.check_quota(ActionType.DETAIL_VIEW)
        async with _browser(settings, cdp_client, INBOX_API_PATTERNS) as (client, sniffer):
            collector = BossInboxCollector(client, sniffer, repo, limiter, settings)
            return await collector.inspect_candidate(
                data_id,
                job_id=resolved_job_id,
                open_resume_detail=open_resume_detail,
                capture_screenshot=capture_screenshot,
                include_attachment_resume=include_attachment_resume,
                max_scroll_captures=max_scroll_captures,
            )
