import asyncio
import json
import random
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, call
from urllib.parse import parse_qs, urlsplit

import pytest

from autoboss.cdp.client import CDPClient, CDPCommandError
from autoboss.cdp.network_sniffer import CDPNetworkSniffer
from autoboss.collector import (
    ApprovalRequiredError,
    BossMarketCollector,
    BossRecruiterCollector,
    CircuitBreakerError,
    QuotaExceededError,
    RateLimiter,
    analyze_market_jobs,
    parse_age,
    parse_market_jobs_payload,
    parse_recruiter_detail_payload,
    parse_recruiter_list_payload,
    parse_salary_range_k,
    parse_years_experience,
    suggest_profile_updates,
)
from autoboss.config import AppSettings, ProfileConfig, RateLimitConfig
from autoboss.models import ActionRecord, ActionType, CandidateRecord, CandidateState, utc_now
from autoboss.storage.db import Database
from autoboss.storage.repository import AutoBossRepository


@pytest.mark.parametrize(
    "text,expected",
    [
        ("25-45K", (25, 45)),
        ("30-50K·15薪", (30, 50)),
        ("20-35k", (20, 35)),
        ("30K", (30, 30)),
        ("4000-6000元/月", (4, 6)),
        (" 2.5万 - 3万 ", (25, 30)),
        ("面议", (None, None)),
        ("", (None, None)),
        ("300元/天", (None, None)),
        ("40-20K", (None, None)),
    ],
)
def test_salary(text, expected):
    assert parse_salary_range_k(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("5年", 5),
        ("3-5年", 4),
        ("10年以上", 10),
        ("应届生", 0),
        ("在校/应届", 0),
        ("1年以内", 0.5),
        ("1.5年", 1.5),
        ("不限", None),
        ("", None),
    ],
)
def test_years(text, expected):
    assert parse_years_experience(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [("29岁", 29), (" 29 ", 29), ("无", None), ("5年", None), ("1998", None), ("", None)],
)
def test_age(text, expected):
    assert parse_age(text) == expected


CARD = dict(
    geekName="张小雨",
    geekAge="29岁",
    geekWorkYear="5年",
    geekDegree="硕士",
    salary="25-45K·14薪",
    activeTimeDesc="刚刚活跃",
    applyStatusDesc="在职",
    haveChat=1,
    expectPositionName="研发",
    expectLocationName="上海",
    geekWorks=[
        dict(companyName="测试科技", positionName="工程师", workDesc="搜索服务", startDate="2021")
    ],
    geekEdus=[dict(schoolName="测试大学", majorName="数学", degree="硕士")],
    skills=["Python", {"skillName": "SQL"}],
    geekDesc="技术负责人",
)
DETAIL = {
    "zpData": {
        "geekInfo": {
            **CARD,
            "geekProjects": [{"projectName": "推荐系统", "projectDesc": "算法优化"}],
        },
        "shareUrl": "https://zpurl.cn/abc",
    }
}


def test_cards():
    outer = {"expectId": 123, "geekCard": CARD}
    (record,) = parse_recruiter_list_payload(
        {"zpData": {"geekList": [outer, None, {}]}}, "j", "技术"
    )
    assert (record.expect_id, record.name, record.name_masked) == ("123", "张小雨", "张**")
    assert record.raw_summary == outer and record.keyword_matched == "技术"
    assert (record.age, record.years_experience, record.education) == (29, 5, "硕士")
    assert (record.expected_position, record.city) == ("研发", "上海")
    assert (record.salary_k_min, record.salary_k_max) == (25, 45)
    assert record.active_status == "刚刚活跃" and record.apply_status == "在职"
    assert record.already_contacted and record.summary_text == "技术负责人"
    assert record.work_experiences[0].company == "测试科技"
    assert record.work_experiences[0].title == "工程师"
    assert record.educations[0].major == "数学" and record.school == "测试大学"
    assert record.skills == ["Python", "SQL"]


def test_flat():
    item = dict(
        encryptGeekId="xyz",
        ageDesc="32岁",
        geekEdu="本科",
        expectSalaryDesc="面议",
        matches=[{"name": "Java"}],
        desc="后端",
        contacted="0",
    )
    (record,) = parse_recruiter_list_payload({"zpData": {"list": [item]}}, "j")
    assert record.expect_id == "xyz" and record.name_masked == "Candidate_xyz"
    assert record.education == "本科" and record.age == 32 and record.salary_k_min is None
    assert record.skills == ["Java"] and not record.already_contacted
    assert parse_recruiter_list_payload({}, "j") == []


def test_live_search_geeks_payload():
    payload = {
        "zpData": {
            "geeks": [
                {
                    "geekCard": {
                        "expectId": 9988,
                        "encryptGeekId": "enc9988",
                        "name": "陈**",
                        "city": "广州",
                        "workYear": "8年",
                        "salary": "25-35K",
                        "highestDegreeName": "本科",
                        "eduSchool": "测试大学",
                        "activeDesc": "本周活跃",
                        "current": {"name": "示例科技·产品经理"},
                        "expect": {"name": " 游戏平台产品经理"},
                        "geekDesc": {"name": "负责游戏启动器与社区增长"},
                        "contact": False,
                    }
                }
            ]
        }
    }
    (record,) = parse_recruiter_list_payload(payload, "job-pm", "Steam")
    assert record.expect_id == "9988" and record.city == "广州"
    assert record.years_experience == 8.0 and record.education == "本科"
    assert record.school == "测试大学" and record.active_status == "本周活跃"
    assert record.expected_position == "游戏平台产品经理"
    assert record.summary_text == "负责游戏启动器与社区增长"
    assert record.work_experiences[0].company == "示例科技"
    assert record.work_experiences[0].title == "产品经理"
    assert not record.already_contacted


def test_detail_text():
    text, share = parse_recruiter_detail_payload(DETAIL)
    assert all(
        s in text for s in ["算法优化", "推荐系统", "搜索服务", "测试大学", "技术负责人", "SQL"]
    )
    assert share == "https://zpurl.cn/abc"
    assert parse_recruiter_detail_payload({}) == ("", "")
    assert parse_recruiter_detail_payload({"zpData": {"qr": {"url": share}}}) == ("", share)


@pytest.fixture
def repo():
    db = Database(":memory:")
    db.init_schema()
    try:
        yield AutoBossRepository(db)
    finally:
        db.close()


@pytest.fixture
def limiter(repo):
    return RateLimiter(
        RateLimitConfig(daily_max_detail_views=1, daily_max_greetings=1),
        repo,
        "j",
        sleep_fn=AsyncMock(),
        rng=random.Random(9),
    )


@pytest.mark.parametrize("kind", [ActionType.GREET, ActionType.DETAIL_VIEW])
def test_quota(repo, limiter, kind):
    # Actions from another account or yesterday do not consume this account's daily quota.
    repo.record_action(ActionRecord(job_id="other", account_id="other_acct", action_type=kind))
    repo.record_action(
        ActionRecord(job_id="j", action_type=kind, created_at=utc_now() - timedelta(days=1))
    )
    assert limiter.check_quota(kind) == 1
    # Cross-job actions on the same account DO consume the account-scoped quota.
    repo.record_action(ActionRecord(job_id="other_job", action_type=kind))
    with pytest.raises(QuotaExceededError) as err:
        limiter.check_quota(kind)
    assert (err.value.action_type, err.value.used, err.value.limit) == (kind, 1, 1)


async def test_delays_and_risk(limiter):
    waits = [
        await limiter.sleep_scroll(),
        await limiter.sleep_keyword_cooldown(),
        await limiter.sleep_detail_view(),
        await limiter.sleep_greet(),
    ]
    assert limiter._sleep.await_args_list == [call(delay) for delay in waits]
    for value, (low, high) in zip(waits, [(4, 9), (25, 55), (8, 18), (10, 22)], strict=True):
        assert low < value < high
    limiter.check_risk_signal(None)
    with pytest.raises(CircuitBreakerError, match="captcha"):
        limiter.check_risk_signal("captcha")


class Browser(CDPClient):
    """Feed native CDP events through the real sniffer, without a socket."""

    def __init__(self):
        super().__init__("offline")
        self.batches = []
        self.urls = []
        self.scrolls = []
        self.bodies = {}
        self.evaluate = AsyncMock(return_value=True)
        self.capture_element_screenshot = AsyncMock(return_value=b"\x89PNG")
        self.capture_screenshot = AsyncMock(return_value=b"viewport")

    async def send(self, method, params=None, timeout=None):
        if method == "Network.enable":
            return {}
        assert method == "Network.getResponseBody"
        return {"body": self.bodies[params["requestId"]]}

    async def emit_page(self):
        for endpoint, payload in self.batches.pop(0):
            key = str(len(self.bodies))
            self.bodies[key] = json.dumps(payload)
            response = {"url": "https://www.zhipin.com/wapi/" + endpoint, "status": 200}
            self._dispatch(
                {
                    "method": "Network.responseReceived",
                    "params": {"requestId": key, "response": response},
                }
            )
            self._dispatch({"method": "Network.loadingFinished", "params": {"requestId": key}})
        await asyncio.sleep(0)

    async def navigate(self, url):
        self.urls.append(url)
        await self.emit_page()
        return {}

    async def scroll_by(self, delta_y, selector=None):
        self.scrolls.append(delta_y)
        await self.emit_page()


@pytest.fixture
def collector(repo, limiter, tmp_path):
    settings = AppSettings()
    settings.storage.screenshots_dir = str(tmp_path / "png")
    cdp = Browser()
    return BossRecruiterCollector(cdp, CDPNetworkSniffer(cdp), repo, limiter, settings)


@pytest.fixture
def profile():
    return ProfileConfig(
        job={"id": "j", "title": "研发"},
        search={"keywords": ["AI 开发", "Python"], "max_pages_per_keyword": 2},
    )


def listing(*ids, endpoint="zpjob/rec/geek/list"):
    return endpoint, {"zpData": {"geekList": [{"expectId": i} for i in ids]}}


async def test_collect(collector, profile, tmp_path):
    collector.settings.cdp.boss_search_url += "?tag=x&keywords=old#search"
    cdp = collector.cdp
    cdp.batches = [
        [listing("a"), listing("b")],
        [listing("b", "c")],
        [listing("a", "d", endpoint="zpjob/search/geek")],
        [listing("e")],
    ]
    raw = tmp_path / "raw"
    records, checkpoint = await collector.collect_candidates(profile, raw_dir=raw)
    assert [c.expect_id for c in records] == list("abcde")
    assert records[0].keyword_matched == "AI 开发" and records[-1].keyword_matched == "Python"
    assert [parse_qs(urlsplit(u).query)["keywords"][0] for u in cdp.urls] == profile.search.keywords
    assert all(parse_qs(urlsplit(u).query)["tag"] == ["x"] for u in cdp.urls)
    assert len(cdp.scrolls) == 2 and checkpoint == {"keyword_idx": 2, "collected": 5}
    snapshots = [json.loads(p.read_text(encoding="utf8")) for p in raw.glob("*.json")]
    assert len(snapshots) == 5 and listing("a")[1] in snapshots
    assert collector.repo.get_pipeline_stats("j")["actions_today"]["SEARCH"] == 2
    assert collector.rate_limiter._sleep.await_count == 3


async def test_recommend_cap(collector, profile):
    profile.search.keywords = []
    profile.search.max_new_candidates_per_run = 1
    collector.cdp.batches = [[listing("one", "two")]]
    records, _ = await collector.collect_candidates(profile)
    assert [r.expect_id for r in records] == ["one"]
    assert collector.cdp.urls == [collector.settings.cdp.boss_recruiter_url]
    assert not collector.cdp.scrolls


async def test_resume_and_break(collector, profile):
    collector.cdp.batches = [[("zpjob/geek/list", {"code": 37})]]
    with pytest.raises(CircuitBreakerError) as err:
        await collector.collect_candidates(profile, start_keyword_idx=1)
    assert err.value.checkpoint["keyword_idx"] == 1 and "37" in err.value.reason
    assert len(collector.cdp.urls) == 1 and "Python" in collector.cdp.urls[0]
    with pytest.raises(CircuitBreakerError):
        await collector.collect_candidates(profile)
    assert len(collector.cdp.urls) == 1 and not collector.cdp.scrolls


@pytest.fixture
def candidate(repo):
    c = CandidateRecord(job_id="j", expect_id="abc", state=CandidateState.APPROVED)
    repo.upsert_candidate(c)
    return c


@pytest.mark.parametrize("canvas,rich", [(True, True), (False, False), (False, True)])
async def test_fetch(collector, candidate, repo, canvas, rich):
    cdp = collector.cdp
    cdp.batches = [[("zpjob/view/geek/info", DETAIL if rich else {})]]
    cdp.evaluate.return_value = canvas
    if not rich:
        cdp.capture_element_screenshot.return_value = None
    result = await collector.fetch_candidate_detail(
        candidate, detail_url="https://example.org/detail"
    )
    stored = repo.get_candidate("j", "abc")
    if rich:
        assert "算法优化" in stored.detail_text and stored.share_url == "https://zpurl.cn/abc"
        assert stored.raw_detail == DETAIL
    if canvas or not rich:
        assert stored.screenshot_paths == result.screenshot_paths
        path = Path(result.screenshot_paths[0])
        assert path.name == "j_abc.png" and path.read_bytes() == (
            b"\x89PNG" if canvas else b"viewport"
        )
    else:
        cdp.capture_element_screenshot.assert_not_awaited()
    with pytest.raises(QuotaExceededError):
        await collector.fetch_candidate_detail(candidate)


@pytest.mark.parametrize("state", [s for s in CandidateState if s != CandidateState.APPROVED])
async def test_no_approval(collector, candidate, state):
    candidate.state = state
    with pytest.raises(ApprovalRequiredError):
        await collector.send_greeting(candidate, "hello")
    collector.cdp.evaluate.assert_not_awaited()


async def test_partial_checkpoint(collector, profile):
    collector.cdp.batches = [[listing("a")], [("zpjob/geek/list", {"code": 37})]]
    with pytest.raises(CircuitBreakerError) as err:
        await collector.collect_candidates(profile)
    assert err.value.checkpoint == {"keyword_idx": 0, "collected": 1}
    assert [c.expect_id for c in err.value.partial_candidates] == ["a"]


async def test_mismatched_detail(collector, candidate):
    data = {"zpData": {"expectId": "other", "desc": "unrelated"}}
    collector.cdp.batches = [[("zpjob/view/geek/info", data)]]
    with pytest.raises(CDPCommandError):
        await collector.fetch_candidate_detail(candidate, detail_url="https://example.org/detail")
    collector.cdp.capture_element_screenshot.assert_not_awaited()
    assert not candidate.detail_text


async def test_greet(collector, candidate, repo):
    assert await collector.send_greeting(candidate, "你好", dry_run=True)
    collector.cdp.evaluate.assert_not_awaited()
    assert candidate.state == CandidateState.APPROVED
    assert await collector.send_greeting(candidate, "你好")
    collector.cdp.evaluate.assert_awaited_once()
    assert collector.cdp._listeners["Network.responseReceived"]
    assert candidate.state == repo.get_candidate("j", "abc").state == CandidateState.GREETED
    with pytest.raises(QuotaExceededError):
        collector.rate_limiter.check_quota(ActionType.GREET)


async def test_revoked(collector, candidate, repo):
    repo.update_candidate_state("j", "abc", CandidateState.SKIPPED)
    with pytest.raises(ApprovalRequiredError):
        await collector.send_greeting(candidate, "hello")
    collector.cdp.evaluate.assert_not_awaited()


async def test_risk_after_delay(collector, candidate):
    collector.rate_limiter._sleep.side_effect = lambda _: setattr(
        collector.sniffer, "risk_signal", "429"
    )
    with pytest.raises(CircuitBreakerError):
        await collector.send_greeting(candidate, "hello")
    collector.cdp.evaluate.assert_not_awaited()


async def test_browser_failure(collector, candidate, repo):
    collector.cdp.evaluate.side_effect = CDPCommandError("disconnected")
    assert not await collector.send_greeting(candidate, "hello")
    assert repo.get_candidate("j", "abc").state == CandidateState.APPROVED


def market(*salaries):
    return {
        "zpData": {
            "jobList": [
                dict(
                    jobName="开发",
                    brandName="甲",
                    cityName="上海",
                    salaryDesc=s,
                    jobExperience="3年",
                    jobDegree="本科",
                    skills=["Python", " python ", "SQL"],
                )
                for s in salaries
            ]
        }
    }


def test_analysis(profile):
    jobs = parse_market_jobs_payload(market("5-15K", "20K", "30K", "35-45K·15薪", "面议"))
    assert (jobs[0].company_name, jobs[0].city, jobs[0].experience, jobs[0].degree) == (
        "甲",
        "上海",
        "3年",
        "本科",
    )
    a = analyze_market_jobs(jobs, "AI", "上海")
    assert (a.salary_p25_k, a.salary_p50_k, a.salary_p75_k) == (17.5, 25, 32.5)
    assert a.top_skills == [("python", 5), ("sql", 5)]
    before = profile.model_dump()
    diff = suggest_profile_updates(profile, a)
    assert diff["new_keywords"] == ["sql"] and diff["suggested_salary_range_k"] == (17.5, 32.5)
    assert diff["suggested_max_expected_salary_k"] == 35.75
    assert profile.model_dump() == before
    assert analyze_market_jobs([], "", "").salary_p50_k is None
    assert analyze_market_jobs(jobs[:1], "", "").suggested_salary_range_k == (10, 10)
    jobs[0].skills = [f"skill{i}" for i in range(25)]
    assert len(analyze_market_jobs(jobs, "", "").top_skills) == 20


@pytest.mark.parametrize("city", ["上海", "101020100"])
async def test_scan(collector, city):
    collector.settings.cdp.boss_market_url += "?tag=x&city=old#jobs"
    cdp = collector.cdp
    market_collector = BossMarketCollector(
        cdp, collector.sniffer, collector.rate_limiter, collector.settings
    )
    cdp.batches = [[("zpgeek/search/joblist.json", market(s))] for s in ["10K", "30K"]]
    jobs, analysis = await market_collector.scan_market("AI & ML", city, pages=2)
    assert len(jobs) == analysis.total_jobs == 2 and analysis.salary_p50_k == 20
    assert len(cdp.scrolls) == 1
    assert parse_qs(urlsplit(cdp.urls[0]).query) == {
        "query": ["AI & ML"],
        "city": ["101020100"],
        "tag": ["x"],
    }


async def test_greeting_concurrent_rejection_and_duplicate(collector, candidate, repo):
    collector.rate_limiter.config.daily_max_greetings = 3

    def reject(script):
        repo.update_candidate_state("j", "abc", CandidateState.REJECTED)
        return True

    collector.cdp.evaluate.side_effect = reject
    with pytest.raises(ApprovalRequiredError, match="sent"):
        await collector.send_greeting(candidate, "Hello")
    assert repo.get_candidate("j", "abc").state == CandidateState.REJECTED
    repo.update_candidate_state("j", "abc", CandidateState.APPROVED)
    with pytest.raises(ApprovalRequiredError):
        await collector.send_greeting(candidate, "Hello")
    collector.cdp.evaluate.assert_awaited_once()


@pytest.mark.parametrize("source", ["demo", "local_file"])
async def test_offline_greeting(collector, candidate, source):
    candidate.source = source
    assert await collector.send_greeting(candidate, "Hello", dry_run=True)
    with pytest.raises(ApprovalRequiredError):
        await collector.send_greeting(candidate, "Hello")
    collector.cdp.evaluate.assert_not_awaited()


async def test_encrypted_detail_id(collector, candidate):
    data = {"zpData": {"expectId": "other", "encryptGeekId": "abc", "desc": "matched"}}
    collector.cdp.batches = [[("zpjob/view/geek/info", data)]]
    await collector.fetch_candidate_detail(candidate, detail_url="https://example.org/detail")
    assert "matched" in candidate.detail_text
