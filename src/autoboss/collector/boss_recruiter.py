"""Passive BOSS recruiter collection and approval-gated outreach."""

import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from autoboss.cdp.client import CDPClient, CDPCommandError, CDPError
from autoboss.cdp.network_sniffer import CDPNetworkSniffer
from autoboss.config import AppSettings, ProfileConfig
from autoboss.models import (
    ActionRecord,
    ActionType,
    CandidateRecord,
    CandidateState,
    Education,
    WorkExperience,
)
from autoboss.screener.pii import mask_name
from autoboss.storage.repository import AutoBossRepository

from .base import (
    BOSS_CITY_CODES,
    PassiveCollector,
    field_text,
    parse_age,
    parse_salary_range_k,
    parse_years_experience,
    skill_names,
)
from .rate_limiter import (
    ApprovalRequiredError,
    CircuitBreakerError,
    QuotaExceededError,
    RateLimiter,
)

LIST_API_PATTERNS = (
    r"wapi/zpitem/web/boss/search/geeks\.json\b",
    r"wapi/zpjob/(?:rec/geek/list|search/geek|geek/list)\b",
    r"geek/list\b",
)
DETAIL_API_PATTERNS = (r"wapi/zpjob/view/geek/info\b", r"geek/info\b")
_LIST = "|".join(LIST_API_PATTERNS)
_DETAIL = "|".join(DETAIL_API_PATTERNS)
logger = logging.getLogger(__name__)


class ApprovalChangedAfterSend(ApprovalRequiredError):
    """The click succeeded but the reviewer changed the decision."""


def merge_query(url: str, **params: str) -> str:
    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in params]
    return urlunsplit(parts._replace(query=urlencode([*pairs, *params.items()])))


def _entries(data: dict, *keys: str) -> list[dict]:
    for key in keys:
        items = data.get(key)
        if isinstance(items, list) and items:
            return [item for item in items if isinstance(item, dict)]
    return []


def _dates(item: dict) -> dict[str, str]:
    return dict(
        start_date=field_text(item, "startDate", "startTime", "startYear"),
        end_date=field_text(item, "endDate", "endTime", "endYear"),
    )


def _works(data: dict) -> list[WorkExperience]:
    return [
        WorkExperience(
            company=field_text(w, "company", "companyName", "brandName"),
            title=field_text(w, "positionName", "position", "title", "jobName"),
            duration_text=field_text(w, "duration", "timeDesc", "workTime"),
            description=field_text(
                w, "workDesc", "description", "desc", "responsibility", "content"
            ),
            **_dates(w),
        )
        for w in _entries(data, "geekWorks", "workList", "workExpList", "workExperiences", "works")
    ]


def _education(data: dict) -> list[Education]:
    return [
        Education(
            school=field_text(e, "school", "schoolName", "college"),
            major=field_text(e, "major", "majorName"),
            degree=field_text(e, "degreeName", "degree", "education"),
            **_dates(e),
        )
        for e in _entries(data, "geekEdus", "eduList", "educationList", "educations", "edus")
    ]


def _flatten(item: dict) -> dict:
    data = item.copy()
    for key in ("geekCard", "geekInfo", "geekDetail", "resume", "baseInfo"):
        if isinstance(data.get(key), dict):
            data.update({k: v for k, v in data[key].items() if v is not None and v != ""})
    return data


def _nested_text(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("content", "name", "text"):
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                return text.strip()
        return ""
    return value.strip() if isinstance(value, str) else ""


def parse_recruiter_list_payload(
    payload: dict[str, Any], job_id: str, keyword: str = ""
) -> list[CandidateRecord]:
    result = []
    for item in _entries(payload.get("zpData") or {}, "geekList", "geeks", "list"):
        data = _flatten(item)
        expect_id = field_text(data, "expectId", "encryptGeekId", "encGeekId")
        if not expect_id:
            continue
        name = field_text(data, "geekName", "name")
        salary = field_text(data, "salary", "expectSalaryDesc", "salaryDesc")
        low, high = parse_salary_range_k(salary)
        edus = _education(data)
        first = edus[0] if edus else Education()
        degree = field_text(data, "geekDegree", "degreeName", "highestDegreeName") or first.degree
        school = field_text(data, "schoolName", "geekSchool", "eduSchool") or first.school
        edu = field_text(data, "geekEdu")
        if edu in {"初中", "中专", "高中", "大专", "本科", "硕士", "博士", "研究生"}:
            degree = degree or edu
        else:
            school = school or edu
        contacted = any(
            str(data.get(k)).lower() in {"true", "1", "yes"}
            for k in ("haveChat", "contacted", "contact", "contacting")
        )
        works = _works(data)
        if not works:
            current_text = _nested_text(data.get("current"))
            if current_text and "·" in current_text:
                comp, title = current_text.split("·", 1)
                works = [WorkExperience(company=comp.strip(), title=title.strip())]
        summary = field_text(data, "desc", "geekDesc") or _nested_text(data.get("geekDesc"))
        expected_pos = field_text(data, "expectPositionName") or _nested_text(data.get("expect"))
        result.append(
            CandidateRecord(
                job_id=job_id,
                expect_id=expect_id,
                keyword_matched=keyword,
                raw_summary=item,
                name=name,
                name_masked=mask_name(name, expect_id),
                age=parse_age(field_text(data, "geekAge", "ageDesc", "age")),
                years_experience=parse_years_experience(
                    field_text(data, "geekWorkYear", "workYear")
                ),
                education=degree,
                school=school,
                salary_text=salary,
                salary_k_min=low,
                salary_k_max=high,
                city=field_text(data, "expectLocationName", "cityName", "city"),
                expected_position=expected_pos,
                active_status=field_text(data, "activeTimeDesc", "activeDesc"),
                apply_status=field_text(data, "applyStatusDesc"),
                already_contacted=contacted,
                work_experiences=works,
                educations=edus,
                skills=skill_names(data.get("skills") or data.get("matches")),
                summary_text=summary,
            )
        )
    return result


def parse_recruiter_detail_payload(payload: dict[str, Any]) -> tuple[str, str]:
    data = _flatten(payload.get("zpData") or {})
    lines = []

    def section(label: str, *values: str) -> None:
        content = " | ".join(v for v in values if v)
        if content:
            lines.append(f"{label}：{content}")

    section(
        "自我评价",
        field_text(
            data,
            "selfEvaluation",
            "selfEval",
            "geekDesc",
            "advantage",
            "description",
            "desc",
            "introduce",
        ),
    )
    for work in _works(data):
        section("工作经历", *work.model_dump().values())
    for p in _entries(
        data, "geekProjects", "projectList", "projectExpList", "projectExperiences", "projects"
    ):
        section(
            "项目经历",
            field_text(p, "projectName", "name", "title"),
            field_text(p, "role", "projectRole"),
            *_dates(p).values(),
            field_text(p, "projectDesc", "description", "desc", "content"),
            field_text(p, "responsibility", "projectDuty"),
            field_text(p, "achievement", "performance"),
        )
    for edu in _education(data):
        section("教育经历", *edu.model_dump().values())
    section(
        "技能", *skill_names(data.get("skills") or data.get("skillList") or data.get("matches"))
    )
    share = field_text(data, "shareUrl", "shareLink", "shortUrl", "shareURL")
    if not share:
        match = re.search(
            r"https?://(?:\w+\.)?zpurl\.cn/[\w./?&=%-]+", json.dumps(data, ensure_ascii=False)
        )
        share = match[0] if match else ""
    return "\n".join(lines), share


class BossRecruiterCollector(PassiveCollector):
    def __init__(
        self,
        cdp: CDPClient,
        sniffer: CDPNetworkSniffer,
        repo: AutoBossRepository,
        rate_limiter: RateLimiter,
        settings: AppSettings,
    ):
        super().__init__(cdp, sniffer, rate_limiter)
        self.repo = repo
        self.settings = settings

    async def collect_candidates(
        self, profile: ProfileConfig, *, start_keyword_idx: int = 0, raw_dir: Path | None = None
    ) -> tuple[list[CandidateRecord], dict[str, Any]]:
        search = profile.search
        if start_keyword_idx < 0:
            raise ValueError("start_keyword_idx cannot be negative")
        unique_cities = list(dict.fromkeys(c.strip() for c in search.cities if c.strip()))
        if len(unique_cities) > search.max_cities_per_run:
            raise ValueError(
                f"Configured {len(unique_cities)} cities exceeds max_cities_per_run="
                f"{search.max_cities_per_run}"
            )
        keywords = search.keywords or [""]
        targets = (
            [(kw, city) for city in unique_cities for kw in keywords]
            if unique_cities
            else [(kw, "") for kw in keywords]
        )
        found: dict[str, CandidateRecord] = {}
        checkpoint = {"keyword_idx": start_keyword_idx, "collected": 0}
        urls = self.settings.cdp
        try:
            self._check()
            for idx in range(start_keyword_idx, len(targets)):
                self._check()
                self.rate_limiter.check_quota(ActionType.SEARCH)
                if idx > start_keyword_idx:
                    await self.rate_limiter.sleep_keyword_cooldown()
                    self._check()
                    self.rate_limiter.check_quota(ActionType.SEARCH)
                keyword, city = targets[idx]
                url = urls.boss_recruiter_url
                if keyword or city:
                    params: dict[str, str] = {}
                    if keyword:
                        params["keywords"] = keyword
                    if city:
                        params["city"] = BOSS_CITY_CODES.get(city, city)
                    url = merge_query(urls.boss_search_url, **params)
                self.repo.record_action(
                    ActionRecord(
                        job_id=profile.job.id,
                        account_id=self.rate_limiter.account_id,
                        action_type=ActionType.SEARCH,
                        payload={"keyword": keyword, **({"city": city} if city else {})},
                    )
                )
                async for payload in self._pages(url, _LIST, search.max_pages_per_keyword):
                    if raw_dir is not None:
                        raw_dir.mkdir(parents=True, exist_ok=True)
                        path = raw_dir / f"list_{idx}_{uuid4().hex}.json"
                        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                    for record in parse_recruiter_list_payload(payload, profile.job.id, keyword):
                        found.setdefault(record.expect_id, record)
                        checkpoint["collected"] = len(found)
                        if len(found) >= search.max_new_candidates_per_run:
                            return list(found.values()), checkpoint
                checkpoint["keyword_idx"] = idx + 1
        except (CircuitBreakerError, QuotaExceededError) as exc:
            exc.checkpoint = checkpoint
            exc.partial_candidates = list(found.values())
            raise
        return list(found.values()), checkpoint

    @staticmethod
    def _target(candidate: CandidateRecord) -> str:
        # Compare values directly so IDs cannot change the selector.
        return f"""
            const id = {json.dumps(candidate.expect_id)};
            const cards = [...document.querySelectorAll('[data-expect-id], [data-geek-id]')]
                .filter(el => (el.dataset.expectId || el.dataset.geekId) === id
                        && el.getClientRects().length);
            if (cards.length !== 1) return false;
            const card = cards[0];
        """

    async def fetch_candidate_detail(
        self,
        candidate: CandidateRecord,
        *,
        detail_url: str | None = None,
        canvas_selector: str = "canvas, .resume-detail, .geek-detail",
    ) -> CandidateRecord:
        self._check()
        self.rate_limiter.check_quota(ActionType.DETAIL_VIEW)
        await self.rate_limiter.sleep_detail_view()
        await self._start(_DETAIL)
        action = self._reserve(candidate, ActionType.DETAIL_VIEW)
        try:
            if detail_url:
                await self._navigate(detail_url)
            else:
                clicked = await self.cdp.evaluate(
                    "(() => {" + self._target(candidate) + "card.click(); return true;})()"
                )
                self._check()
                if not clicked:
                    raise CDPCommandError(
                        "Candidate card unavailable or ambiguous; supply detail_url"
                    )
        except (CDPError, CircuitBreakerError):
            self._finish(action, "FAILED")
            raise
        self._finish(action, "SUCCESS")
        text = ""
        payloads = await self._responses(_DETAIL)
        matched = False
        for payload in payloads:
            data = _flatten(payload.get("zpData") or {})
            identities = {field_text(data, k) for k in ("expectId", "encryptGeekId")} - {""}
            if identities and candidate.expect_id not in identities:
                continue
            matched = True
            text, link = parse_recruiter_detail_payload(payload)
            candidate.raw_detail = payload
            candidate.share_url = link or candidate.share_url
            if text:
                candidate.detail_text = text
                break

        if payloads and not matched:
            raise CDPCommandError("Detail response belongs to another candidate")
        if not text or await self.cdp.evaluate("Boolean(document.querySelector('canvas'))"):
            self._check()
            try:
                png = await self.cdp.capture_element_screenshot(canvas_selector)
            except CDPCommandError:
                png = None
            self._check()
            if not png:
                png = await self.cdp.capture_screenshot()
                self._check()
            folder = Path(self.settings.storage.screenshots_dir)
            folder.mkdir(parents=True, exist_ok=True)
            filename = f"{candidate.job_id}_{candidate.expect_id}.png"
            if re.search(r'[/\\:*?"<>|]', filename):
                raise ValueError("Unsafe screenshot filename")
            path = folder / filename
            path.write_bytes(png)
            if str(path) not in candidate.screenshot_paths:
                candidate.screenshot_paths.append(str(path))

        self._check()
        self.repo.update_candidate_detail(
            candidate.job_id,
            candidate.expect_id,
            detail_text=candidate.detail_text,
            raw_detail=candidate.raw_detail,
            share_url=candidate.share_url,
            screenshot_paths=candidate.screenshot_paths,
        )
        if await self.rate_limiter.sleep_batch_rest_if_needed() > 0:
            self._check()
        return candidate

    def _reserve(self, candidate: CandidateRecord, kind: ActionType) -> ActionRecord:
        """Reserve quota before the browser action, without holding a lock across awaits."""
        if candidate.job_id != self.rate_limiter.job_id:
            raise ValueError("Candidate and quota job IDs differ")
        with self.repo.db.transaction():
            self.rate_limiter.check_quota(kind)
            if kind == ActionType.GREET:
                stored = self.repo.get_candidate(candidate.job_id, candidate.expect_id)
                if not stored or stored.state != CandidateState.APPROVED:
                    raise ApprovalRequiredError("No current approval in repository")
                if stored.source in {"demo", "local_file"}:
                    raise ApprovalRequiredError("Cannot greet demo or local candidates")
                pending = self.repo.conn.execute(
                    """SELECT 1 FROM actions WHERE job_id=? AND expect_id=?
                       AND action_type='GREET' AND status IN ('PENDING','UNKNOWN','SUCCESS')""",
                    (candidate.job_id, candidate.expect_id),
                ).fetchone()
                if pending:
                    raise ApprovalRequiredError("Greeting already sent or unresolved")
            return self.repo.record_action(
                ActionRecord(
                    job_id=candidate.job_id,
                    account_id=self.rate_limiter.account_id,
                    expect_id=candidate.expect_id,
                    action_type=kind,
                    status="PENDING",
                )
            )

    def _finish(self, action: ActionRecord, status: str) -> None:
        self.repo.conn.execute(
            "UPDATE actions SET status=? WHERE action_id=?", (status, action.action_id)
        )

    async def send_greeting(
        self, candidate: CandidateRecord, message: str, *, dry_run: bool = False
    ) -> bool:
        if candidate.state != CandidateState.APPROVED:
            raise ApprovalRequiredError("Candidate must be approved before greeting")
        if not dry_run and candidate.source in {"demo", "local_file"}:
            raise ApprovalRequiredError("Cannot greet demo or local candidates")
        self.rate_limiter.check_quota(ActionType.GREET)
        if dry_run:
            logger.info("DRY_RUN greeting for %s/%s", candidate.job_id, candidate.expect_id)
            return True
        self._check()
        if not message.strip():
            raise ValueError("Greeting cannot be empty")
        await self.sniffer.start()
        self._check()
        await self.rate_limiter.sleep_greet()
        self._check()
        if candidate.state != CandidateState.APPROVED:
            raise ApprovalRequiredError("Candidate approval changed during cooldown")
        site = urlsplit(self.settings.cdp.boss_recruiter_url)
        origin = f"{site.scheme}://{site.netloc}"
        script = (
            "(() => {"
            + self._target(candidate)
            + f"""
            if (location.origin !== {json.dumps(origin)}) return false;
            const message = {json.dumps(message)};
            const input = card.querySelector('textarea, input.greet-input, [contenteditable=true]');
            const send = card.querySelector(
                '.btn-greet, .greet-btn, .btn-send, [data-action=greet]');
            if (!input || !send || !input.getClientRects().length) return false;
            input.focus();
            if (input.isContentEditable) input.textContent = message;
            else input.value = message;
            input.dispatchEvent(new Event('input', {{bubbles:true}}));
            if (!card.isConnected || !card.contains(send) || send.disabled ||
                send.getAttribute('aria-disabled') === 'true' || !send.getClientRects().length)
                return false;
            send.click();
            return true;
        }})()"""
        )
        action = self._reserve(candidate, ActionType.GREET)
        try:
            sent = await self.cdp.evaluate(script)
            self._check()
        except CircuitBreakerError:
            self._finish(action, "UNKNOWN")
            raise
        except CDPError:
            self._finish(action, "UNKNOWN")
            logger.warning("Greeting outcome unknown; review before retry")
            return False
        if sent is not True:
            self._finish(action, "FAILED")
            return False
        with self.repo.db.transaction():
            self._finish(action, "SUCCESS")
            transitioned = self.repo.transition_candidate_state(
                candidate.job_id,
                candidate.expect_id,
                {CandidateState.APPROVED},
                CandidateState.GREETED,
            )
        if not transitioned:
            # Keep SUCCESS committed so an approval change cannot trigger a second send.
            raise ApprovalChangedAfterSend("Greeting sent but approval changed during send")
        candidate.state = CandidateState.GREETED
        return True
