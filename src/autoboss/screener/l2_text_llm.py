"""L2 async text LLM batch screener with structured rubric scoring."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from autoboss.config import AppSettings, ProfileConfig
from autoboss.models import CandidateRecord, EvaluationResult, EvaluationStage, Tier
from autoboss.screener.llm_client import LLMClient
from autoboss.screener.pii import build_candidate_llm_payload

logger = logging.getLogger(__name__)


def clamp_score(raw_value: Any) -> float:
    """Parse and clamp a numeric score into [0.0, 100.0]."""
    try:
        numeric = float(raw_value)
    except (TypeError, ValueError):
        return 0.0
    return round(max(0.0, min(100.0, numeric)), 2)


def tier_from_score(score: float) -> Tier:
    """Derive a fallback S/A/B/C tier from a numeric score."""
    if score >= 85.0:
        return Tier.S
    if score >= 72.0:
        return Tier.A
    if score >= 55.0:
        return Tier.B
    return Tier.C


def parse_tier(raw_tier: Any, score: float) -> Tier:
    """Parse a tier string into Tier enum, falling back to score-based mapping."""
    if isinstance(raw_tier, Tier):
        return raw_tier
    if isinstance(raw_tier, str):
        normalized = raw_tier.strip().upper()
        try:
            return Tier(normalized)
        except ValueError:
            pass
    return tier_from_score(score)


def normalize_str_list(raw_value: Any) -> list[str]:
    """Normalize a JSON field into a clean list of non-empty strings."""
    if isinstance(raw_value, list):
        return [str(item).strip() for item in raw_value if str(item).strip()]
    if isinstance(raw_value, str) and raw_value.strip():
        return [raw_value.strip()]
    return []


class L2TextScreener:
    """Async L2 text-only LLM screener with bounded concurrency and error isolation."""

    def __init__(
        self,
        profile: ProfileConfig,
        llm_client: LLMClient,
        settings: AppSettings,
    ) -> None:
        self.profile = profile
        self.llm_client = llm_client
        self.settings = settings
        self._semaphore = asyncio.Semaphore(max(1, settings.llm.l2_concurrency))

    def build_system_prompt(self) -> str:
        """Build the L2 system prompt encoding job requirements and scoring rubric."""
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
            "你是一名资深技术招聘专家，正在执行候选人 L2 阶段批量初筛。"
            "请严格对照岗位画像与评分标准，仅依据候选人结构化摘要信息进行客观评估，严禁编造未出现的事实。\n\n"
            f"## 招聘岗位\n"
            f"- 岗位名称: {job.title}\n"
            f"- 工作城市: {job.city or '不限'}\n"
            f"- 预算薪资: {job.salary_range_k[0]:g}K - {job.salary_range_k[1]:g}K\n"
            f"- 期望年限: {job.experience_years[0]:g} - {job.experience_years[1]:g} 年\n"
            f"- 最低学历: {job.education_min}\n"
            f"- JD 摘要:\n{job.jd_summary.strip() or '无'}\n\n"
            f"## 评分标准（Scoring Rubric）\n"
            f"### 核心硬性要求（Must-Have）:\n{must_have_block}\n\n"
            f"### 加分项（Nice-to-Have）:\n{nice_to_have_block}\n\n"
            f"### 风险项（Red Flags）:\n{red_flags_block}\n\n"
            "## 评级参考\n"
            "- S (85-100): 高度匹配，核心硬性要求扎实且具备显著加分项\n"
            "- A (72-84): 匹配良好，值得进入 L3 深度简历精读\n"
            "- B (55-71): 部分匹配或存在明显短板，暂作为备选\n"
            "- C (0-54): 不匹配或触发严重风险项\n\n"
            "## 输出格式要求\n"
            "必须仅返回一个合法 JSON 对象，字段如下：\n"
            "{\n"
            '  "candidate_id": "候选人ID",\n'
            '  "prelim_score": 0-100之间的数字,\n'
            '  "tier": "S" | "A" | "B" | "C",\n'
            '  "match_highlights": ["亮点1", "亮点2"],\n'
            '  "gaps_or_risks": ["缺口或风险1"],\n'
            '  "need_deep_dive": true 或 false,\n'
            '  "reasoning": "简明扼要的综合评分理由"\n'
            "}"
        )

    def build_user_prompt(self, candidate: CandidateRecord) -> str:
        """Build the sanitized per-candidate user prompt."""
        payload = build_candidate_llm_payload(
            candidate,
            include_detail=False,
            mask_pii=self.settings.privacy.mask_pii_before_llm,
        )
        candidate_json = json.dumps(payload, ensure_ascii=False, indent=2)
        return (
            "请评估以下候选人（已做脱敏处理）并严格按照 JSON Schema 返回初筛结果：\n"
            f"```json\n{candidate_json}\n```"
        )

    async def evaluate_one(self, candidate: CandidateRecord) -> EvaluationResult:
        """Evaluate a single candidate with semaphore-bounded concurrency and error isolation."""
        job_id = candidate.job_id or self.profile.job.id
        model_name = self.settings.llm.model_l2
        threshold = self.profile.scoring_rubric.l2_pass_threshold

        system_prompt = self.build_system_prompt()
        user_prompt = self.build_user_prompt(candidate)

        try:
            async with self._semaphore:
                response = await self.llm_client.complete_json(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    model=model_name,
                    temperature=self.settings.llm.temperature,
                )

            data = response.parsed_json or {}
            raw_score = data.get("prelim_score", data.get("score", 0.0))
            score = clamp_score(raw_score)
            tier = parse_tier(data.get("tier"), score)
            match_highlights = normalize_str_list(data.get("match_highlights"))
            gaps_or_risks = normalize_str_list(data.get("gaps_or_risks"))

            raw_deep_dive = data.get("need_deep_dive")
            if isinstance(raw_deep_dive, bool):
                need_deep_dive = raw_deep_dive
            else:
                need_deep_dive = score >= threshold

            reasoning = str(data.get("reasoning") or "").strip()
            passed = score >= threshold
            reject_reason = (
                ""
                if passed
                else f"l2_score_below_threshold:{score:g}<{threshold:g}"
            )

            return EvaluationResult(
                expect_id=candidate.expect_id,
                job_id=job_id,
                stage=EvaluationStage.L2,
                passed=passed,
                score=score,
                tier=tier,
                model=response.model or model_name,
                match_highlights=match_highlights,
                gaps_or_risks=gaps_or_risks,
                need_deep_dive=need_deep_dive,
                reject_reason=reject_reason,
                reasoning=reasoning,
                token_usage={
                    "prompt_tokens": response.prompt_tokens,
                    "completion_tokens": response.completion_tokens,
                },
            )
        except Exception as exc:
            logger.exception("L2 screening failed for candidate %s", candidate.expect_id)
            return EvaluationResult(
                expect_id=candidate.expect_id,
                job_id=job_id,
                stage=EvaluationStage.L2,
                passed=False,
                score=0.0,
                tier=Tier.C,
                model=model_name,
                reject_reason=f"llm_error: {exc}",
                reasoning=f"L2 LLM 评估异常: {exc}",
            )

    async def evaluate_batch(self, candidates: list[CandidateRecord]) -> list[EvaluationResult]:
        """Evaluate a batch of candidates concurrently while isolating individual failures."""
        if not candidates:
            return []
        tasks = [self.evaluate_one(candidate) for candidate in candidates]
        return list(await asyncio.gather(*tasks))
