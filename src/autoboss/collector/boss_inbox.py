"""Passive BOSS Zhipin chat inbox (inbound messages / 新招呼) collector."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from autoboss.cdp.client import CDPClient, CDPCommandError
from autoboss.cdp.network_sniffer import CDPNetworkSniffer
from autoboss.config import AppSettings
from autoboss.models import (
    ActionRecord,
    ActionType,
    CandidateRecord,
    CandidateState,
)
from autoboss.screener.pii import mask_name
from autoboss.storage.repository import AutoBossRepository

from .base import parse_age, parse_salary_range_k, parse_years_experience
from .boss_recruiter import parse_recruiter_detail_payload
from .rate_limiter import RateLimiter

INBOX_URL = "https://www.zhipin.com/web/chat/index"
INBOX_API_PATTERNS = (
    r"wapi/zp(?:job|boss|chat)/.*(?:geek/info|historyMsg|friend/get|resume)",
    r"geek/info\b",
)
_INBOX_API = "|".join(INBOX_API_PATTERNS)

TAB_LABELS = {
    "new_greetings": "新招呼",
    "all": "全部",
    "chatting": "沟通中",
}


class InboundCandidateSummary(BaseModel):
    """Summary of one candidate in the BOSS recruiter chat inbox."""

    data_id: str
    name: str = ""
    name_masked: str = ""
    job_title: str = ""
    time_text: str = ""
    unread_count: int = 0
    source_tag: str = ""
    last_message: str = ""


class InboundCandidateInspection(BaseModel):
    """Detailed read-only inspection of one inbound candidate chat + resume."""

    data_id: str
    name: str = ""
    name_masked: str = ""
    job_title: str = ""
    header_summary: str = ""
    messages: list[str] = Field(default_factory=list)
    detail_text: str = ""
    share_url: str = ""
    screenshot_paths: list[str] = Field(default_factory=list)
    candidate: CandidateRecord | None = None


def _safe_int(value: Any) -> int:
    text = str(value or "").strip()
    match = re.search(r"\d+", text)
    return int(match.group()) if match else 0


def _sanitize_filename(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("_") or "candidate"


def parse_inbox_header_metadata(header_text: str) -> dict[str, Any]:
    """Extract basic structured fields (age, years, education, salary) from inbox header text."""
    salary_match = re.search(
        r"\d+(?:\.\d+)?(?:\s*[-~至]\s*\d+(?:\.\d+)?)?\s*[Kk万千](?:·\d+薪)?",
        header_text,
    )
    salary_text = salary_match.group(0) if salary_match else ""
    salary_min, salary_max = parse_salary_range_k(salary_text)
    edu_match = re.search(r"(博士|硕士|研究生|MBA|EMBA|本科|大专|专科|高中|中专)", header_text)
    years_match = re.search(
        r"(应届生|在校/应届|\d+年以内|\d+(?:\.\d+)?(?:\s*-\s*\d+(?:\.\d+)?)?年(?:以上)?)",
        header_text,
    )
    age_match = re.search(r"(\d{2})\s*岁", header_text)
    return {
        "salary_text": salary_text,
        "salary_k_min": salary_min,
        "salary_k_max": salary_max,
        "education": edu_match.group(1) if edu_match else "",
        "years_experience": parse_years_experience(years_match.group(1)) if years_match else None,
        "age": parse_age(age_match.group(1)) if age_match else None,
    }


def _select_tab_js(tab_label: str, unread_only: bool) -> str:
    unread_label = "未读" if unread_only else "全部"
    return f"""
    (() => {{
      const tabLabel = {json.dumps(tab_label)};
      const unreadLabel = {json.dumps(unread_label)};
      let clickedTab = false;
      for (const el of document.querySelectorAll('span.content, [class*="tab"] span, li')) {{
        const txt = (el.innerText || '').trim();
        if (txt === tabLabel || txt.startsWith(tabLabel + '(')) {{
          el.click();
          clickedTab = true;
          break;
        }}
      }}
      let clickedUnread = false;
      for (const el of document.querySelectorAll('.chat-message-filter-left span')) {{
        if ((el.innerText || '').trim() === unreadLabel) {{
          el.click();
          clickedUnread = true;
          break;
        }}
      }}
      let newGreetingCount = null;
      for (const el of document.querySelectorAll('span.content, span.badge')) {{
        const m = (el.innerText || '').trim().match(/^新招呼\\((\\d+)\\)$/);
        if (m) {{ newGreetingCount = parseInt(m[1], 10); break; }}
      }}
      return {{ clickedTab, clickedUnread, newGreetingCount }};
    }})()
    """


_READ_ITEMS_JS = r"""
(() => {
  const items = [...document.querySelectorAll('.geek-item[data-id]')];
  const parsed = items.map(el => {
    const data_id = el.getAttribute('data-id') || '';
    const name = (el.querySelector('.geek-name, .name')?.innerText || '').trim();
    const job_title = (el.querySelector('.source-job, .job-name')?.innerText || '').trim();
    const time_text = (el.querySelector('.time, .time-shadow')?.innerText || '').trim();
    const unread_text = (
      el.querySelector('.badge-count, .notice-badge, [class*="badge-count"]')?.innerText || ''
    ).trim();
    const source_tag = (el.querySelector('.source-title')?.innerText || '').trim();
    const last_message = (el.querySelector('.push-text, .gray')?.innerText || '')
      .replace(/\s+/g, ' ')
      .trim();
    return { data_id, name, job_title, time_text, unread_text, source_tag, last_message };
  });
  let newGreetingCount = null;
  for (const el of document.querySelectorAll('span.content, span.badge')) {
    const m = (el.innerText || '').trim().match(/^新招呼\((\d+)\)$/);
    if (m) { newGreetingCount = parseInt(m[1], 10); break; }
  }
  return { items: parsed, newGreetingCount };
})()
"""


_SCROLL_LIST_JS = r"""
(() => {
  const el = document.querySelector('.user-list, .chat-user .b-scroll-stable');
  if (!el) return false;
  const before = el.scrollTop;
  const step = Math.max(360, Math.floor((el.clientHeight || 480) * 0.85));
  el.scrollTop = before + step;
  el.dispatchEvent(new Event('scroll', { bubbles: true }));
  el.dispatchEvent(new WheelEvent('wheel', { deltaY: step, bubbles: true }));
  return el.scrollTop > before;
})()
"""


def _click_item_js(data_id: str) -> str:
    return f"""
    (() => {{
      const targetId = {json.dumps(data_id)};
      const items = [...document.querySelectorAll('.geek-item[data-id]')];
      const item = items.find(el => el.getAttribute('data-id') === targetId);
      if (!item) return false;
      item.scrollIntoView({{ block: 'center' }});
      item.click();
      return true;
    }})()
    """


_READ_CONVERSATION_JS = r"""
(() => {
  const conv = document.querySelector('.chat-conversation, .conversation-box');
  if (!conv) return { found: false };
  const headerEl = conv.querySelector(
    '.base-info, .geek-info, .top-info, .conversation-hd, .chat-position-content'
  );
  const header_summary = (headerEl?.innerText || '').replace(/\s+/g, ' ').trim();
  const msgNodes = [
    ...conv.querySelectorAll('.message-item, .item-myself, .item-friend, .msg-text, .text')
  ];
  const seen = new Set();
  const messages = [];
  for (const node of msgNodes) {
    const txt = (node.innerText || '').replace(/\s+/g, ' ').trim();
    if (txt && txt.length >= 2 && !seen.has(txt)) {
      seen.add(txt);
      messages.push(txt);
    }
    if (messages.length >= 30) break;
  }
  const resumeEl = conv.querySelector(
    '.resume-detail, .geek-resume, .resume-box, .resume-card, [class*="resume"]'
  );
  const resume_text = (resumeEl?.innerText || '').replace(/\s+/g, ' ').trim();
  const has_canvas = !!document.querySelector(
    '.resume-detail canvas, .resume-dialog canvas, .dialog-wrap canvas, canvas'
  );
  const shareEl = document.querySelector('a[href*="zpurl.cn"]');
  const share_url = shareEl ? (shareEl.getAttribute('href') || '') : '';
  return {
    found: true,
    header_summary,
    messages,
    resume_text,
    has_canvas,
    share_url,
    full_text: (conv.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 4000),
  };
})()
"""


_OPEN_ONLINE_RESUME_JS = r"""
(() => {
  const candidates = [
    ...document.querySelectorAll(
      '.chat-conversation button, .chat-conversation a, .chat-conversation span'
    )
  ];
  for (const el of candidates) {
    const txt = (el.innerText || '').trim();
    if (/^(在线简历|查看简历|TA的简历|查看在线简历|附件简历)$/.test(txt)) {
      el.click();
      return txt;
    }
  }
  return '';
})()
"""


class BossInboxCollector:
    """Read-only collector for BOSS Zhipin inbound recruiter messages (沟通 / 新招呼)."""

    def __init__(
        self,
        cdp: CDPClient,
        sniffer: CDPNetworkSniffer,
        repo: AutoBossRepository,
        rate_limiter: RateLimiter,
        settings: AppSettings,
    ) -> None:
        self.cdp = cdp
        self.sniffer = sniffer
        self.repo = repo
        self.rate_limiter = rate_limiter
        self.settings = settings

    async def _ensure_inbox_page(self) -> None:
        current = await self.cdp.get_current_url()
        if "/web/chat/index" not in current:
            await self.cdp.navigate(INBOX_URL)
            await asyncio.sleep(1.2)

    async def list_inbound_candidates(
        self,
        *,
        tab: str = "new_greetings",
        unread_only: bool = False,
        job_filter: str = "",
        max_candidates: int = 50,
        max_scrolls: int = 8,
    ) -> dict[str, Any]:
        """List candidates who proactively messaged or greeted in the BOSS chat inbox."""
        if tab not in TAB_LABELS:
            raise ValueError(f"Unsupported tab '{tab}'; expected one of {list(TAB_LABELS)}")
        if max_candidates < 1:
            raise ValueError("max_candidates must be positive")
        if max_scrolls < 0:
            raise ValueError("max_scrolls cannot be negative")

        await self.sniffer.start()
        self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)
        await self._ensure_inbox_page()
        self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)

        tab_label = TAB_LABELS[tab]
        tab_state = await self.cdp.evaluate(_select_tab_js(tab_label, unread_only))
        await asyncio.sleep(0.8)

        collected: dict[str, InboundCandidateSummary] = {}
        new_greeting_total = (
            tab_state.get("newGreetingCount") if isinstance(tab_state, dict) else None
        )
        needle = job_filter.strip().lower()

        for step in range(max_scrolls + 1):
            self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)
            snapshot = await self.cdp.evaluate(_READ_ITEMS_JS)
            if isinstance(snapshot, dict):
                if snapshot.get("newGreetingCount") is not None:
                    new_greeting_total = snapshot["newGreetingCount"]
                raw_items = snapshot.get("items") or []
            else:
                raw_items = []

            before_count = len(collected)
            for row in raw_items:
                if not isinstance(row, dict):
                    continue
                data_id = str(row.get("data_id") or "").strip()
                if not data_id or data_id in collected:
                    continue
                job_title = str(row.get("job_title") or "").strip()
                if needle and needle not in job_title.lower():
                    continue
                name = str(row.get("name") or "").strip()
                unread_count = _safe_int(row.get("unread_text"))
                if unread_only and unread_count <= 0:
                    continue
                collected[data_id] = InboundCandidateSummary(
                    data_id=data_id,
                    name=name,
                    name_masked=mask_name(name, data_id),
                    job_title=job_title,
                    time_text=str(row.get("time_text") or "").strip(),
                    unread_count=unread_count,
                    source_tag=str(row.get("source_tag") or "").strip(),
                    last_message=str(row.get("last_message") or "").strip(),
                )
                if len(collected) >= max_candidates:
                    break

            if len(collected) >= max_candidates or step >= max_scrolls:
                break
            moved = await self.cdp.evaluate(_SCROLL_LIST_JS)
            if not moved and len(collected) == before_count:
                break
            await self.rate_limiter.sleep_scroll()

        return {
            "tab": tab,
            "tab_label": tab_label,
            "unread_only": unread_only,
            "job_filter": job_filter,
            "new_greeting_total": new_greeting_total,
            "count": len(collected),
            "candidates": list(collected.values()),
        }

    async def inspect_candidate(
        self,
        data_id: str,
        *,
        job_id: str = "",
        open_resume_detail: bool = True,
        capture_screenshot: bool = True,
    ) -> InboundCandidateInspection:
        """Open one inbound candidate chat in read-only mode and extract resume/messages."""
        if not data_id.strip():
            raise ValueError("data_id is required")

        self.rate_limiter.check_quota(ActionType.DETAIL_VIEW)
        await self.sniffer.start()
        self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)
        await self._ensure_inbox_page()
        await self.rate_limiter.sleep_detail_view()
        self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)

        self.sniffer.drain(_INBOX_API)
        clicked = await self.cdp.evaluate(_click_item_js(data_id))
        if not clicked:
            self.repo.record_action(
                ActionRecord(
                    expect_id=data_id,
                    job_id=job_id or "inbox",
                    action_type=ActionType.DETAIL_VIEW,
                    status="FAILED",
                    payload={"source": "boss_inbox", "reason": "item_not_found"},
                )
            )
            raise CDPCommandError(
                f"Inbound candidate '{data_id}' is not visible in the current inbox list"
            )

        await asyncio.sleep(0.9)
        self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)

        opened_resume_btn = ""
        if open_resume_detail:
            opened_resume_btn = str(await self.cdp.evaluate(_OPEN_ONLINE_RESUME_JS) or "")
            if opened_resume_btn:
                await asyncio.sleep(0.9)

        captured_responses = self.sniffer.drain(_INBOX_API)
        api_detail_parts: list[str] = []
        share_url = ""
        raw_detail: dict[str, Any] = {}
        for resp in captured_responses:
            if isinstance(resp.json_data, dict):
                text, url = parse_recruiter_detail_payload(resp.json_data)
                if text:
                    api_detail_parts.append(text)
                    raw_detail = resp.json_data
                if url and not share_url:
                    share_url = url

        conv = await self.cdp.evaluate(_READ_CONVERSATION_JS)
        conv = conv if isinstance(conv, dict) else {}
        header_summary = str(conv.get("header_summary") or "").strip()
        messages = [str(m) for m in (conv.get("messages") or []) if str(m).strip()]
        resume_text = str(conv.get("resume_text") or "").strip()
        if not share_url:
            share_url = str(conv.get("share_url") or "").strip()

        detail_sections: list[str] = []
        if header_summary:
            detail_sections.append(f"【候选人概览】\n{header_summary}")
        if api_detail_parts:
            detail_sections.append("【在线简历详情】\n" + "\n\n".join(api_detail_parts))
        elif resume_text:
            detail_sections.append(f"【简历卡片】\n{resume_text}")
        if messages:
            detail_sections.append("【沟通记录】\n" + "\n".join(f"- {m}" for m in messages[:20]))
        if not detail_sections and conv.get("full_text"):
            detail_sections.append(str(conv["full_text"]))
        detail_text = "\n\n".join(detail_sections)

        screenshot_paths: list[str] = []
        should_capture = capture_screenshot and (
            bool(conv.get("has_canvas")) or bool(opened_resume_btn) or not api_detail_parts
        )
        if should_capture:
            selector = (
                ".resume-detail canvas, .resume-dialog, .resume-detail, "
                ".geek-resume, .chat-conversation"
            )
            png_bytes = await self.cdp.capture_element_screenshot(selector)
            if png_bytes is None:
                png_bytes = await self.cdp.capture_screenshot()
            if png_bytes:
                out_dir = Path(self.settings.storage.screenshots_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                prefix = _sanitize_filename(job_id or "inbox")
                out_path = out_dir / f"{prefix}_inbox_{_sanitize_filename(data_id)}.png"
                out_path.write_bytes(png_bytes)
                screenshot_paths.append(str(out_path))

        self.repo.record_action(
            ActionRecord(
                expect_id=data_id,
                job_id=job_id or "inbox",
                action_type=ActionType.DETAIL_VIEW,
                status="SUCCESS",
                payload={
                    "source": "boss_inbox",
                    "opened_resume_btn": opened_resume_btn,
                    "screenshots": len(screenshot_paths),
                },
            )
        )

        # Read visible row metadata if available to fill name/job_title
        existing = self.repo.get_candidate(job_id, data_id) if job_id else None
        name = existing.name if existing else ""
        job_title = existing.expected_position if existing else ""
        meta = parse_inbox_header_metadata(header_summary or detail_text)

        candidate_record: CandidateRecord | None = None
        if job_id:
            if existing is None:
                candidate_record = CandidateRecord(
                    expect_id=data_id,
                    job_id=job_id,
                    source="boss_inbox",
                    name=name,
                    name_masked=mask_name(name, data_id),
                    age=meta["age"],
                    years_experience=meta["years_experience"],
                    education=meta["education"],
                    expected_position=job_title,
                    salary_text=meta["salary_text"],
                    salary_k_min=meta["salary_k_min"],
                    salary_k_max=meta["salary_k_max"],
                    active_status="主动沟通",
                    summary_text=(header_summary or detail_text)[:1500],
                    detail_text=detail_text,
                    raw_detail=raw_detail,
                    share_url=share_url,
                    screenshot_paths=screenshot_paths,
                    state=CandidateState.COLLECTED,
                )
                candidate_record, _ = self.repo.upsert_candidate(candidate_record)
            else:
                self.repo.update_candidate_detail(
                    job_id,
                    data_id,
                    detail_text=detail_text,
                    raw_detail=raw_detail or None,
                    share_url=share_url,
                    screenshot_paths=screenshot_paths or None,
                )
                candidate_record = self.repo.get_candidate(job_id, data_id)

        return InboundCandidateInspection(
            data_id=data_id,
            name=name,
            name_masked=mask_name(name, data_id),
            job_title=job_title,
            header_summary=header_summary,
            messages=messages,
            detail_text=detail_text,
            share_url=share_url,
            screenshot_paths=screenshot_paths,
            candidate=candidate_record,
        )
