"""L3 deep multimodal resume reviewer (full details + Canvas screenshot vision)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from autoboss.config import AppSettings, ProfileConfig
from autoboss.models import CandidateRecord, EvaluationResult, EvaluationStage, Tier
from autoboss.screener.l2_text_llm import clamp_score, normalize_str_list, parse_tier
from autoboss.screener.llm_client import LLMClient, MockLLMClient, _is_local_url
from autoboss.screener.pii import build_candidate_llm_payload

logger = logging.getLogger(__name__)

_SUPPORTED_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
_PRIVACY_SCREENSHOT_BLOCK_NOTE = (
    "隐私策略 mask_pii_before_llm=true 已阻止向云端模型发送原始简历截图；"
    "如需视觉精读请使用本地模型或关闭脱敏"
)


def _filter_existing_image_paths(paths: list[str]) -> list[str]:
    """Keep only existing image files suitable for vision model attachments."""
    valid: list[str] = []
    for raw_path in paths:
        path = Path(raw_path)
        if path.is_file() and path.suffix.lower() in _SUPPORTED_IMAGE_SUFFIXES:
            valid.append(str(path))
    return valid


def _normalize_must_have_checks(raw_value: Any) -> dict[str, str]:
    """Normalize must_have_checks into a clean dict[str, str]."""
    if isinstance(raw_value, dict):
        return {
            str(k).strip(): str(v).strip()
            for k, v in raw_value.items()
            if str(k).strip()
        }
    return {}


class L3DeepReviewer:
    """Deep L3 evaluator using full resume details and optional Canvas screenshots."""

    def __init__(
        self,
        profile: ProfileConfig,
        llm_client: LLMClient,
        settings: AppSettings,
        allow_unmasked_screenshots: bool = False,
    ) -> None:
        self.profile = profile
        self.llm_client = llm_client
        self.settings = settings
        self.allow_unmasked_screenshots = allow_unmasked_screenshots
        # Keep vision concurrency conservative to respect rate limits and memory
        self._semaphore = asyncio.Semaphore(max(1, min(2, settings.llm.l2_concurrency)))

    def build_system_prompt(self) -> str:
        """Build the L3 deep-review system prompt."""
        job = self.profile.job
        rubric = self.profile.scoring_rubric

        must_have_block = (
            "\n".join(f"- {item}" for item in rubric.must_have) or "- 无额外硬性要求"
        )
        nice_to_have_block = (
            "\n".join(f"- {item}" for item in rubric.nice_to_have) or "- 无额外加分项"
        )
        red_flags_block = (
            "\n".join(f"- {item}" for item in rubric.red_flags) or "- 无特殊风险项"
        )

        return (
            "你是一名资深技术招聘官与用人经理，正在执行 L3 阶段候选人深度简历精读。"
            "请结合结构化简历详情以及附带的简历截图（如 Canvas 渲染的完整项目经历），"
            "逐条核验 Must-Have 要求，识别深层风险点，"
            "并产出高质量的定制面试追问与破冰打招呼草稿。\n\n"
            f"## 招聘岗位\n"
            f"- 岗位名称: {job.title}\n"
            f"- 工作城市: {job.city or '不限'}\n"
            f"- 预算薪资: {job.salary_range_k[0]:g}K - {job.salary_range_k[1]:g}K\n"
            f"- 期望年限: {job.experience_years[0]:g} - {job.experience_years[1]:g} 年\n"
            f"- 最低学历: {job.education_min}\n"
            f"- JD 摘要:\n{job.jd_summary.strip() or '无'}\n\n"
            f"## 深度评估标准（Scoring Rubric）\n"
            f"### 核心硬性要求（Must-Have，必须逐条核查）:\n{must_have_block}\n\n"
            f"### 加分项（Nice-to-Have）:\n{nice_to_have_block}\n\n"
            f"### 风险项（Red Flags）:\n{red_flags_block}\n\n"
            "## 输出格式要求\n"
            "必须仅返回一个合法 JSON 对象，字段如下：\n"
            "{\n"
            '  "candidate_id": "候选人ID",\n'
            '  "final_score": 0-100之间的数字,\n'
            '  "tier": "S" | "A" | "B" | "C",\n'
            '  "must_have_checks": {\n'
            '    "Must-Have原文": "PASS/PARTIAL/FAIL - 具体依据"\n'
            "  },\n"
            '  "match_highlights": ["核心亮点1", "核心亮点2"],\n'
            '  "gaps_or_risks": ["深度风险或核实点1"],\n'
            '  "interview_questions": ["针对其简历的定制追问1", "追问2", "追问3"],\n'
            '  "greeting_draft": "一段真诚、简洁、个性化的破冰打招呼草稿（60-120字）",\n'
            '  "reasoning": "深度综合评价结论"\n'
            "}"
        )

    def build_user_prompt(
        self,
        candidate: CandidateRecord,
        *,
        image_count: int = 0,
    ) -> str:
        """Build the L3 user prompt with full detail payload and screenshot context."""
        payload = build_candidate_llm_payload(
            candidate,
            include_detail=True,
            mask_pii=self.settings.privacy.mask_pii_before_llm,
        )
        candidate_json = json.dumps(payload, ensure_ascii=False, indent=2)
        vision_note = (
            f"\n注意：随附 {image_count} 张候选人完整简历截图（含可能由 Canvas 渲染的项目经历），"
            "请结合图片与文本一并核对细节。"
            if image_count > 0
            else ""
        )
        return (
            "请对以下候选人完整简历信息进行 L3 深度评估，严格按 JSON Schema 返回结果："
            f"{vision_note}\n"
            f"```json\n{candidate_json}\n```"
        )

    async def evaluate_one(
        self,
        candidate: CandidateRecord,
        allow_unmasked_screenshots: bool | None = None,
    ) -> EvaluationResult:
        """Deeply evaluate a single shortlisted candidate."""
        job_id = candidate.job_id or self.profile.job.id
        model_name = self.settings.llm.model_l3
        threshold = self.profile.scoring_rubric.l2_pass_threshold

        valid_images = _filter_existing_image_paths(candidate.screenshot_paths)
        effective_allow_unmasked = (
            self.allow_unmasked_screenshots
            if allow_unmasked_screenshots is None
            else allow_unmasked_screenshots
        )
        screenshots_withheld = False
        images_to_send = valid_images
        if (
            valid_images
            and self.settings.privacy.mask_pii_before_llm
            and not effective_allow_unmasked
            and not isinstance(self.llm_client, MockLLMClient)
            and not _is_local_url(self.settings.llm.base_url)
        ):
            images_to_send = []
            screenshots_withheld = True

        system_prompt = self.build_system_prompt()
        user_prompt = self.build_user_prompt(candidate, image_count=len(images_to_send))

        try:
            async with self._semaphore:
                response = await self.llm_client.complete_json(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    model=model_name,
                    image_paths=images_to_send,
                    temperature=self.settings.llm.temperature,
                )

            data = response.parsed_json or {}
            raw_score = data.get("final_score", data.get("score", data.get("prelim_score", 0.0)))
            score = clamp_score(raw_score)
            tier = parse_tier(data.get("tier"), score)
            must_have_checks = _normalize_must_have_checks(data.get("must_have_checks"))
            match_highlights = normalize_str_list(data.get("match_highlights"))
            gaps_or_risks = normalize_str_list(data.get("gaps_or_risks"))
            if screenshots_withheld:
                gaps_or_risks.append(_PRIVACY_SCREENSHOT_BLOCK_NOTE)
            interview_questions = normalize_str_list(data.get("interview_questions"))[:3]
            greeting_draft = str(data.get("greeting_draft") or "").strip()
            reasoning = str(data.get("reasoning") or "").strip()

            passed = score >= threshold
            reject_reason = (
                ""
                if passed
                else f"l3_score_below_threshold:{score:g}<{threshold:g}"
            )

            return EvaluationResult(
                expect_id=candidate.expect_id,
                job_id=job_id,
                stage=EvaluationStage.L3,
                passed=passed,
                score=score,
                tier=tier,
                model=response.model or model_name,
                match_highlights=match_highlights,
                gaps_or_risks=gaps_or_risks,
                must_have_checks=must_have_checks,
                interview_questions=interview_questions,
                greeting_draft=greeting_draft,
                need_deep_dive=False,
                reject_reason=reject_reason,
                reasoning=reasoning,
                token_usage={
                    "prompt_tokens": response.prompt_tokens,
                    "completion_tokens": response.completion_tokens,
                },
            )
        except Exception as exc:
            logger.exception("L3 deep review failed for candidate %s", candidate.expect_id)
            return EvaluationResult(
                expect_id=candidate.expect_id,
                job_id=job_id,
                stage=EvaluationStage.L3,
                passed=False,
                score=0.0,
                tier=Tier.C,
                model=model_name,
                reject_reason=f"llm_error: {exc}",
                reasoning=f"L3 深度评估异常: {exc}",
            )

    async def evaluate_batch(
        self,
        candidates: list[CandidateRecord],
        allow_unmasked_screenshots: bool | None = None,
    ) -> list[EvaluationResult]:
        """Deeply evaluate a shortlist of candidates while isolating individual errors."""
        if not candidates:
            return []
        tasks = [
            self.evaluate_one(
                candidate,
                allow_unmasked_screenshots=allow_unmasked_screenshots,
            )
            for candidate in candidates
        ]
        return list(await asyncio.gather(*tasks))
