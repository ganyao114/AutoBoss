"""Unified async LLM client layer with OpenAI-compatible and offline mock adapters."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import re
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel

from autoboss.config import LLMSettings

logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

_MIME_OVERRIDES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


class LLMClientError(RuntimeError):
    """Raised when an LLM request fails or returns an invalid payload."""


class LLMResponse(BaseModel):
    """Normalized LLM completion response."""

    content: str
    parsed_json: dict[str, Any] | None = None
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0


@runtime_checkable
class LLMClient(Protocol):
    """Async LLM client protocol for structured JSON completions."""

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        image_paths: list[str] | None = None,
        temperature: float = 0.2,
    ) -> LLMResponse: ...

    async def aclose(self) -> None: ...


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract a JSON object from raw JSON, markdown fences, or mixed prose."""
    cleaned = text.strip().lstrip("\ufeff")
    if not cleaned:
        raise ValueError("Cannot extract JSON object from empty response.")

    # 1. Direct parse
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 2. Markdown ```json ... ``` fenced blocks
    for match in _FENCE_RE.finditer(cleaned):
        candidate = match.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # 3. Scan for the first valid JSON object inside mixed prose
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        brace_pos = cleaned.find("{", idx)
        if brace_pos == -1:
            break
        try:
            obj, _end = decoder.raw_decode(cleaned, brace_pos)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = brace_pos + 1

    raise ValueError(f"No valid JSON object found in LLM output: {cleaned[:200]!r}")


def _encode_image_data_uri(image_path: Path) -> str:
    """Read an image file and encode it as a base64 data URI."""
    suffix = image_path.suffix.lower()
    mime_type = _MIME_OVERRIDES.get(suffix)
    if mime_type is None:
        guessed, _ = mimetypes.guess_type(str(image_path))
        mime_type = guessed or "image/png"
    encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _extract_message_content(data: dict[str, Any]) -> str:
    """Extract text content from an OpenAI-compatible chat completion response."""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMClientError(f"LLM response missing choices: {data}")
    message = choices[0].get("message", {})
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return str(content)


class OpenAICompatLLMClient:
    """Async OpenAI-compatible chat completions client with vision and retry support."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        timeout_sec: float = 60.0,
        max_retries: int = 2,
        retry_base_delay: float = 0.5,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout_sec = timeout_sec
        self.max_retries = max(0, max_retries)
        self.retry_base_delay = retry_base_delay

        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_sec),
                transport=transport,
                trust_env=not _is_local_url(self.base_url),
            )
            self._owns_client = True

    def _build_user_content(
        self,
        user_prompt: str,
        image_paths: list[str] | None,
    ) -> str | list[dict[str, Any]]:
        if not image_paths:
            return user_prompt

        parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        added_images = 0
        for raw_path in image_paths:
            path = Path(raw_path)
            if not path.is_file():
                logger.warning("Skipping missing image path for LLM vision input: %s", path)
                continue
            data_uri = _encode_image_data_uri(path)
            parts.append({"type": "image_url", "image_url": {"url": data_uri}})
            added_images += 1

        return parts if added_images > 0 else user_prompt

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        image_paths: list[str] | None = None,
        temperature: float = 0.2,
    ) -> LLMResponse:
        url = f"{self.base_url}/chat/completions"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        user_content = self._build_user_content(user_prompt, image_paths)
        payload: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_base_delay * (2**attempt))
                    continue
                raise LLMClientError(
                    f"LLM request failed after {attempt + 1} attempts: {exc}"
                ) from exc

            if response.status_code in _RETRYABLE_STATUS_CODES or response.status_code >= 500:
                last_error = LLMClientError(
                    f"LLM HTTP {response.status_code}: {response.text[:300]}"
                )
                if attempt < self.max_retries:
                    retry_after = response.headers.get("Retry-After")
                    delay = self.retry_base_delay * (2**attempt)
                    if retry_after:
                        try:
                            delay = min(float(retry_after), 30.0)
                        except ValueError:
                            pass
                    await asyncio.sleep(delay)
                    continue
                raise last_error

            if response.status_code >= 400:
                raise LLMClientError(
                    f"LLM HTTP {response.status_code}: {response.text[:300]}"
                )

            try:
                data = response.json()
            except ValueError as exc:
                raise LLMClientError(f"LLM returned non-JSON HTTP body: {exc}") from exc

            content = _extract_message_content(data)
            try:
                parsed_json = extract_json_object(content)
            except ValueError as exc:
                raise LLMClientError(f"Failed to parse JSON from LLM content: {exc}") from exc

            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            resolved_model = str(data.get("model") or model)

            return LLMResponse(
                content=content,
                parsed_json=parsed_json,
                model=resolved_model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
            )

        raise LLMClientError(f"LLM request failed unexpectedly: {last_error}")

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _extract_tokens_for_matching(text: str) -> list[str]:
    """Extract meaningful Latin/Chinese terms for deterministic heuristic matching."""
    terms: list[str] = []
    for latin in re.findall(r"[A-Za-z][A-Za-z0-9+#._-]{1,}", text):
        token = latin.lower()
        if token not in {"the", "and", "for", "with", "from", "that", "this", "not", "or"}:
            terms.append(token)
    for zh in re.findall(r"[\u4e00-\u9fff]{2,4}", text):
        if zh not in {
            "具备",
            "真实",
            "环境",
            "项目",
            "经验",
            "熟悉",
            "能力",
            "相关",
            "以及",
            "以上",
            "优先",
            "负责",
            "要求",
            "简历",
            "经历",
            "工程",
        }:
            terms.append(zh)
    # Preserve order while deduplicating
    return list(dict.fromkeys(terms))


def _parse_rubric_section(prompt: str, markers: tuple[str, ...]) -> list[str]:
    """Extract bullet lines following any of the given section headers in a prompt."""
    lines = prompt.splitlines()
    collecting = False
    items: list[str] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            if collecting and items:
                break
            continue
        if any(marker in line for marker in markers):
            collecting = True
            continue
        if collecting:
            if line.startswith(("-", "*", "•", "1.", "2.", "3.", "4.", "5.")):
                item = re.sub(r"^(?:[-*•]|\d+\.)\s*", "", line).strip()
                if item:
                    items.append(item)
            elif line.startswith("#") or line.endswith((":", "：")):
                break
    return items


def _extract_embedded_candidate_json(user_prompt: str) -> dict[str, Any]:
    """Try to parse the candidate JSON object embedded in a screening prompt."""
    try:
        parsed = extract_json_object(user_prompt)
        if "candidate_id" in parsed:
            return parsed
    except ValueError:
        pass
    return {}


class MockLLMClient:
    """Deterministic offline heuristic LLM client for --demo mode and unit tests."""

    def __init__(self, *, model_prefix: str = "mock") -> None:
        self.model_prefix = model_prefix

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str,
        image_paths: list[str] | None = None,
        temperature: float = 0.2,
    ) -> LLMResponse:
        del temperature  # deterministic offline scorer
        combined_prompt = f"{system_prompt}\n{user_prompt}"
        is_l3 = (
            "must_have_checks" in combined_prompt
            or "interview_questions" in combined_prompt
            or "greeting_draft" in combined_prompt
        )

        candidate = _extract_embedded_candidate_json(user_prompt)
        candidate_id = str(candidate.get("candidate_id") or "unknown")

        must_haves = _parse_rubric_section(
            combined_prompt, ("Must-Have", "must_have", "核心硬性要求", "必备条件")
        )
        nice_to_haves = _parse_rubric_section(
            combined_prompt, ("Nice-to-Have", "nice_to_have", "加分项")
        )
        red_flags = _parse_rubric_section(
            combined_prompt, ("Red Flags", "red_flags", "风险项", "减分项", "红线")
        )

        candidate_blob_parts = [
            json.dumps(candidate, ensure_ascii=False) if candidate else user_prompt,
        ]
        candidate_text = " ".join(candidate_blob_parts).lower()

        score = 52.0
        highlights: list[str] = []
        risks: list[str] = []
        must_have_checks: dict[str, str] = {}

        # Evaluate must-have criteria
        for item in must_haves:
            terms = _extract_tokens_for_matching(item)
            hits = [term for term in terms if term in candidate_text]
            hit_ratio = len(hits) / max(1, min(len(terms), 4))
            if hit_ratio >= 0.5 or len(hits) >= 2:
                score += 14.0
                hit_label = ", ".join(hits[:3])
                highlights.append(f"命中核心要求「{item[:24]}」（关键词: {hit_label}）")
                must_have_checks[item] = f"PASS - 履历明确体现相关经验（命中: {hit_label}）"
            elif hits:
                score += 6.0
                hit_label = ", ".join(hits[:2])
                must_have_checks[item] = f"PARTIAL - 部分提及（{hit_label}），需面试深挖落地深度"
                risks.append(f"核心项「{item[:24]}」信息不够充分")
            else:
                score -= 10.0
                must_have_checks[item] = "FAIL - 简历中未发现明确对应证据"
                risks.append(f"未见明显证据满足：{item[:30]}")

        # Evaluate nice-to-have criteria
        for item in nice_to_haves:
            terms = _extract_tokens_for_matching(item)
            hits = [term for term in terms if term in candidate_text]
            if hits:
                score += 6.0
                highlights.append(f"具备加分项：{item[:24]}（{', '.join(hits[:2])}）")

        # Evaluate skills / years / production signals
        skills = candidate.get("skills", [])
        if isinstance(skills, list) and len(skills) >= 3:
            score += 4.0
            highlights.append(f"技能栈覆盖较全：{', '.join(str(s) for s in skills[:4])}")

        years = candidate.get("years_experience")
        if isinstance(years, (int, float)):
            if years >= 3:
                score += 5.0
            elif years < 2:
                score -= 5.0
                risks.append(f"工作年限偏短（{years:g}年）")

        if any(
            kw in candidate_text
            for kw in ("生产", "上线", "架构", "主导", "落地", "production", "million", "高并发")
        ):
            score += 5.0

        # Evaluate red flags
        red_flag_triggers = (
            "培训班",
            "套壳",
            "仅做demo",
            "纯demo",
            "4段工作",
            "频繁跳槽",
            "外包打杂",
        )
        for rf in red_flags:
            rf_terms = _extract_tokens_for_matching(rf)
            matched_rf = [t for t in rf_terms if t in candidate_text and len(t) >= 2]
            if any(trig in candidate_text for trig in red_flag_triggers) or len(matched_rf) >= 2:
                score -= 18.0
                risks.append(f"触发风险项：{rf[:30]}")

        if any(trig in candidate_text for trig in ("培训班", "套壳", "纯demo")):
            score -= 12.0
            if not any("培训班" in r or "套壳" in r or "风险" in r for r in risks):
                risks.append("项目深度偏浅，疑似套壳或培训经历")

        # Vision screenshot bonus context in L3
        valid_images = [p for p in (image_paths or []) if Path(p).is_file()]
        if is_l3 and valid_images:
            highlights.append(f"已结合 {len(valid_images)} 张完整简历截图进行核验")

        clamped_score = round(max(0.0, min(100.0, score)), 1)
        if clamped_score >= 85:
            tier = "S"
        elif clamped_score >= 72:
            tier = "A"
        elif clamped_score >= 55:
            tier = "B"
        else:
            tier = "C"

        if not highlights:
            highlights.append("具备基础相关技术背景，可结合岗位需求进一步评估")
        if not risks:
            risks.append("建议面试阶段核实核心项目中的个人主导职责与量化成果")

        if is_l3:
            expected_pos = str(candidate.get("expected_position") or "相关核心岗位")
            top_skill = (
                str(skills[0]) if isinstance(skills, list) and skills else "核心架构与工程落地"
            )
            interview_questions = [
                (
                    f"请详细介绍一个你主导上线的 {top_skill} 生产项目，"
                    "核心架构选型与线上稳定性如何保障？"
                ),
                "在过往项目中遇到过最棘手的性能瓶颈或评测难题是什么？你如何定位并量化改进效果？",
                "结合你的过往经历，如何平衡快速原型验证与复杂系统长期可维护性？",
            ]
            greeting_draft = (
                f"你好！看到你在{top_skill}及{expected_pos}方向有扎实实践，与我们当前岗位契合度很高，"
                "团队正在推进核心业务落地，方便聊聊具体职责和你的职业期待吗？"
            )
            fallback_check = (
                "PASS - 综合背景符合要求"
                if clamped_score >= 72
                else "PARTIAL - 需补充核验"
            )
            result_obj: dict[str, Any] = {
                "candidate_id": candidate_id,
                "final_score": clamped_score,
                "tier": tier,
                "must_have_checks": must_have_checks or {"核心岗位匹配度": fallback_check},
                "match_highlights": highlights[:4],
                "gaps_or_risks": risks[:3],
                "interview_questions": interview_questions,
                "greeting_draft": greeting_draft,
                "reasoning": (
                    f"离线启发式深度评估得分 {clamped_score}（{tier}级），"
                    f"共命中 {len(highlights)} 项亮点，识别 {len(risks)} 项关注点。"
                ),
            }
        else:
            next_step = (
                "建议进入 L3 深度核查。"
                if clamped_score >= 72.0
                else "暂不优先进入深度核查。"
            )
            result_obj = {
                "candidate_id": candidate_id,
                "prelim_score": clamped_score,
                "tier": tier,
                "match_highlights": highlights[:3],
                "gaps_or_risks": risks[:3],
                "need_deep_dive": clamped_score >= 72.0,
                "reasoning": f"离线启发式初筛得分 {clamped_score}（{tier}级），{next_step}",
            }

        content = json.dumps(result_obj, ensure_ascii=False)
        prompt_tokens = max(
            1,
            (len(system_prompt) + len(user_prompt)) // 4 + 256 * len(valid_images),
        )
        completion_tokens = max(1, len(content) // 4)

        return LLMResponse(
            content=content,
            parsed_json=result_obj,
            model=f"{self.model_prefix}:{model}",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

    async def aclose(self) -> None:
        return None


def _is_local_url(base_url: str) -> bool:
    parsed = urlparse(base_url)
    hostname = (parsed.hostname or "").lower()
    return hostname in _LOCAL_HOSTS


def create_llm_client(settings: LLMSettings, *, use_mock: bool = False) -> LLMClient:
    """Instantiate an LLMClient from LLMSettings."""
    provider = settings.provider.strip().lower()
    if use_mock or provider == "mock":
        return MockLLMClient()

    if (
        not settings.api_key.strip()
        and not _is_local_url(settings.base_url)
        and provider != "ollama"
    ):
        raise ValueError(
            "LLM api_key must be configured for non-local provider "
            f"(provider={settings.provider!r}, base_url={settings.base_url!r}). "
            "Set AUTOBOSS_LLM_API_KEY or switch provider to 'mock'."
        )

    return OpenAICompatLLMClient(
        base_url=settings.base_url,
        api_key=settings.api_key,
        timeout_sec=settings.timeout_sec,
        max_retries=settings.max_retries,
    )
