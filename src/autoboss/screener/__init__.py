"""Three-stage AI resume screening funnel (L1 rules, L2 text LLM, L3 deep review)."""

from __future__ import annotations

from autoboss.screener.l1_rules import EDUCATION_RANK, L1RuleScreener, education_rank
from autoboss.screener.l2_text_llm import L2TextScreener, clamp_score, parse_tier, tier_from_score
from autoboss.screener.l3_deep_review import L3DeepReviewer
from autoboss.screener.llm_client import (
    LLMClient,
    LLMClientError,
    LLMResponse,
    MockLLMClient,
    OpenAICompatLLMClient,
    create_llm_client,
    extract_json_object,
)
from autoboss.screener.pii import build_candidate_llm_payload, mask_name, mask_text_pii

__all__ = [
    "EDUCATION_RANK",
    "L1RuleScreener",
    "L2TextScreener",
    "L3DeepReviewer",
    "LLMClient",
    "LLMClientError",
    "LLMResponse",
    "MockLLMClient",
    "OpenAICompatLLMClient",
    "build_candidate_llm_payload",
    "clamp_score",
    "create_llm_client",
    "education_rank",
    "extract_json_object",
    "mask_name",
    "mask_text_pii",
    "parse_tier",
    "tier_from_score",
]
