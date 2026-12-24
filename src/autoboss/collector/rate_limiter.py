"""Account-scoped and job-scoped budgets, pacing, and persistent risk locks."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from autoboss.config import RateLimitConfig
from autoboss.models import ActionType, CandidateRecord, utc_now
from autoboss.storage.repository import AutoBossRepository, local_midnight_utc


class CircuitBreakerError(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        self.checkpoint: dict[str, Any] = {}
        self.partial_candidates: list[CandidateRecord] = []
        super().__init__(reason)


class QuotaExceededError(RuntimeError):
    def __init__(
        self,
        action_type: ActionType,
        used: int,
        limit: int,
        window: str = "daily",
    ):
        self.action_type, self.used, self.limit, self.window = (
            action_type,
            used,
            limit,
            window,
        )
        self.checkpoint: dict[str, Any] = {}
        self.partial_candidates: list[CandidateRecord] = []
        super().__init__(f"{action_type.value} {window} quota exhausted ({used}/{limit})")


class ApprovalRequiredError(RuntimeError):
    """Only an approved candidate may receive a greeting."""


class RateLimiter:
    def __init__(
        self,
        config: RateLimitConfig,
        repo: AutoBossRepository,
        job_id: str,
        *,
        account_id: str = "default",
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ):
        self.config = config
        self.repo = repo
        self.job_id = job_id
        self.account_id = (account_id or "default").strip() or "default"
        self._sleep = sleep_fn
        self._rng = rng or random.Random()
        self._session_requests = 0

    @property
    def _scope_account_id(self) -> str | None:
        return self.account_id if self.config.quota_scope == "account" else None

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

    async def sleep_batch_rest_if_needed(self) -> float:
        """Take a human-like multi-minute rest after every N live requests."""
        self._session_requests += 1
        every = self.config.batch_rest_every
        if every > 0 and self._session_requests % every == 0:
            return await self._delay(self.config.batch_rest_delay_sec)
        return 0.0

    def _count_since(self, action_type: ActionType, since) -> int:
        return self.repo.count_actions_since(
            self.job_id,
            action_type,
            since,
            account_id=self._scope_account_id,
        )

    def check_quota(self, action_type: ActionType) -> int:
        """Return remaining actions in the active window or raise QuotaExceededError."""
        midnight = local_midnight_utc()
        if action_type == ActionType.SEARCH:
            one_hour_ago = utc_now() - timedelta(hours=1)
            used_hour = self._count_since(ActionType.SEARCH, one_hour_ago)
            if used_hour >= self.config.hourly_max_searches:
                raise QuotaExceededError(
                    ActionType.SEARCH,
                    used_hour,
                    self.config.hourly_max_searches,
                    window="hourly",
                )
            used_day = self._count_since(ActionType.SEARCH, midnight)
            if used_day >= self.config.daily_max_searches:
                raise QuotaExceededError(
                    ActionType.SEARCH,
                    used_day,
                    self.config.daily_max_searches,
                    window="daily",
                )
            return min(
                self.config.hourly_max_searches - used_hour,
                self.config.daily_max_searches - used_day,
            )

        limits = {
            ActionType.DETAIL_VIEW: self.config.daily_max_detail_views,
            ActionType.GREET: self.config.daily_max_greetings,
        }
        if action_type not in limits:
            return -1
        used = self._count_since(action_type, midnight)
        limit = limits[action_type]
        if used >= limit:
            raise QuotaExceededError(action_type, used, limit, window="daily")
        return limit - used

    def quota_snapshot(self) -> dict[str, Any]:
        """Return current remaining budgets and active risk lock without raising."""
        midnight = local_midnight_utc()
        one_hour_ago = utc_now() - timedelta(hours=1)
        search_used_hour = self._count_since(ActionType.SEARCH, one_hour_ago)
        search_used_day = self._count_since(ActionType.SEARCH, midnight)
        search_rem_hour = max(0, self.config.hourly_max_searches - search_used_hour)
        search_rem_day = max(0, self.config.daily_max_searches - search_used_day)
        detail_used = self._count_since(ActionType.DETAIL_VIEW, midnight)
        greet_used = self._count_since(ActionType.GREET, midnight)
        lock = self.repo.get_active_risk_lock(self.account_id)
        return {
            "account_id": self.account_id,
            "quota_scope": self.config.quota_scope,
            "remaining_today": {
                ActionType.SEARCH.value: min(search_rem_hour, search_rem_day),
                ActionType.DETAIL_VIEW.value: max(
                    0, self.config.daily_max_detail_views - detail_used
                ),
                ActionType.GREET.value: max(0, self.config.daily_max_greetings - greet_used),
            },
            "search_remaining_hour": search_rem_hour,
            "search_remaining_today": search_rem_day,
            "risk_lock": lock.model_dump(mode="json") if lock else None,
        }

    def check_risk_signal(self, signal: str | None) -> None:
        lock = self.repo.get_active_risk_lock(self.account_id)
        if lock is not None:
            raise CircuitBreakerError(
                f"Risk cooldown lock active for account '{lock.account_id}' "
                f"until {lock.expires_at.isoformat()} ({lock.reason})"
            )
        if signal:
            if self.config.risk_cooldown_hours > 0:
                self.repo.set_risk_lock(
                    self.account_id,
                    signal,
                    self.config.risk_cooldown_hours,
                    job_id=self.job_id,
                )
            raise CircuitBreakerError(signal)
