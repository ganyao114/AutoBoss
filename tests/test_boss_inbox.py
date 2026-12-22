"""Unit tests for the BOSS Zhipin inbound chat inbox collector."""

from __future__ import annotations

from pathlib import Path

import pytest

from autoboss.cdp.client import CDPCommandError
from autoboss.cdp.network_sniffer import CDPNetworkSniffer
from autoboss.collector.boss_inbox import (
    BossInboxCollector,
    parse_inbox_header_metadata,
)
from autoboss.collector.rate_limiter import RateLimiter
from autoboss.config import AppSettings, RateLimitConfig
from autoboss.models import ActionType, CandidateState
from autoboss.storage import AutoBossRepository, Database


class FakeCDP:
    """Minimal fake CDP client for deterministic inbox tests."""

    def __init__(self, responses: list[object], *, screenshot: bytes = b"\x89PNG\r\n\x1a\nfake"):
        self._responses = list(responses)
        self._screenshot = screenshot
        self.handlers: dict[str, list] = {}
        self.navigated: list[str] = []
        self.current_url = "https://www.zhipin.com/web/chat/index"
        self.sent: list[tuple[str, dict | None]] = []

    def on(self, event: str, cb) -> None:
        self.handlers.setdefault(event, []).append(cb)

    def off(self, event: str, cb) -> None:
        if event in self.handlers and cb in self.handlers[event]:
            self.handlers[event].remove(cb)

    async def send(self, method: str, params: dict | None = None) -> dict:
        self.sent.append((method, params))
        return {}

    async def get_current_url(self) -> str:
        return self.current_url

    async def navigate(self, url: str) -> None:
        self.navigated.append(url)
        self.current_url = url

    async def evaluate(self, expression: str, await_promise: bool = True):
        return self._responses.pop(0)

    async def capture_element_screenshot(self, selector: str) -> bytes | None:
        return self._screenshot

    async def capture_screenshot(self) -> bytes:
        return self._screenshot


def _make_repo(tmp_path: Path) -> tuple[Database, AutoBossRepository]:
    db = Database(tmp_path / "inbox.db")
    db.init_schema()
    return db, AutoBossRepository(db)


def test_parse_inbox_header_metadata():
    meta = parse_inbox_header_metadata("林测试 · 29岁 · 5年 · 硕士 · 30-45K·15薪 · 离职-随时到岗")
    assert meta["age"] == 29
    assert meta["years_experience"] == 5.0
    assert meta["education"] == "硕士"
    assert meta["salary_k_min"] == 30.0
    assert meta["salary_k_max"] == 45.0


async def test_list_inbound_candidates_filters_and_scrolls(tmp_path: Path):
    db, repo = _make_repo(tmp_path)
    try:
        settings = AppSettings()
        settings.storage.screenshots_dir = str(tmp_path / "screens")

        async def _no_sleep(_s: float) -> None:
            return None

        limiter = RateLimiter(
            RateLimitConfig(scroll_delay_sec=(0.0, 0.0)), repo, "job1", sleep_fn=_no_sleep
        )
        cdp = FakeCDP(
            [
                {"clickedTab": True, "clickedUnread": True, "newGreetingCount": 12},
                {
                    "newGreetingCount": 12,
                    "items": [
                        {
                            "data_id": "1001-0",
                            "name": "林测试",
                            "job_title": "高级全栈工程师",
                            "time_text": "11:16",
                            "unread_text": "1",
                            "source_tag": "",
                            "last_message": "我有5年大模型应用经验",
                        },
                        {
                            "data_id": "1002-0",
                            "name": "周样本",
                            "job_title": "golang高级工程师",
                            "time_text": "12:33",
                            "unread_text": "1",
                            "source_tag": "",
                            "last_message": "可以发简历吗",
                        },
                    ],
                },
                True,  # scroll moved
                {
                    "newGreetingCount": 12,
                    "items": [
                        {
                            "data_id": "1003-0",
                            "name": "吴模拟",
                            "job_title": "高级全栈工程师",
                            "time_text": "09:45",
                            "unread_text": "",
                            "source_tag": "",
                            "last_message": "已读消息",
                        },
                    ],
                },
                False,  # scroll end
            ]
        )
        sniffer = CDPNetworkSniffer(cdp)
        collector = BossInboxCollector(cdp, sniffer, repo, limiter, settings)

        res = await collector.list_inbound_candidates(
            tab="new_greetings",
            unread_only=True,
            job_filter="全栈",
            max_candidates=10,
            max_scrolls=2,
        )
        assert res["new_greeting_total"] == 12
        assert res["count"] == 1
        assert res["candidates"][0].data_id == "1001-0"
        assert res["candidates"][0].name_masked == "林**"
    finally:
        db.close()


async def test_inspect_inbound_candidate_persists_and_captures_screenshot(tmp_path: Path):
    db, repo = _make_repo(tmp_path)
    try:
        settings = AppSettings()
        settings.storage.screenshots_dir = str(tmp_path / "screens")

        async def _no_sleep(_s: float) -> None:
            return None

        limiter = RateLimiter(
            RateLimitConfig(detail_view_delay_sec=(0.0, 0.0)), repo, "job1", sleep_fn=_no_sleep
        )
        cdp = FakeCDP(
            [
                True,  # clicked item
                "在线简历",  # opened resume button
                {
                    "found": True,
                    "header_summary": "30岁 · 6年 · 本科 · 30-45K",
                    "messages": ["HR您好，我有Python/Agent经验"],
                    "resume_text": "工作经历：主导AI Agent平台研发",
                    "has_canvas": True,
                    "share_url": "https://zpurl.cn/demo123",
                    "full_text": "",
                },
            ]
        )
        sniffer = CDPNetworkSniffer(cdp)
        collector = BossInboxCollector(cdp, sniffer, repo, limiter, settings)

        insp = await collector.inspect_candidate("1001-0", job_id="job1")
        assert insp.share_url == "https://zpurl.cn/demo123"
        assert "主导AI Agent平台研发" in insp.detail_text
        assert len(insp.screenshot_paths) == 1
        assert Path(insp.screenshot_paths[0]).exists()

        stored = repo.get_candidate("job1", "1001-0")
        assert stored is not None
        assert stored.source == "boss_inbox"
        assert stored.state == CandidateState.COLLECTED
        assert stored.salary_k_max == 45.0
        assert limiter.check_quota(ActionType.DETAIL_VIEW) == 39
    finally:
        db.close()


async def test_inspect_missing_candidate_raises_and_does_not_burn_quota(tmp_path: Path):
    db, repo = _make_repo(tmp_path)
    try:
        settings = AppSettings()

        async def _no_sleep(_s: float) -> None:
            return None

        limiter = RateLimiter(
            RateLimitConfig(detail_view_delay_sec=(0.0, 0.0)), repo, "job1", sleep_fn=_no_sleep
        )
        cdp = FakeCDP([False])
        sniffer = CDPNetworkSniffer(cdp)
        collector = BossInboxCollector(cdp, sniffer, repo, limiter, settings)

        with pytest.raises(CDPCommandError):
            await collector.inspect_candidate("missing-0", job_id="job1")
        assert limiter.check_quota(ActionType.DETAIL_VIEW) == 40
    finally:
        db.close()
