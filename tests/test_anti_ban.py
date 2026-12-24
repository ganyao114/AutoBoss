"""Tests for anti-ban guardrails: account-wide search caps, batch rest, risk lock & isolation."""

import random
import sqlite3
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from autoboss import pipeline
from autoboss.cdp.launcher import launch_browser
from autoboss.cdp.network_sniffer import CDPNetworkSniffer
from autoboss.cli import app
from autoboss.collector import (
    BossMarketCollector,
    BossRecruiterCollector,
    CircuitBreakerError,
    QuotaExceededError,
    RateLimiter,
)
from autoboss.config import (
    AppSettings,
    CDPSettings,
    ProfileConfig,
    RateLimitConfig,
    SearchConfig,
    load_settings,
)
from autoboss.mcp_server import mcp
from autoboss.models import ActionRecord, ActionType, utc_now
from autoboss.pipeline import clear_risk_lock, open_repository, run_screening_pipeline
from autoboss.storage import AutoBossRepository, Database
from tests.test_collector import Browser, listing, market


@pytest.fixture
def repo(tmp_path):
    db = Database(tmp_path / "anti_ban.db")
    db.init_schema()
    try:
        yield AutoBossRepository(db)
    finally:
        db.close()


def test_account_scoped_hourly_and_daily_search_quotas(repo):
    cfg = RateLimitConfig(hourly_max_searches=2, daily_max_searches=3, quota_scope="account")
    limiter_job2 = RateLimiter(cfg, repo, "job-2", account_id="acct_a", sleep_fn=AsyncMock())
    limiter_other = RateLimiter(cfg, repo, "job-3", account_id="acct_b", sleep_fn=AsyncMock())

    # 2 searches across two different jobs under the same account exhaust the 1-hour cap.
    repo.record_action(
        ActionRecord(job_id="job-1", account_id="acct_a", action_type=ActionType.SEARCH)
    )
    repo.record_action(
        ActionRecord(job_id="job-2", account_id="acct_a", action_type=ActionType.SEARCH)
    )
    with pytest.raises(QuotaExceededError) as err:
        limiter_job2.check_quota(ActionType.SEARCH)
    assert err.value.window == "hourly" and (err.value.used, err.value.limit) == (2, 2)

    # A separate account stays isolated.
    assert limiter_other.check_quota(ActionType.SEARCH) == 2

    # When daily cap (3) is reached under higher hourly cap, daily limit triggers.
    cfg_day = RateLimitConfig(hourly_max_searches=5, daily_max_searches=3, quota_scope="account")
    limiter_day = RateLimiter(cfg_day, repo, "job-1", account_id="acct_a", sleep_fn=AsyncMock())
    repo.record_action(
        ActionRecord(job_id="job-1", account_id="acct_a", action_type=ActionType.SEARCH)
    )
    with pytest.raises(QuotaExceededError) as err_day:
        limiter_day.check_quota(ActionType.SEARCH)
    assert err_day.value.window == "daily" and (err_day.value.used, err_day.value.limit) == (3, 3)

    # Explicit opt-in job scope isolates job-2 from job-1.
    cfg_job = RateLimitConfig(hourly_max_searches=2, daily_max_searches=3, quota_scope="job")
    limiter_job_only = RateLimiter(
        cfg_job, repo, "job-2", account_id="acct_a", sleep_fn=AsyncMock()
    )
    assert limiter_job_only.check_quota(ActionType.SEARCH) == 1


async def test_batch_rest_pause_triggers_every_n_requests(repo):
    sleep_mock = AsyncMock()
    limiter = RateLimiter(
        RateLimitConfig(batch_rest_every=2, batch_rest_delay_sec=(120.0, 240.0)),
        repo,
        "j",
        sleep_fn=sleep_mock,
        rng=random.Random(42),
    )
    assert await limiter.sleep_batch_rest_if_needed() == 0.0
    slept = await limiter.sleep_batch_rest_if_needed()
    assert 120.0 <= slept <= 240.0
    sleep_mock.assert_awaited_once_with(slept)
    assert await limiter.sleep_batch_rest_if_needed() == 0.0


def test_persistent_sqlite_risk_lock_blocks_new_process_and_unlocks(repo):
    cfg = RateLimitConfig(risk_cooldown_hours=24.0)
    first = RateLimiter(cfg, repo, "job-rd", account_id="ganyao", sleep_fn=AsyncMock())
    with pytest.raises(CircuitBreakerError, match="BOSS API code 36"):
        first.check_risk_signal("BOSS API code 36")

    # A brand-new RateLimiter on a different job for the same account is immediately blocked.
    second = RateLimiter(cfg, repo, "job-other", account_id="ganyao", sleep_fn=AsyncMock())
    with pytest.raises(CircuitBreakerError, match="Risk cooldown lock active"):
        second.check_risk_signal(None)

    # Another account is NOT locked.
    other = RateLimiter(cfg, repo, "job-pm", account_id="mr_ma", sleep_fn=AsyncMock())
    other.check_risk_signal(None)

    # Expired locks do not block.
    expired_ts = (utc_now() - timedelta(minutes=1)).isoformat(timespec="microseconds")
    repo.conn.execute(
        "UPDATE risk_locks SET expires_at=? WHERE account_id=?", (expired_ts, "ganyao")
    )
    second.check_risk_signal(None)


async def test_risk_lock_and_search_quota_fail_fast_before_chrome(tmp_path, monkeypatch):
    settings = AppSettings(
        cdp={"account_id": "ganyao"},
        storage={"db_path": str(tmp_path / "guard.db")},
    )
    profile = ProfileConfig(
        job={"id": "rd-job", "title": "研发"},
        search={"keywords": ["KVM", "QEMU"]},
        rate_limit={"hourly_max_searches": 1, "daily_max_searches": 2},
    )
    discover = AsyncMock(side_effect=AssertionError("Chrome must not be contacted!"))
    monkeypatch.setattr(pipeline, "select_target_ws_url", discover)

    # 1) Exhaust hourly search quota -> QUOTA_EXCEEDED without opening Chrome.
    with open_repository(settings) as repo:
        repo.record_action(
            ActionRecord(job_id="other", account_id="ganyao", action_type=ActionType.SEARCH)
        )
    res_q = await run_screening_pipeline(profile, settings, mode="boss", export_reports=False)
    assert res_q.run.status == "QUOTA_EXCEEDED"
    assert "hourly quota exhausted" in res_q.run.stats.circuit_break_reason
    discover.assert_not_called()

    # 2) Active persistent risk lock -> CIRCUIT_BROKEN without opening Chrome.
    with open_repository(settings) as repo:
        repo.set_risk_lock("ganyao", "BOSS API code 36", 24.0, job_id="rd-job")
    res_lock = await run_screening_pipeline(profile, settings, mode="boss", export_reports=False)
    assert res_lock.run.status == "CIRCUIT_BROKEN"
    assert res_lock.run.stats.circuit_broken is True
    assert "Risk cooldown lock active" in res_lock.run.stats.circuit_break_reason
    discover.assert_not_called()

    # 3) Explicit clear_risk_lock requires confirm=True.
    refused = clear_risk_lock(settings, confirm=False)
    assert refused["cleared"] is False and refused["risk_lock"] is not None
    cleared = clear_risk_lock(settings, confirm=True)
    assert cleared["cleared"] is True and cleared["risk_lock"] is None


async def test_mid_collection_search_quota_saves_partial_checkpoint(repo, tmp_path):
    settings = AppSettings(
        cdp={"account_id": "acct1"},
        storage={"screenshots_dir": str(tmp_path / "png")},
    )
    cdp = Browser()
    cdp.batches = [[listing("c1", "c2")]]
    limiter = RateLimiter(
        RateLimitConfig(hourly_max_searches=1, daily_max_searches=5),
        repo,
        "j",
        account_id="acct1",
        sleep_fn=AsyncMock(),
    )
    collector = BossRecruiterCollector(cdp, CDPNetworkSniffer(cdp), repo, limiter, settings)
    profile = ProfileConfig(
        job={"id": "j", "title": "研发"},
        search={"keywords": ["KVM", "QEMU"], "max_pages_per_keyword": 1},
    )
    with pytest.raises(QuotaExceededError) as err:
        await collector.collect_candidates(profile)
    assert [c.expect_id for c in err.value.partial_candidates] == ["c1", "c2"]
    assert err.value.checkpoint == {"keyword_idx": 1, "collected": 2}
    assert len(cdp.urls) == 1


async def test_multi_city_cap_and_city_query_generation(repo, tmp_path):
    with pytest.raises(ValidationError, match="max_cities_per_run"):
        SearchConfig(keywords=["KVM"], cities=["南京", "上海", "杭州"], max_cities_per_run=2)

    settings = AppSettings(storage={"screenshots_dir": str(tmp_path / "png")})
    cdp = Browser()
    cdp.batches = [[listing("a")], [listing("b")]]
    limiter = RateLimiter(RateLimitConfig(), repo, "j", sleep_fn=AsyncMock())
    collector = BossRecruiterCollector(cdp, CDPNetworkSniffer(cdp), repo, limiter, settings)
    profile = ProfileConfig(
        job={"id": "j", "title": "研发"},
        search={"keywords": ["KVM"], "cities": ["南京", "上海"], "max_pages_per_keyword": 1},
    )
    records, checkpoint = await collector.collect_candidates(profile)
    assert [r.expect_id for r in records] == ["a", "b"]
    assert checkpoint == {"keyword_idx": 2, "collected": 2}
    assert "city=101190100" in cdp.urls[0] and "city=101020100" in cdp.urls[1]


async def test_market_scan_consumes_search_quota(repo, tmp_path):
    settings = AppSettings(storage={"screenshots_dir": str(tmp_path / "png")})
    cdp = Browser()
    cdp.batches = [[("zpgeek/search/joblist.json", market("20K"))]]
    limiter = RateLimiter(
        RateLimitConfig(hourly_max_searches=1),
        repo,
        "market",
        account_id="acct_m",
        sleep_fn=AsyncMock(),
    )
    mc = BossMarketCollector(cdp, CDPNetworkSniffer(cdp), limiter, settings)
    await mc.scan_market("Python", "南京", pages=1)
    with pytest.raises(QuotaExceededError):
        await mc.scan_market("Rust", "南京", pages=1)


def test_legacy_db_migration_adds_account_id_and_risk_locks(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE actions (
            action_id INTEGER PRIMARY KEY AUTOINCREMENT, expect_id TEXT, job_id TEXT,
            action_type TEXT, status TEXT, payload_json TEXT, created_at TEXT
        )"""
    )
    conn.execute(
        "INSERT INTO actions(expect_id,job_id,action_type,status,payload_json,created_at) "
        "VALUES('e1','j1','SEARCH','SUCCESS','{}','2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    db = Database(db_path)
    try:
        db.init_schema()
        row = db.conn.execute("SELECT account_id FROM actions WHERE job_id='j1'").fetchone()
        assert row["account_id"] == "default"
        repo = AutoBossRepository(db)
        lock = repo.set_risk_lock("default", "BOSS API code 36", 12.0)
        assert repo.get_active_risk_lock("default") == lock
    finally:
        db.close()


def test_multi_account_chrome_profile_isolation(tmp_path, monkeypatch):
    default_cdp = CDPSettings(user_data_dir=str(tmp_path / "chrome_profile"))
    assert default_cdp.resolved_user_data_dir() == str(tmp_path / "chrome_profile")

    named_cdp = CDPSettings(user_data_dir=str(tmp_path / "chrome_profile"), account_id="ganyao")
    assert named_cdp.resolved_user_data_dir() == str(tmp_path / "chrome_profile_ganyao")

    with pytest.raises(ValidationError):
        CDPSettings(account_id="../escape")

    monkeypatch.setenv("AUTOBOSS_CDP_ACCOUNT_ID", "pm_ma")
    loaded = load_settings()
    assert loaded.cdp.account_id == "pm_ma"
    assert loaded.cdp.resolved_user_data_dir().endswith("chrome_profile_pm_ma")

    # launch_browser uses the isolated per-account profile path
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_text("", encoding="utf-8")
    launched_cmd = []

    class FakeProc:
        pid = 999

    def fake_popen(cmd, **kwargs):
        launched_cmd.extend(cmd)
        return FakeProc()

    monkeypatch.setattr("autoboss.cdp.launcher.subprocess.Popen", fake_popen)
    launch_browser(
        CDPSettings(
            chrome_path=str(fake_chrome),
            user_data_dir=str(tmp_path / "prof"),
            account_id="ganyao",
        )
    )
    assert any("prof_ganyao" in arg for arg in launched_cmd)


async def test_cli_and_mcp_risk_lock_workflow(tmp_path, monkeypatch):
    db_path = tmp_path / "cli_mcp.db"
    cfg_path = tmp_path / "settings.yaml"
    cfg_path.write_text(
        f'cdp:\n  account_id: "ganyao"\nstorage:\n  db_path: "{db_path.as_posix()}"\n',
        encoding="utf-8",
    )
    settings = load_settings(cfg_path)
    with open_repository(settings) as repo:
        repo.set_risk_lock("ganyao", "BOSS API code 36", 24.0)

    # MCP inspect -> clear
    res_inspect = (
        await mcp.call_tool(
            "autoboss_clear_risk_lock", {"settings_path": str(cfg_path), "confirm": False}
        )
    ).structured_content
    assert res_inspect["cleared"] is False
    assert res_inspect["risk_lock"]["reason"] == "BOSS API code 36"

    # CLI unlock-risk --yes
    runner = CliRunner()
    out = runner.invoke(app, ["unlock-risk", "--settings", str(cfg_path), "--yes"])
    assert out.exit_code == 0 and "True" in out.output

    res_after = (
        await mcp.call_tool(
            "autoboss_clear_risk_lock", {"settings_path": str(cfg_path), "confirm": False}
        )
    ).structured_content
    assert res_after["risk_lock"] is None
