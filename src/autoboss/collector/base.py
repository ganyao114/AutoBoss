"""Shared normalization and passive page collection."""

import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Protocol

from autoboss.cdp.client import CDPClient, CDPCommandError
from autoboss.cdp.network_sniffer import CDPNetworkSniffer
from autoboss.config import ProfileConfig
from autoboss.models import CandidateRecord

from .rate_limiter import RateLimiter

BOSS_CITY_CODES: dict[str, str] = {
    "全国": "100010000",
    "北京": "101010100",
    "上海": "101020100",
    "广州": "101280100",
    "深圳": "101280600",
    "杭州": "101210100",
    "成都": "101270100",
    "南京": "101190100",
    "武汉": "101200100",
    "西安": "101110100",
    "苏州": "101190400",
    "天津": "101030100",
    "重庆": "101040100",
    "长沙": "101250100",
    "厦门": "101230200",
}


def parse_salary_range_k(text: str) -> tuple[float | None, float | None]:
    """Normalize monthly base pay, ignoring extra salary months."""
    value = re.sub(r"[\s,]", "", text or "").lower()
    match = re.fullmatch(
        r"(\d+(?:\.\d+)?)(?:([k千万元]?)[~～至–—-](\d+(?:\.\d+)?))?"
        r"([k千万元])(?:/月)?(?:[·•*×]?\d+薪)?",
        value,
    )
    if not match:
        return None, None
    low, unit, high, end_unit = match.groups()
    scales = {"k": 1, "千": 1, "万": 10, "元": 0.001}
    a = float(low) * scales[unit or end_unit]
    b = float(high or low) * scales[end_unit]
    return (a, b) if a <= b else (None, None)


def parse_years_experience(text: str) -> float | None:
    """Estimate ranges using their midpoint."""
    value = re.sub(r"\s", "", text or "")
    if "应届" in value or "在校" in value or value == "无经验":
        return 0.0
    match = re.fullmatch(
        r"(\d+(?:\.\d+)?)(?:年?[-~至～](\d+(?:\.\d+)?))?年?(以上|以内|以下)?(?:工作经验|经验)?",
        value,
    )
    if not match:
        return None
    low, high, suffix = match.groups()
    if high:
        return (float(low) + float(high)) / 2
    return float(low) / 2 if suffix in ("以内", "以下") else float(low)


def parse_age(text: str) -> int | None:
    match = re.fullmatch(r"(\d{1,3})\s*岁?", (text or "").strip())
    return int(match[1]) if match and 0 < int(match[1]) <= 120 else None


class CollectorProtocol(Protocol):
    async def collect_candidates(
        self, profile: ProfileConfig, *, start_keyword_idx: int = 0, raw_dir: Path | None = None
    ) -> tuple[list[CandidateRecord], dict[str, Any]]: ...

    async def fetch_candidate_detail(
        self,
        candidate: CandidateRecord,
        *,
        detail_url: str | None = None,
        canvas_selector: str = "canvas, .resume-detail, .geek-detail",
    ) -> CandidateRecord: ...

    async def send_greeting(
        self, candidate: CandidateRecord, message: str, *, dry_run: bool = False
    ) -> bool: ...


def field_text(data: dict, *keys: str) -> str:
    for key in keys:
        value = data.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


def skill_names(items: Any) -> list[str]:
    if isinstance(items, str):
        items = re.split(r"[,，、;；]", items)
    names = []
    for item in items or []:
        if isinstance(item, dict):
            item = field_text(item, "name", "skillName", "label", "text", "keyword", "matchName")
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
    return list(dict.fromkeys(names))


class PassiveCollector:
    """Use one caller-owned sniffer per tab. The caller stops it when closing the tab."""

    def __init__(self, cdp: CDPClient, sniffer: CDPNetworkSniffer, rate_limiter: RateLimiter):
        self.cdp = cdp
        self.sniffer = sniffer
        self.rate_limiter = rate_limiter

    def _check(self) -> None:
        self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)

    async def _start(self, pattern: str) -> None:
        self._check()
        await self.sniffer.start()
        self._check()
        self.sniffer.drain(pattern)  # Discard responses from the previous navigation.

    async def _responses(self, pattern: str) -> list[dict[str, Any]]:
        self._check()
        first = await self.sniffer.wait_for_response(pattern, timeout=3.0)
        self._check()
        responses = self.sniffer.drain(pattern)
        if first:
            responses.insert(0, first)
        return [
            r.json_data
            for r in responses
            if 200 <= r.status < 300 and isinstance(r.json_data, dict)
        ]

    async def _navigate(self, url: str) -> None:
        self._check()
        result = await self.cdp.navigate(url)
        self._check()
        if result and result.get("errorText"):
            raise CDPCommandError(result["errorText"])

    async def _pages(self, url: str, pattern: str, pages: int) -> AsyncIterator[dict]:
        await self._start(pattern)
        await self._navigate(url)
        for page in range(pages):
            if page:
                self._check()
                await self.rate_limiter.sleep_scroll()
                self._check()
                await self.cdp.scroll_by(900)
            batch = await self._responses(pattern)
            for payload in batch:
                self._check()
                yield payload
            if await self.rate_limiter.sleep_batch_rest_if_needed() > 0:
                self._check()
            if batch and (batch[-1].get("zpData") or {}).get("hasMore") is False:
                break
