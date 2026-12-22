"""PII masking and LLM-safe candidate payload builders."""

from __future__ import annotations

import re
from typing import Any

from autoboss.models import CandidateRecord

# Order matters: redact 18-digit IDs before phone numbers to avoid partial matches.
_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d(?:[-\s]?\d{4}){2}(?!\d)")
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])"
)
_WECHAT_RE = re.compile(
    r"(?:微信(?:号)?|(?:wechat|wx)(?:[\s_-]*id|号)?)\s*[:：]?\s*[A-Za-z0-9_-]{5,}",
    re.IGNORECASE,
)
_QQ_RE = re.compile(r"(?<![A-Za-z0-9])qq(?:号)?\s*[:：]?\s*\d{5,12}(?!\d)", re.IGNORECASE)

_SENSITIVE_DETAIL_KEYS = frozenset(
    {
        "name",
        "geekname",
        "realname",
        "phone",
        "mobile",
        "telephone",
        "tel",
        "email",
        "mail",
        "wechat",
        "weixin",
        "wx",
        "idcard",
        "id_card",
    }
)


def mask_name(name: str, fallback_id: str) -> str:
    """Mask a candidate's real name for display or LLM submission.

    Examples:
        "张伟" -> "张**"
        "" -> "Candidate_<short_id>"
    """
    cleaned = name.strip()
    if cleaned:
        return f"{cleaned[0]}**"
    short_id = re.sub(r"[^A-Za-z0-9_-]", "", fallback_id.strip())[:8] or "unknown"
    return f"Candidate_{short_id}"


def redact_name_in_text(text: str, name: str) -> str:
    """Redact occurrences of a candidate's real name inside free text."""
    if not text:
        return text
    cleaned_name = name.strip()
    if len(cleaned_name) < 2:
        return text
    escaped = re.escape(cleaned_name)
    if cleaned_name.isascii():
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)
        return pattern.sub("[NAME_REDACTED]", text)
    return re.sub(escaped, "[NAME_REDACTED]", text, flags=re.IGNORECASE)


def mask_text_pii(text: str) -> str:
    """Redact Chinese mobile numbers, emails, WeChat IDs, QQ numbers, and 18-digit ID cards."""
    if not text:
        return text
    masked = _ID_CARD_RE.sub("[ID_REDACTED]", text)
    masked = _EMAIL_RE.sub("[EMAIL_REDACTED]", masked)
    masked = _WECHAT_RE.sub("[WECHAT_REDACTED]", masked)
    masked = _QQ_RE.sub("[QQ_REDACTED]", masked)
    masked = _PHONE_RE.sub("[PHONE_REDACTED]", masked)
    return masked


def _sanitize_nested(value: Any, *, mask_pii: bool) -> Any:
    """Recursively mask text values and drop sensitive keys in nested structures."""
    if isinstance(value, str):
        return mask_text_pii(value) if mask_pii else value
    if isinstance(value, list):
        return [_sanitize_nested(item, mask_pii=mask_pii) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if mask_pii and key_str.lower() in _SENSITIVE_DETAIL_KEYS:
                continue
            sanitized = _sanitize_nested(item, mask_pii=mask_pii)
            if sanitized not in (None, "", [], {}):
                result[key_str] = sanitized
        return result
    return value


def build_candidate_llm_payload(
    candidate: CandidateRecord,
    *,
    include_detail: bool = False,
    mask_pii: bool = True,
) -> dict[str, Any]:
    """Build a compact, structured candidate dictionary safe for LLM prompts.

    Uses ``candidate_id = candidate.expect_id``. When ``mask_pii=True``, omits the
    candidate's real name and redacts PII from all free-text fields.
    """

    def _clean(text: str) -> str:
        if not mask_pii or not text:
            return text
        return redact_name_in_text(mask_text_pii(text), candidate.name)

    payload: dict[str, Any] = {
        "candidate_id": candidate.expect_id,
    }

    if mask_pii:
        payload["name_masked"] = candidate.name_masked or mask_name(
            candidate.name, candidate.expect_id
        )
    elif candidate.name:
        payload["name"] = candidate.name

    scalar_fields: dict[str, Any] = {
        "gender": candidate.gender,
        "age": candidate.age,
        "years_experience": candidate.years_experience,
        "education": _clean(candidate.education),
        "school": _clean(candidate.school),
        "city": _clean(candidate.city),
        "expected_position": _clean(candidate.expected_position),
        "salary_text": _clean(candidate.salary_text),
        "salary_k_min": candidate.salary_k_min,
        "salary_k_max": candidate.salary_k_max,
        "active_status": _clean(candidate.active_status),
        "apply_status": _clean(candidate.apply_status),
        "keyword_matched": _clean(candidate.keyword_matched),
    }
    for key, value in scalar_fields.items():
        if value not in (None, ""):
            payload[key] = value

    if candidate.skills:
        payload["skills"] = [_clean(skill) for skill in candidate.skills if skill.strip()]

    if candidate.summary_text:
        payload["summary_text"] = _clean(candidate.summary_text)

    if candidate.work_experiences:
        experiences: list[dict[str, str]] = []
        for exp in candidate.work_experiences:
            entry = {
                "company": _clean(exp.company),
                "title": _clean(exp.title),
                "start_date": exp.start_date,
                "end_date": exp.end_date,
                "duration_text": exp.duration_text,
                "description": _clean(exp.description),
            }
            compact = {k: v for k, v in entry.items() if v}
            if compact:
                experiences.append(compact)
        if experiences:
            payload["work_experiences"] = experiences

    if candidate.educations:
        educations: list[dict[str, str]] = []
        for edu in candidate.educations:
            entry = {
                "school": _clean(edu.school),
                "major": _clean(edu.major),
                "degree": _clean(edu.degree),
                "start_date": edu.start_date,
                "end_date": edu.end_date,
            }
            compact = {k: v for k, v in entry.items() if v}
            if compact:
                educations.append(compact)
        if educations:
            payload["educations"] = educations

    if include_detail:
        if candidate.detail_text:
            payload["detail_text"] = _clean(candidate.detail_text)
        if not mask_pii and candidate.raw_detail:
            sanitized_raw = _sanitize_nested(candidate.raw_detail, mask_pii=False)
            if sanitized_raw:
                payload["raw_detail"] = sanitized_raw

    return payload
