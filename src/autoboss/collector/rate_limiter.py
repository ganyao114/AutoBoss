"""Job-scoped daily budgets and pacing."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import Any

from autoboss.config import RateLimitConfig
from autoboss.models import ActionType, CandidateRecord
from autoboss.storage.repository import AutoBossRepository, local_midnight_utc


class CircuitBreakerError(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        self.checkpoint: dict[str, Any] = {}
        self.partial_candidates: list[CandidateRecord] = []
        super().__init__(reason)


class QuotaExceededError(RuntimeError):
    def __init__(self, action_type: ActionType, used: int, limit: int):
        self.action_type, self.used, self.limit = action_type, used, limit
        super().__init__(f"{action_type.value} daily quota exhausted ({used}/{limit})")


class ApprovalRequiredError(RuntimeError):
    """Only an approved candidate may receive a greeting."""


class RateLimiter:
    def __init__(
        self,
        config: RateLimitConfig,
        repo: AutoBossRepository,
        job_id: str,
        *,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ):
        self.config = config
        self.repo = repo
        self.job_id = job_id
        self._sleep = sleep_fn
        self._rng = rng or random.Random()

    async def _delay(self, bounds: tuple[float, float]) -> float:
        seconds = self._rng.uniform(*bounds)
        await self._sleep(seconds)
        return seconds

    async def sleep_scroll(self) -> float:
        return await self._delay(self.config.scroll_delay_sec)

    async def sleep_keyword_cooldown(self) -> float:
        return await self._delay(self.config.keyword_cooldown_sec)

    async def sleep_detail_view(self) -> float:
        return await self._delay(self.config.detail_view_delay_sec)

    async def sleep_greet(self) -> float:
        return await self._delay(self.config.greet_delay_sec)

    def check_quota(self, action_type: ActionType) -> int:
        """Return remaining actions, or -1 for uncapped searches."""
        limits = {
            ActionType.DETAIL_VIEW: self.config.daily_max_detail_views,
            ActionType.GREET: self.config.daily_max_greetings,
        }
        if action_type not in limits:
            return -1
        midnight = local_midnight_utc()
        used = self.repo.count_actions_since(self.job_id, action_type, midnight)
        limit = limits[action_type]
        if used >= limit:
            raise QuotaExceededError(action_type, used, limit)
        return limit - used

    def check_risk_signal(self, signal: str | None) -> None:
        if signal:
            raise CircuitBreakerError(signal)
