"""Passive, strictly read-only BOSS Zhipin chat inbox (沟通 / 新招呼) collector."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image
from pydantic import BaseModel, Field

from autoboss.cdp.client import CDPClient, CDPCommandError
from autoboss.cdp.network_sniffer import CDPNetworkSniffer
from autoboss.config import AppSettings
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

from .base import parse_age, parse_salary_range_k, parse_years_experience
from .boss_recruiter import parse_recruiter_detail_payload
from .rate_limiter import RateLimiter

INBOX_URL = "https://www.zhipin.com/web/chat/index"
INBOX_API_PATTERNS = (
    r"wapi/zprelation/friend/(?:filterByLabel|getBossFriendListV2)",
    r"wapi/zpchat/boss/(?:historyMsg|userLastMsg)",
    r"wapi/zpjob/(?:chat/geek/info|view/geek/info)",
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
    age: int | None = None
    last_ts_ms: int | None = None
    relation_type: int | None = None
    source_type: int | None = None


class InboundCandidateInspection(BaseModel):
    """Detailed read-only inspection of one inbound candidate chat + resume."""

    data_id: str
    name: str = ""
    name_masked: str = ""
    job_title: str = ""
    header_summary: str = ""
    age: int | None = None
    years_experience: float | None = None
    education: str = ""
    school: str = ""
    major: str = ""
    city: str = ""
    salary_text: str = ""
    position_status: str = ""
    work_experiences: list[WorkExperience] = Field(default_factory=list)
    educations: list[Education] = Field(default_factory=list)
    initiated_by_candidate: bool | None = None
    has_attachment_resume: bool = False
    messages: list[str] = Field(default_factory=list)
    detail_text: str = ""
    share_url: str = ""
    screenshot_paths: list[str] = Field(default_factory=list)
    resume_tile_paths: list[str] = Field(default_factory=list)
    attachment_screenshot_paths: list[str] = Field(default_factory=list)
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


def parse_inbox_friend_list_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse structured friend metadata from wapi/zprelation/friend/getBossFriendListV2."""
    zp = payload.get("zpData")
    if not isinstance(zp, dict):
        return []
    friend_list = zp.get("friendList")
    if not isinstance(friend_list, list):
        return []
    out: list[dict[str, Any]] = []
    for item in friend_list:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("uid") or "").strip()
        if not uid:
            continue
        age = parse_age(item.get("age"))
        last_ts = item.get("lastTS")
        last_ts_ms = int(last_ts) if isinstance(last_ts, (int, float)) and last_ts > 0 else None
        out.append(
            {
                "uid": uid,
                "name": str(item.get("name") or "").strip(),
                "job_title": str(item.get("jobName") or "").strip(),
                "time_text": str(item.get("lastTime") or "").strip(),
                "age": age,
                "last_ts_ms": last_ts_ms,
                "relation_type": item.get("relationType"),
                "source_type": item.get("sourceType"),
                "source_tag": str(item.get("sourceTitle") or "").strip(),
            }
        )
    return out


def parse_inbox_geek_info_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse plaintext candidate metadata from wapi/zpjob/chat/geek/info."""
    zp = payload.get("zpData")
    data = zp.get("data") if isinstance(zp, dict) else None
    if not isinstance(data, dict):
        return {}
    work_experiences: list[WorkExperience] = []
    for entry in data.get("workExpList") or []:
        if not isinstance(entry, dict):
            continue
        work_experiences.append(
            WorkExperience(
                company=str(entry.get("company") or "").strip(),
                title=str(entry.get("positionName") or "").strip(),
                duration_text=str(entry.get("timeDesc") or "").strip(),
            )
        )
    educations: list[Education] = []
    for entry in data.get("eduExpList") or []:
        if not isinstance(entry, dict):
            continue
        educations.append(
            Education(
                school=str(entry.get("school") or "").strip(),
                major=str(entry.get("major") or "").strip(),
                degree=str(entry.get("degree") or "").strip(),
                start_date=str(entry.get("timeDesc") or "").strip(),
            )
        )
    salary_text = str(data.get("price") or data.get("salaryDesc") or "").strip()
    sal_min, sal_max = parse_salary_range_k(salary_text)
    year_text = str(data.get("year") or "").strip()
    return {
        "uid": str(data.get("uid") or "").strip(),
        "name": str(data.get("name") or "").strip(),
        "age": parse_age(data.get("ageDesc")),
        "year_text": year_text,
        "years_experience": parse_years_experience(year_text),
        "education": str(data.get("edu") or "").strip(),
        "school": str(data.get("school") or "").strip(),
        "major": str(data.get("major") or "").strip(),
        "city": str(data.get("city") or "").strip(),
        "salary_text": salary_text,
        "salary_k_min": sal_min,
        "salary_k_max": sal_max,
        "position": str(data.get("position") or "").strip(),
        "to_position": str(data.get("toPosition") or "").strip(),
        "position_status": str(data.get("positionStatus") or "").strip(),
        "active_time_desc": str(data.get("activeTimeDesc") or "").strip(),
        "in_count": _safe_int(data.get("inCount")),
        "out_count": _safe_int(data.get("outCount")),
        "both_talked": bool(data.get("bothTalked")),
        "relation_type": data.get("relationType"),
        "work_experiences": work_experiences,
        "educations": educations,
    }


def parse_history_messages_payload(
    payload: dict[str, Any], candidate_uid: str
) -> dict[str, Any]:
    """Parse chat history messages and initiator/attachment flags from historyMsg."""
    zp = payload.get("zpData")
    raw_messages = zp.get("messages") if isinstance(zp, dict) else None
    if not isinstance(raw_messages, list):
        return {
            "messages": [],
            "initiated_by_candidate": None,
            "has_attachment_resume_msg": False,
        }
    messages: list[str] = []
    initiated: bool | None = None
    has_attachment = False
    for msg in raw_messages:
        if not isinstance(msg, dict):
            continue
        from_uid = str((msg.get("from") or {}).get("uid") or "").strip()
        if initiated is None and from_uid and candidate_uid:
            initiated = from_uid == candidate_uid
        speaker = "候选人" if from_uid == candidate_uid else "我方"
        body = msg.get("body") or {}
        if not isinstance(body, dict):
            continue
        text = str(body.get("text") or "").strip()
        btype = body.get("type")
        if text:
            messages.append(f"[{speaker}] {text}")
            continue
        if isinstance(body.get("resume"), dict):
            rm = body["resume"]
            summary = (
                f"city={rm.get('city', '')} edu={rm.get('education', '')} "
                f"salary={rm.get('jobSalary', '')}"
            )
            messages.append(f"[{speaker} 简历卡片] {summary.strip()}")
            continue
        body_blob = json.dumps(body, ensure_ascii=False)
        if btype in (7, 12, 13, 14) or "fileName" in body_blob or "resumeId" in body_blob:
            has_attachment = True
            label = str(body.get("fileName") or body.get("title") or "附件简历").strip()
            messages.append(f"[{speaker} 附件] {label}")
    return {
        "messages": messages,
        "initiated_by_candidate": initiated,
        "has_attachment_resume_msg": has_attachment,
    }


def stitch_vertical_pngs(png_list: list[bytes]) -> bytes:
    """Stitch multiple equal-width PNG tiles vertically into one readable image."""
    if not png_list:
        return b""
    if len(png_list) == 1:
        return png_list[0]
    images = [Image.open(BytesIO(raw)).convert("RGB") for raw in png_list]
    try:
        width = max(im.width for im in images)
        total_height = sum(im.height for im in images)
        canvas = Image.new("RGB", (width, total_height), (255, 255, 255))
        y = 0
        for im in images:
            canvas.paste(im, (0, y))
            y += im.height
        buf = BytesIO()
        canvas.save(buf, format="PNG")
        return buf.getvalue()
    finally:
        for im in images:
            im.close()


def _select_tab_js(tab_label: str, unread_only: bool) -> str:
    unread_label = "未读" if unread_only else "全部"
    return f"""
    (() => {{
      const tabLabel = {json.dumps(tab_label)};
      const unreadLabel = {json.dumps(unread_label)};
      let clickedTab = false;
      const tabs = document.querySelectorAll('.chat-label-item span.content, span.content, li');
      for (const el of tabs) {{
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
  const step = Math.max(550, Math.floor((el.clientHeight || 480) * 1.6));
  el.scrollTop = Math.min(el.scrollHeight, before + step);
  el.dispatchEvent(new Event('scroll', { bubbles: true }));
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
  const attachBtn = conv.querySelector('.resume-btn-file');
  const has_attachment_resume = !!(attachBtn && !attachBtn.classList.contains('disabled'));
  const iframe = document.querySelector('iframe[src*="c-resume"]');
  const has_canvas = !!(
    document.querySelector('.resume-detail canvas, .resume-dialog canvas, canvas')
    || (iframe && iframe.contentDocument && iframe.contentDocument.querySelector('canvas'))
  );
  const shareEl = document.querySelector('a[href*="zpurl.cn"]');
  const share_url = shareEl ? (shareEl.getAttribute('href') || '') : '';
  return {
    found: true,
    header_summary,
    messages,
    resume_text,
    has_canvas,
    has_attachment_resume,
    share_url,
    full_text: (conv.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 4000),
  };
})()
"""


# Strictly read-only button: ONLY opens online resume viewer, NEVER clicks "求简历"!
_OPEN_ONLINE_RESUME_JS = r"""
(() => {
  const btn = document.querySelector('a.btn.resume-btn-online, .resume-btn-online');
  if (btn && !btn.classList.contains('disabled')) {
    btn.click();
    return '在线简历';
  }
  const candidates = [
    ...document.querySelectorAll(
      '.chat-conversation button, .chat-conversation a, .chat-conversation span'
    )
  ];
  for (const el of candidates) {
    const txt = (el.innerText || '').trim();
    if (/^(在线简历|查看简历|TA的简历|查看在线简历)$/.test(txt)) {
      el.click();
      return txt;
    }
  }
  return '';
})()
"""

# Strictly read-only: ONLY clicks .resume-btn-file when it is already enabled (resume sent).
_OPEN_ATTACHMENT_RESUME_JS = r"""
(() => {
  const btn = document.querySelector('.resume-btn-file');
  if (btn && !btn.classList.contains('disabled')) {
    btn.click();
    return true;
  }
  return false;
})()
"""

_READ_RESUME_CANVAS_JS = r"""
(() => {
  const f = document.querySelector('.dialog-wrap.active iframe[src*="c-resume"]')
    || document.querySelector('iframe[src*="c-resume"]');
  const c = f?.contentDocument?.querySelector('canvas');
  if (!c || c.width < 200 || c.height < 200) return null;
  try {
    return { w: c.width, h: c.height, dataUrl: c.toDataURL('image/png') };
  } catch (e) {
    return { w: c.width, h: c.height, err: String(e) };
  }
})()
"""


def _rgba_png_to_white_rgb(png_bytes: bytes) -> Image.Image:
    """Composite a transparent RGBA PNG onto a solid white RGB background."""
    im = Image.open(BytesIO(png_bytes)).convert("RGBA")
    bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
    bg.alpha_composite(im)
    im.close()
    rgb = bg.convert("RGB")
    bg.close()
    return rgb


def _slice_png_to_pages(
    png_bytes: bytes, out_dir: Path, prefix: str, safe_id: str, max_pages: int
) -> list[str]:
    """Slice a full-height resume PNG into crisp, vision-friendly JPEG pages."""
    out_dir.mkdir(parents=True, exist_ok=True)
    im = _rgba_png_to_white_rgb(png_bytes)
    paths: list[str] = []
    try:
        w, h = im.size
        if w > 1000:
            ratio = 1000 / w
            im = im.resize((1000, int(h * ratio)), Image.Resampling.LANCZOS)
            w, h = im.size
        slice_h = 1650
        overlap = 60
        y = 0
        idx = 1
        while y < h and idx <= max(1, max_pages):
            y_end = min(h, y + slice_h)
            out_path = out_dir / f"{prefix}_inbox_{safe_id}_p{idx}.jpg"
            im.crop((0, y, w, y_end)).save(out_path, format="JPEG", quality=86, optimize=True)
            paths.append(str(out_path))
            if y_end >= h:
                break
            y = y_end - overlap
            idx += 1
        return paths
    finally:
        im.close()


_RESUME_SCROLL_INFO_JS = r"""
(() => {
  const scroller = document.querySelector(
    '.dialog-wrap.active .resume-detail.iframe-resume-detail,'
    + ' .resume-detail.iframe-resume-detail, .resume-detail-wrap .resume-detail'
  );
  const iframe = document.querySelector('.dialog-wrap.active iframe[src*="c-resume"]')
    || document.querySelector('iframe[src*="c-resume"]');
  if (!scroller || !iframe) return null;
  const r = scroller.getBoundingClientRect();
  return {
    x: Math.max(0, r.left),
    y: Math.max(0, r.top),
    width: Math.min(r.width, window.innerWidth - Math.max(0, r.left)),
    height: Math.min(r.height, window.innerHeight - Math.max(0, r.top)),
    scrollHeight: scroller.scrollHeight,
    clientHeight: scroller.clientHeight,
    scrollTop: scroller.scrollTop,
  };
})()
"""


def _set_resume_scroll_js(top_px: int) -> str:
    return f"""
    (() => {{
      const scroller = document.querySelector(
        '.dialog-wrap.active .resume-detail.iframe-resume-detail,'
        + ' .resume-detail.iframe-resume-detail, .resume-detail-wrap .resume-detail'
      );
      if (!scroller) return -1;
      scroller.scrollTop = {int(top_px)};
      scroller.dispatchEvent(new Event('scroll', {{ bubbles: true }}));
      return scroller.scrollTop;
    }})()
    """


_CLOSE_MODAL_JS = r"""
(() => {
  const btns = document.querySelectorAll(
    '.resume-detail-wrap .close-btn, .resume-common-dialog .close-btn,'
    + ' .dialog-wrap.active .close-btn, .dialog-wrap.active .boss-popup__close,'
    + ' .dialog-wrap.active .icon-close'
  );
  let closed = false;
  for (const btn of btns) {
    if (btn.getClientRects().length) { btn.click(); closed = true; }
  }
  return closed;
})()
"""


class BossInboxCollector:
    """Strictly read-only collector for BOSS Zhipin inbound recruiter messages (沟通 / 新招呼)."""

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
        since_days: int | None = None,
        max_age: int | None = None,
        initiated_only: bool = False,
        max_candidates: int = 50,
        max_scrolls: int = 12,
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
        await asyncio.sleep(0.9)

        friend_meta: dict[str, dict[str, Any]] = {}
        label_ids: set[str] = set()
        collected: dict[str, InboundCandidateSummary] = {}
        new_greeting_total = (
            tab_state.get("newGreetingCount") if isinstance(tab_state, dict) else None
        )
        needle = job_filter.strip().lower()
        cutoff_ms = int((time.time() - since_days * 86400) * 1000) if since_days else None

        def _ingest_api() -> None:
            for resp in self.sniffer.drain(_INBOX_API):
                if not isinstance(resp.json_data, dict):
                    continue
                if "filterByLabel" in resp.url:
                    zp = resp.json_data.get("zpData")
                    if isinstance(zp, dict):
                        for item in zp.get("result") or []:
                            if isinstance(item, dict) and item.get("friendId") is not None:
                                label_ids.add(str(item["friendId"]))
                elif "getBossFriendListV2" in resp.url:
                    for meta in parse_inbox_friend_list_payload(resp.json_data):
                        friend_meta[meta["uid"]] = meta

        for step in range(max_scrolls + 1):
            self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)
            _ingest_api()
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
                uid = data_id.split("-")[0]
                meta = friend_meta.get(uid, {})
                job_title = str(row.get("job_title") or meta.get("job_title") or "").strip()
                if needle and needle not in job_title.lower():
                    continue
                unread_count = _safe_int(row.get("unread_text"))
                if unread_only and unread_count <= 0:
                    continue
                last_ts_ms = meta.get("last_ts_ms")
                if cutoff_ms is not None and last_ts_ms is not None and last_ts_ms < cutoff_ms:
                    continue
                age = meta.get("age")
                if max_age is not None and age is not None and age > max_age:
                    continue
                rel_type = meta.get("relation_type")
                if initiated_only and rel_type is not None and rel_type != 5:
                    continue
                name = str(row.get("name") or meta.get("name") or "").strip()
                collected[data_id] = InboundCandidateSummary(
                    data_id=data_id,
                    name=name,
                    name_masked=mask_name(name, data_id),
                    job_title=job_title,
                    time_text=str(row.get("time_text") or meta.get("time_text") or "").strip(),
                    unread_count=unread_count,
                    source_tag=str(row.get("source_tag") or meta.get("source_tag") or "").strip(),
                    last_message=str(row.get("last_message") or "").strip(),
                    age=age,
                    last_ts_ms=last_ts_ms,
                    relation_type=rel_type,
                    source_type=meta.get("source_type"),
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
            "since_days": since_days,
            "max_age": max_age,
            "initiated_only": initiated_only,
            "new_greeting_total": new_greeting_total,
            "label_id_count": len(label_ids),
            "count": len(collected),
            "candidates": list(collected.values()),
        }

    async def _ensure_active_viewport(self) -> None:
        """Prevent Chromium occlusion throttling from pausing WASM Canvas rendering."""
        for method, params in (
            ("Page.setWebLifecycleState", {"state": "active"}),
            ("Emulation.setFocusEmulationEnabled", {"enabled": True}),
        ):
            try:
                await self.cdp.send(method, params)
            except CDPCommandError:
                pass

    async def _capture_tiled_resume_iframe(
        self, out_dir: Path, prefix: str, safe_id: str, max_scroll_captures: int
    ) -> list[str]:
        """Scroll active WASM Canvas resume and read crisp white-bg PNG tiles via toDataURL."""
        await self._ensure_active_viewport()
        info = await self.cdp.evaluate(_RESUME_SCROLL_INFO_JS)
        canvas_res = await self.cdp.evaluate(_READ_RESUME_CANVAS_JS)
        if isinstance(canvas_res, dict):
            top_url = str(canvas_res.get("dataUrl") or "")
            if top_url.startswith("data:image/png;base64,") and len(top_url) > 4096:
                raw_tiles = [base64.b64decode(top_url.split(",", 1)[1])]
                prev_hash = hashlib.sha256(raw_tiles[0]).hexdigest()[:12]
                if isinstance(info, dict):
                    total_h = int(info.get("scrollHeight") or info.get("height") or 0)
                    view_h = max(200, int(info.get("clientHeight") or info.get("height") or 0))
                    step = max(200, view_h - 60)
                    for idx in range(1, max(1, max_scroll_captures)):
                        y = idx * step
                        if y >= total_h - 40:
                            break
                        y = min(y, max(0, total_h - view_h))
                        await self.cdp.evaluate(_set_resume_scroll_js(y))
                        await asyncio.sleep(0.5)
                        more = await self.cdp.evaluate(_READ_RESUME_CANVAS_JS)
                        more_url = str(more.get("dataUrl") or "") if isinstance(more, dict) else ""
                        if not more_url.startswith("data:image/png;base64,"):
                            continue
                        png_part = base64.b64decode(more_url.split(",", 1)[1])
                        digest = hashlib.sha256(png_part).hexdigest()[:12]
                        if digest == prev_hash:
                            break
                        prev_hash = digest
                        raw_tiles.append(png_part)
                        if y + view_h >= total_h - 20:
                            break
                out_dir.mkdir(parents=True, exist_ok=True)
                paths: list[str] = []
                for idx, tile in enumerate(raw_tiles, start=1):
                    rgb = _rgba_png_to_white_rgb(tile)
                    try:
                        if rgb.width > 900:
                            nh = int(rgb.height * 900 / rgb.width)
                            rgb = rgb.resize((900, nh), Image.Resampling.LANCZOS)
                        out_path = out_dir / f"{prefix}_inbox_{safe_id}_p{idx}.jpg"
                        rgb.save(out_path, format="JPEG", quality=85, optimize=True)
                        paths.append(str(out_path))
                    finally:
                        rgb.close()
                return paths

        if not isinstance(info, dict) or info.get("width", 0) <= 0 or info.get("height", 0) <= 0:
            return []

        clip = {
            "x": info["x"],
            "y": info["y"],
            "width": info["width"],
            "height": info["height"],
            "scale": 1,
        }
        total_h = int(info.get("scrollHeight") or info["height"])
        view_h = int(info.get("clientHeight") or info["height"])
        step = max(200, view_h - 60)

        out_dir.mkdir(parents=True, exist_ok=True)
        tile_paths: list[str] = []
        raw_tiles: list[bytes] = []
        prev_hash = ""
        y = 0
        for idx in range(max(1, max_scroll_captures)):
            await self.cdp.evaluate(_set_resume_scroll_js(y))
            await asyncio.sleep(0.45)
            png = await self.cdp.capture_screenshot(clip=clip)
            digest = hashlib.sha256(png).hexdigest()[:12]
            if digest == prev_hash:
                break
            prev_hash = digest
            raw_tiles.append(png)
            tile_path = out_dir / f"{prefix}_inbox_{safe_id}_tile_{idx}.png"
            tile_path.write_bytes(png)
            tile_paths.append(str(tile_path))
            if y + view_h >= total_h - 10:
                break
            y = min(y + step, max(0, total_h - view_h))
        return tile_paths

    async def inspect_candidate(
        self,
        data_id: str,
        *,
        job_id: str = "",
        open_resume_detail: bool = True,
        capture_screenshot: bool = True,
        include_attachment_resume: bool = True,
        max_scroll_captures: int = 8,
        close_modal: bool = True,
    ) -> InboundCandidateInspection:
        """Open one inbound candidate chat in strictly read-only mode and extract resume."""
        if not data_id.strip():
            raise ValueError("data_id is required")
        candidate_uid = data_id.split("-")[0]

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
                    account_id=self.rate_limiter.account_id,
                    action_type=ActionType.DETAIL_VIEW,
                    status="FAILED",
                    payload={"source": "boss_inbox", "reason": "item_not_found"},
                )
            )
            raise CDPCommandError(
                f"Inbound candidate '{data_id}' is not visible in the current inbox list"
            )

        await asyncio.sleep(1.1)
        self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)

        opened_resume_btn = ""
        if open_resume_detail:
            opened_resume_btn = str(await self.cdp.evaluate(_OPEN_ONLINE_RESUME_JS) or "")
            if opened_resume_btn:
                await asyncio.sleep(1.3)

        captured_responses = self.sniffer.drain(_INBOX_API)
        api_detail_parts: list[str] = []
        geek_info: dict[str, Any] = {}
        history_parsed: dict[str, Any] = {
            "messages": [],
            "initiated_by_candidate": None,
            "has_attachment_resume_msg": False,
        }
        share_url = ""
        raw_detail: dict[str, Any] = {}
        for resp in captured_responses:
            if not isinstance(resp.json_data, dict):
                continue
            if "chat/geek/info" in resp.url:
                parsed = parse_inbox_geek_info_payload(resp.json_data)
                if parsed:
                    geek_info = parsed
                    raw_detail = resp.json_data
            elif "historyMsg" in resp.url:
                history_parsed = parse_history_messages_payload(resp.json_data, candidate_uid)
            elif "view/geek/info" in resp.url or "geek/info" in resp.url:
                text, url = parse_recruiter_detail_payload(resp.json_data)
                if text:
                    api_detail_parts.append(text)
                    raw_detail = raw_detail or resp.json_data
                if url and not share_url:
                    share_url = url

        conv = await self.cdp.evaluate(_READ_CONVERSATION_JS)
        conv = conv if isinstance(conv, dict) else {}
        header_summary = str(conv.get("header_summary") or "").strip()
        messages = history_parsed["messages"] or [
            str(m) for m in (conv.get("messages") or []) if str(m).strip()
        ]
        resume_text = str(conv.get("resume_text") or "").strip()
        has_attachment_resume = bool(
            conv.get("has_attachment_resume") or history_parsed["has_attachment_resume_msg"]
        )
        if not share_url:
            share_url = str(conv.get("share_url") or "").strip()

        detail_sections: list[str] = []
        if geek_info:
            info_lines = [
                f"城市: {geek_info['city']}",
                f"年龄: {geek_info['age']}岁" if geek_info["age"] else "",
                f"经验: {geek_info['year_text']}",
                (
                    f"学历: {geek_info['education']} {geek_info['school']} {geek_info['major']}"
                ).strip(),
                f"期望薪资: {geek_info['salary_text']}",
                f"求职状态: {geek_info['position_status']}",
            ]
            detail_sections.append(
                "【基础档案】\n" + "\n".join(line for line in info_lines if line)
            )
            if geek_info["work_experiences"]:
                exp_lines = [
                    f"- {w.duration_text} | {w.company} | {w.title}"
                    for w in geek_info["work_experiences"]
                ]
                detail_sections.append("【工作履历】\n" + "\n".join(exp_lines))
        elif header_summary:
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
        resume_tile_paths: list[str] = []
        attachment_screenshot_paths: list[str] = []
        out_dir = Path(self.settings.storage.screenshots_dir)
        prefix = _sanitize_filename(job_id or "inbox")
        safe_id = _sanitize_filename(data_id)

        if capture_screenshot and (
            bool(conv.get("has_canvas")) or bool(opened_resume_btn) or not api_detail_parts
        ):
            resume_tile_paths = await self._capture_tiled_resume_iframe(
                out_dir, prefix, safe_id, max_scroll_captures
            )
            if resume_tile_paths:
                screenshot_paths.extend(resume_tile_paths)
            else:
                selector = (
                    ".resume-detail canvas, .resume-dialog, .resume-detail, "
                    ".geek-resume, .chat-conversation"
                )
                png_bytes = await self.cdp.capture_element_screenshot(selector)
                if png_bytes is None:
                    png_bytes = await self.cdp.capture_screenshot()
                if png_bytes:
                    out_dir.mkdir(parents=True, exist_ok=True)
                    out_path = out_dir / f"{prefix}_inbox_{safe_id}.png"
                    out_path.write_bytes(png_bytes)
                    screenshot_paths.append(str(out_path))

        if close_modal and opened_resume_btn:
            await self.cdp.evaluate(_CLOSE_MODAL_JS)
            await asyncio.sleep(0.3)

        if capture_screenshot and include_attachment_resume and has_attachment_resume:
            opened_attach = await self.cdp.evaluate(_OPEN_ATTACHMENT_RESUME_JS)
            if opened_attach:
                await asyncio.sleep(1.5)
                attach_png = await self.cdp.capture_screenshot()
                if attach_png:
                    out_dir.mkdir(parents=True, exist_ok=True)
                    attach_path = out_dir / f"{prefix}_inbox_{safe_id}_attachment.png"
                    attach_path.write_bytes(attach_png)
                    attachment_screenshot_paths.append(str(attach_path))
                    screenshot_paths.append(str(attach_path))
                if close_modal:
                    await self.cdp.evaluate(_CLOSE_MODAL_JS)

        self.repo.record_action(
            ActionRecord(
                expect_id=data_id,
                job_id=job_id or "inbox",
                account_id=self.rate_limiter.account_id,
                action_type=ActionType.DETAIL_VIEW,
                status="SUCCESS",
                payload={
                    "source": "boss_inbox",
                    "opened_resume_btn": opened_resume_btn,
                    "screenshots": len(screenshot_paths),
                    "has_attachment_resume": has_attachment_resume,
                },
            )
        )
        if await self.rate_limiter.sleep_batch_rest_if_needed() > 0:
            self.rate_limiter.check_risk_signal(self.sniffer.risk_signal)

        existing = self.repo.get_candidate(job_id, data_id) if job_id else None
        meta = parse_inbox_header_metadata(header_summary or detail_text)
        name = str(geek_info.get("name") or (existing.name if existing else "")).strip()
        job_title = str(
            geek_info.get("to_position") or (existing.expected_position if existing else "")
        ).strip()
        age = geek_info.get("age") if geek_info.get("age") is not None else meta["age"]
        years = (
            geek_info.get("years_experience")
            if geek_info.get("years_experience") is not None
            else meta["years_experience"]
        )
        edu = geek_info.get("education") or meta["education"]
        school = geek_info.get("school") or ""
        major = geek_info.get("major") or ""
        city = geek_info.get("city") or ""
        sal_text = geek_info.get("salary_text") or meta["salary_text"]
        sal_min = (
            geek_info.get("salary_k_min")
            if geek_info.get("salary_k_min") is not None
            else meta["salary_k_min"]
        )
        sal_max = (
            geek_info.get("salary_k_max")
            if geek_info.get("salary_k_max") is not None
            else meta["salary_k_max"]
        )
        work_exps = geek_info.get("work_experiences") or []
        edus = geek_info.get("educations") or []
        pos_status = geek_info.get("position_status") or ""

        candidate_record: CandidateRecord | None = None
        if job_id:
            if existing is None:
                candidate_record = CandidateRecord(
                    expect_id=data_id,
                    job_id=job_id,
                    source="boss_inbox",
                    name=name,
                    name_masked=mask_name(name, data_id),
                    age=age,
                    years_experience=years,
                    education=edu,
                    school=school,
                    city=city,
                    expected_position=job_title,
                    salary_text=sal_text,
                    salary_k_min=sal_min,
                    salary_k_max=sal_max,
                    active_status=geek_info.get("active_time_desc") or "主动沟通",
                    apply_status=pos_status,
                    summary_text=(header_summary or detail_text)[:1500],
                    work_experiences=work_exps,
                    educations=edus,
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
            age=age,
            years_experience=years,
            education=edu,
            school=school,
            major=major,
            city=city,
            salary_text=sal_text,
            position_status=pos_status,
            work_experiences=work_exps,
            educations=edus,
            initiated_by_candidate=history_parsed["initiated_by_candidate"],
            has_attachment_resume=has_attachment_resume,
            messages=messages,
            detail_text=detail_text,
            share_url=share_url,
            screenshot_paths=screenshot_paths,
            resume_tile_paths=resume_tile_paths,
            attachment_screenshot_paths=attachment_screenshot_paths,
            candidate=candidate_record,
        )
