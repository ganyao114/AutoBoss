"""Comprehensive unit tests for the AutoBoss AI Screening Funnel (L1/L2/L3 + PII + LLM)."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from autoboss.config import (
    AppSettings,
    FilterL1Config,
    JobConfig,
    LLMSettings,
    PrivacySettings,
    ProfileConfig,
    ScoringRubricConfig,
)
from autoboss.models import (
    CandidateRecord,
    Education,
    EvaluationStage,
    Tier,
    WorkExperience,
)
from autoboss.screener import (
    EDUCATION_RANK,
    L1RuleScreener,
    L2TextScreener,
    L3DeepReviewer,
    LLMClientError,
    LLMResponse,
    MockLLMClient,
    OpenAICompatLLMClient,
    build_candidate_llm_payload,
    create_llm_client,
    education_rank,
    extract_json_object,
    mask_name,
    mask_text_pii,
    tier_from_score,
)
from autoboss.screener.pii import redact_name_in_text


def _make_profile(**filter_overrides: Any) -> ProfileConfig:
    filter_kwargs: dict[str, Any] = {
        "max_expected_salary_k": 50.0,
        "min_expected_salary_k": 15.0,
        "min_years": 2.0,
        "max_years": 15.0,
        "max_age": 42,
        "min_education": "本科",
        "exclude_active_status": ["半年前活跃", "1年前活跃"],
        "exclude_already_contacted": True,
        "exclude_companies_contains": ["竞对科技"],
        "required_any_keywords": ["Python", "TypeScript", "Agent"],
    }
    filter_kwargs.update(filter_overrides)
    return ProfileConfig(
        job=JobConfig(
            id="job-ai-agent-01",
            title="高级 AI Agent 工程师",
            city="上海",
            salary_range_k=(25.0, 45.0),
            experience_years=(3.0, 10.0),
            education_min="本科",
            jd_summary=(
                "负责企业级 AI Agent 编排框架与工作流引擎研发，"
                "熟悉 Python、MCP 与生产环境落地。"
            ),
        ),
        filter_l1=FilterL1Config(**filter_kwargs),
        scoring_rubric=ScoringRubricConfig(
            must_have=[
                "具备真实生产环境 LLM/Agent 项目落地经验",
                "扎实的 Python 或 TypeScript 后端工程能力",
            ],
            nice_to_have=[
                "熟悉 MCP 协议、Browser Automation 或工作流编排",
                "有高并发架构或开源项目贡献经历",
            ],
            red_flags=[
                "简历仅有培训班或套壳项目经历",
                "频繁跳槽且无合理解释",
            ],
            l2_pass_threshold=72.0,
            l3_top_k=10,
        ),
    )


def _make_candidate(**overrides: Any) -> CandidateRecord:
    base: dict[str, Any] = {
        "expect_id": "exp_10001",
        "job_id": "job-ai-agent-01",
        "name": "张伟",
        "age": 30,
        "years_experience": 5.0,
        "education": "本科",
        "school": "上海交通大学",
        "city": "上海",
        "expected_position": "高级 AI Agent 工程师",
        "salary_text": "30-45K",
        "salary_k_min": 30.0,
        "salary_k_max": 45.0,
        "active_status": "刚刚活跃",
        "already_contacted": False,
        "skills": ["Python", "LangGraph", "MCP", "FastAPI", "RAG"],
        "summary_text": (
            "5年 Python 后端与生产级 LLM/Agent 编排系统架构落地经验，"
            "主导企业级 MCP 工具平台上线。"
        ),
        "work_experiences": [
            WorkExperience(
                company="星辰智能科技",
                title="资深 AI 工程架构师",
                start_date="2022-03",
                end_date="至今",
                description="主导生产环境多 Agent 工作流引擎，支持高并发调用与 MCP 协议集成。",
            )
        ],
        "educations": [
            Education(school="上海交通大学", major="计算机科学", degree="本科")
        ],
    }
    base.update(overrides)
    return CandidateRecord(**base)


# ---------------------------------------------------------------------------
# 1. PII Masking Tests
# ---------------------------------------------------------------------------


class TestPIIMasking:
    def test_mask_name_chinese_and_empty(self) -> None:
        assert mask_name("张伟", "exp_123456789") == "张**"
        assert mask_name("  王小明 ", "exp_123") == "王**"
        assert mask_name("", "exp_9876543210") == "Candidate_exp_9876"
        assert mask_name("   ", "abc") == "Candidate_abc"

    def test_mask_text_pii_all_patterns(self) -> None:
        raw = (
            "联系方式：手机 13812345678，备用 +86 139-8765-4321，"
            "邮箱 zhang.wei_01@example.com，邮箱zhang@example.com联系，"
            "微信：dev_agent88，微信号：wx_zh_001，WeChat: wx_hero99，"
            "WeChat ID: alice_wx88，WX号: boss_wx99，wx: quick_id01，"
            "QQ: 123456789，QQ号：987654321，"
            "身份证 11010119900101123X，备用证号 310105199505051234。"
        )
        masked = mask_text_pii(raw)

        assert "13812345678" not in masked
        assert "139-8765-4321" not in masked
        assert "zhang.wei_01@example.com" not in masked
        assert "zhang@example.com" not in masked
        assert "dev_agent88" not in masked
        assert "wx_zh_001" not in masked
        assert "wx_hero99" not in masked
        assert "alice_wx88" not in masked
        assert "boss_wx99" not in masked
        assert "quick_id01" not in masked
        assert "123456789" not in masked
        assert "987654321" not in masked
        assert "11010119900101123X" not in masked
        assert "310105199505051234" not in masked

        assert "[PHONE_REDACTED]" in masked
        assert "邮箱[EMAIL_REDACTED]联系" in masked
        assert "[WECHAT_REDACTED]" in masked
        assert "[QQ_REDACTED]" in masked
        assert "[ID_REDACTED]" in masked

    def test_redact_name_in_text(self) -> None:
        assert redact_name_in_text("我是张伟，张伟主导了核心架构。", "张伟") == (
            "我是[NAME_REDACTED]，[NAME_REDACTED]主导了核心架构。"
        )
        assert (
            redact_name_in_text("Contact ALEX CHEN or alex chen about Linux.", "Alex Chen")
            == "Contact [NAME_REDACTED] or [NAME_REDACTED] about Linux."
        )
        # Single-character names should not be redacted to avoid corrupting prose
        assert redact_name_in_text("张先生负责核心开发", "张") == "张先生负责核心开发"
        # Short ASCII names respect ASCII word boundaries
        assert redact_name_in_text("Li built Linux services", "Li") == (
            "[NAME_REDACTED] built Linux services"
        )

    def test_build_candidate_llm_payload_masked_and_detail(self) -> None:
        candidate = _make_candidate(
            name="张伟",
            school="张伟校友录-上海交通大学",
            city="上海(张伟)",
            expected_position="张伟-高级 AI Agent 工程师",
            skills=["Python", "张伟自研框架"],
            summary_text="我是张伟，联系我 13800138000 或邮箱zhang@example.com联系 微信:my_wx_id01",
            detail_text=(
                "张伟完整简历详情，身份证 110101199202021234，"
                "QQ号：88776655，核心主导生产 Agent 平台。"
            ),
            work_experiences=[
                WorkExperience(
                    company="张伟工作室",
                    title="张伟-首席架构师",
                    description="张伟主导生产 Agent 平台，联系 WeChat ID: zw_wx99",
                )
            ],
            educations=[
                Education(school="上海交通大学(张伟)", major="计算机-张伟", degree="本科")
            ],
            raw_detail={
                "geekName": "张伟",
                "nickName": "张伟",
                "phoneNum": 13800138000,
                "avatar": "https://img.example.com/avatar.png",
                "projects": [{"name": "内部名", "summary": "邮箱 boss@test.com"}],
            },
        )

        masked_summary = build_candidate_llm_payload(candidate, include_detail=False, mask_pii=True)
        assert masked_summary["candidate_id"] == "exp_10001"
        assert "name" not in masked_summary
        assert masked_summary["name_masked"] == "张**"
        assert "张伟" not in json.dumps(masked_summary, ensure_ascii=False)
        assert "13800138000" not in masked_summary["summary_text"]
        assert "zhang@example.com" not in masked_summary["summary_text"]
        assert "my_wx_id01" not in masked_summary["summary_text"]
        assert "[NAME_REDACTED]" in masked_summary["summary_text"]
        assert "[NAME_REDACTED]" in masked_summary["work_experiences"][0]["description"]
        assert "[WECHAT_REDACTED]" in masked_summary["work_experiences"][0]["description"]
        assert "[NAME_REDACTED]" in masked_summary["school"]
        assert "[NAME_REDACTED]" in masked_summary["city"]
        assert "[NAME_REDACTED]" in masked_summary["expected_position"]
        assert "[NAME_REDACTED]" in masked_summary["educations"][0]["school"]
        assert "[NAME_REDACTED]" in masked_summary["skills"][1]
        assert "detail_text" not in masked_summary
        assert "raw_detail" not in masked_summary

        masked_detail = build_candidate_llm_payload(candidate, include_detail=True, mask_pii=True)
        assert "张伟" not in json.dumps(masked_detail, ensure_ascii=False)
        assert "110101199202021234" not in masked_detail["detail_text"]
        assert "88776655" not in masked_detail["detail_text"]
        assert "[ID_REDACTED]" in masked_detail["detail_text"]
        assert "[QQ_REDACTED]" in masked_detail["detail_text"]
        assert "[NAME_REDACTED]" in masked_detail["detail_text"]
        # raw_detail must be completely omitted when mask_pii=True
        assert "raw_detail" not in masked_detail

        unmasked = build_candidate_llm_payload(candidate, include_detail=True, mask_pii=False)
        assert unmasked["name"] == "张伟"
        assert "13800138000" in unmasked["summary_text"]
        assert "110101199202021234" in unmasked["detail_text"]
        assert "raw_detail" in unmasked
        assert unmasked["raw_detail"]["phoneNum"] == 13800138000


# ---------------------------------------------------------------------------
# 2. JSON Extraction & LLM Client Tests
# ---------------------------------------------------------------------------


class TestLLMClient:
    def test_extract_json_object_variants(self) -> None:
        assert extract_json_object('{"a": 1, "b": "ok"}') == {"a": 1, "b": "ok"}

        fenced = '这是结果：\n```json\n{"prelim_score": 88, "tier": "S"}\n```\n完成。'
        assert extract_json_object(fenced) == {"prelim_score": 88, "tier": "S"}

        mixed = (
            '分析如下（含干扰括号 {not json}）：'
            '最终输出 {"score": 76, "nested": {"msg": "a}b"}} 谢谢'
        )
        assert extract_json_object(mixed) == {"score": 76, "nested": {"msg": "a}b"}}

        with pytest.raises(ValueError):
            extract_json_object("no json here at all")

        with pytest.raises(ValueError):
            extract_json_object("[1, 2, 3]")

    async def test_openai_compat_vision_and_token_usage(self, tmp_path: Path) -> None:
        img_path = tmp_path / "resume_canvas.png"
        img = Image.new("RGB", (32, 32), color=(12, 120, 220))
        img.save(img_path, format="PNG")
        expected_b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")

        captured_request: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_request["url"] = str(request.url)
            captured_request["auth"] = request.headers.get("Authorization")
            captured_request["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o",
                    "choices": [
                        {
                            "message": {
                                "content": '```json\n{"final_score": 91, "tier": "S"}\n```'
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 345, "completion_tokens": 89},
                },
            )

        client = OpenAICompatLLMClient(
            base_url="https://api.example.com/v1/",
            api_key="sk-test-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            resp = await client.complete_json(
                system_prompt="sys",
                user_prompt="review candidate",
                model="gpt-4o",
                image_paths=[str(img_path), str(tmp_path / "missing.png")],
            )
        finally:
            await client.aclose()

        assert captured_request["url"] == "https://api.example.com/v1/chat/completions"
        assert captured_request["auth"] == "Bearer sk-test-key"
        user_msg = captured_request["body"]["messages"][1]["content"]
        assert isinstance(user_msg, list)
        assert user_msg[0] == {"type": "text", "text": "review candidate"}
        assert len(user_msg) == 2
        assert user_msg[1]["type"] == "image_url"
        assert user_msg[1]["image_url"]["url"] == f"data:image/png;base64,{expected_b64}"

        assert resp.parsed_json == {"final_score": 91, "tier": "S"}
        assert resp.prompt_tokens == 345
        assert resp.completion_tokens == 89
        assert resp.model == "gpt-4o"

    async def test_openai_compat_retries_429_5xx_and_timeout(self) -> None:
        attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(429, text="rate limited")
            if attempts == 2:
                raise httpx.ReadTimeout("simulated timeout", request=request)
            if attempts == 3:
                return httpx.Response(503, text="service unavailable")
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o-mini",
                    "choices": [{"message": {"content": '{"prelim_score": 80, "tier": "A"}'}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                },
            )

        client = OpenAICompatLLMClient(
            base_url="https://api.example.com/v1",
            api_key="sk-retry",
            max_retries=3,
            retry_base_delay=0.001,
            transport=httpx.MockTransport(handler),
        )
        try:
            resp = await client.complete_json(
                system_prompt="sys",
                user_prompt="usr",
                model="gpt-4o-mini",
            )
        finally:
            await client.aclose()

        assert attempts == 4
        assert resp.parsed_json == {"prelim_score": 80, "tier": "A"}

    async def test_openai_compat_non_retryable_400_raises_immediately(self) -> None:
        attempts = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(400, text="bad request")

        client = OpenAICompatLLMClient(
            base_url="https://api.example.com/v1",
            api_key="sk-bad",
            max_retries=3,
            retry_base_delay=0.001,
            transport=httpx.MockTransport(handler),
        )
        try:
            with pytest.raises(LLMClientError, match="HTTP 400"):
                await client.complete_json(
                    system_prompt="sys",
                    user_prompt="usr",
                    model="gpt-4o-mini",
                )
        finally:
            await client.aclose()

        assert attempts == 1

    async def test_mock_llm_client_l2_and_l3_scoring(self, tmp_path: Path) -> None:
        client = MockLLMClient()
        profile = _make_profile()
        settings = AppSettings(llm=LLMSettings(provider="mock"))
        l2 = L2TextScreener(profile, client, settings)

        strong = _make_candidate(expect_id="exp_strong")
        weak = _make_candidate(
            expect_id="exp_weak",
            years_experience=1.0,
            skills=["Excel"],
            summary_text="刚从培训班毕业，仅做过套壳纯demo聊天机器人，频繁跳槽。",
            work_experiences=[],
        )

        strong_res = await l2.evaluate_one(strong)
        weak_res = await l2.evaluate_one(weak)

        assert strong_res.passed is True
        assert strong_res.score > weak_res.score
        assert strong_res.tier in {Tier.S, Tier.A}
        assert strong_res.token_usage["prompt_tokens"] > 0
        assert strong_res.token_usage["completion_tokens"] > 0

        assert weak_res.passed is False
        assert weak_res.tier in {Tier.B, Tier.C}

        # Verify L3 output schema and deterministic token accounting with image
        img_path = tmp_path / "canvas.png"
        Image.new("RGB", (16, 16), color=(255, 255, 255)).save(img_path, format="PNG")
        strong.screenshot_paths = [str(img_path)]
        l3 = L3DeepReviewer(profile, client, settings)
        l3_res = await l3.evaluate_one(strong)
        assert l3_res.stage == EvaluationStage.L3
        assert l3_res.must_have_checks
        assert 2 <= len(l3_res.interview_questions) <= 3
        assert l3_res.greeting_draft
        assert l3_res.token_usage["prompt_tokens"] >= 256

    def test_create_llm_client_factory(self) -> None:
        mock_client = create_llm_client(LLMSettings(provider="mock"))
        assert isinstance(mock_client, MockLLMClient)

        explicit_mock = create_llm_client(
            LLMSettings(provider="openai_compat", api_key=""),
            use_mock=True,
        )
        assert isinstance(explicit_mock, MockLLMClient)

        with pytest.raises(ValueError, match="api_key"):
            create_llm_client(
                LLMSettings(
                    provider="openai_compat",
                    base_url="https://api.openai.com/v1",
                    api_key="",
                )
            )

        local_client = create_llm_client(
            LLMSettings(
                provider="openai_compat",
                base_url="http://127.0.0.1:11434/v1",
                api_key="",
            )
        )
        assert isinstance(local_client, OpenAICompatLLMClient)
        assert local_client._client._trust_env is False

        cloud_client = create_llm_client(
            LLMSettings(
                provider="openai_compat",
                base_url="https://api.openai.com/v1",
                api_key="sk-valid",
            )
        )
        assert isinstance(cloud_client, OpenAICompatLLMClient)
        assert cloud_client._client._trust_env is True


# ---------------------------------------------------------------------------
# 3. L1 Deterministic Rule Engine Tests
# ---------------------------------------------------------------------------


class TestL1RuleScreener:
    def test_education_rank_mapping(self) -> None:
        assert EDUCATION_RANK["初中"] == 1
        assert EDUCATION_RANK["高中"] == 2
        assert EDUCATION_RANK["大专"] == 3
        assert EDUCATION_RANK["本科"] == 4
        assert EDUCATION_RANK["硕士"] == 5
        assert EDUCATION_RANK["EMBA"] == 5
        assert EDUCATION_RANK["博士"] == 6
        assert education_rank("全日制本科") == 4
        assert education_rank("硕士研究生") == 5
        assert education_rank("EMBA") == 5
        assert education_rank("未知学历") is None

    def test_l1_pass(self) -> None:
        screener = L1RuleScreener(_make_profile())
        res = screener.evaluate(_make_candidate())
        assert res.stage == EvaluationStage.L1
        assert res.model == "l1_rules"
        assert res.passed is True
        assert res.score == 100.0
        assert res.reject_reason == ""

    def test_l1_reject_already_contacted(self) -> None:
        screener = L1RuleScreener(_make_profile())
        res = screener.evaluate(_make_candidate(already_contacted=True))
        assert res.passed is False
        assert "already_contacted" in res.reject_reason

    def test_l1_reject_active_status(self) -> None:
        screener = L1RuleScreener(_make_profile())
        res = screener.evaluate(_make_candidate(active_status="半年前活跃"))
        assert res.passed is False
        assert "excluded_active_status" in res.reject_reason

    def test_l1_salary_bounds(self) -> None:
        screener = L1RuleScreener(
            _make_profile(max_expected_salary_k=50.0, min_expected_salary_k=15.0)
        )

        # Min expected salary exceeds 50K -> reject
        too_high = screener.evaluate(_make_candidate(salary_k_min=55.0, salary_k_max=70.0))
        assert too_high.passed is False
        assert "salary_exceeded" in too_high.reject_reason

        # Min expected salary is 45K <= 50K even though max is 60K -> pass (negotiable overlap!)
        overlap_ok = screener.evaluate(_make_candidate(salary_k_min=45.0, salary_k_max=60.0))
        assert overlap_ok.passed is True

        # Only salary_k_max is set and exceeds 50K -> reject
        max_only_high = screener.evaluate(_make_candidate(salary_k_min=None, salary_k_max=55.0))
        assert max_only_high.passed is False
        assert "salary_exceeded" in max_only_high.reject_reason

        # salary_k_max below min_expected_salary_k -> reject
        too_low = screener.evaluate(_make_candidate(salary_k_min=10.0, salary_k_max=14.0))
        assert too_low.passed is False
        assert "salary_below_min" in too_low.reject_reason

    def test_l1_years_and_age(self) -> None:
        screener = L1RuleScreener(_make_profile(min_years=3.0, max_years=10.0, max_age=40))

        low_years = screener.evaluate(_make_candidate(years_experience=1.5))
        assert low_years.passed is False
        assert "experience_too_low" in low_years.reject_reason

        high_years = screener.evaluate(_make_candidate(years_experience=12.0))
        assert high_years.passed is False
        assert "experience_too_high" in high_years.reject_reason

        too_old = screener.evaluate(_make_candidate(age=45))
        assert too_old.passed is False
        assert "age_exceeded" in too_old.reject_reason

    def test_l1_education_check(self) -> None:
        screener = L1RuleScreener(_make_profile(min_education="本科"))

        rejected = screener.evaluate(
            _make_candidate(education="大专", educations=[Education(degree="大专")])
        )
        assert rejected.passed is False
        assert "education_below_min" in rejected.reject_reason

        # Upgraded via educations entry
        upgraded = screener.evaluate(
            _make_candidate(education="", educations=[Education(degree="硕士")])
        )
        assert upgraded.passed is True

    def test_l1_exclude_companies_and_required_keywords(self) -> None:
        screener = L1RuleScreener(
            _make_profile(
                exclude_companies_contains=["竞对科技", "BadCorp"],
                required_any_keywords=["LangGraph", "MCP"],
            )
        )

        # Excluded company in work_experiences
        bad_co = screener.evaluate(
            _make_candidate(
                work_experiences=[WorkExperience(company="上海竞对科技有限公司", title="工程师")]
            )
        )
        assert bad_co.passed is False
        assert "excluded_company:竞对科技" in bad_co.reject_reason

        # Excluded company in summary_text (case-insensitive)
        bad_summary = screener.evaluate(
            _make_candidate(summary_text="曾在 badcorp 担任后端架构师，熟悉 MCP")
        )
        assert bad_summary.passed is False
        assert "excluded_company:BadCorp" in bad_summary.reject_reason

        # Missing required keywords even if search query keyword_matched contains one
        missing_kw = screener.evaluate(
            _make_candidate(
                expected_position="Java 工程师",
                keyword_matched="LangGraph",
                skills=["Java", "Spring"],
                summary_text="专注电商订单系统开发",
                detail_text="负责订单与库存微服务开发",
                work_experiences=[WorkExperience(company="好公司", title="Java 开发")],
            )
        )
        assert missing_kw.passed is False
        assert "missing_required_keywords" in missing_kw.reject_reason

    def test_l1_collects_multiple_reasons_and_batch(self) -> None:
        screener = L1RuleScreener(_make_profile())
        bad = _make_candidate(
            expect_id="exp_multi_fail",
            already_contacted=True,
            age=50,
            salary_k_min=65.0,
            salary_k_max=80.0,
            education="大专",
            educations=[],
        )
        good = _make_candidate(expect_id="exp_good")
        results = screener.evaluate_batch([good, bad])

        assert [r.expect_id for r in results] == ["exp_good", "exp_multi_fail"]
        assert results[0].passed is True
        assert results[1].passed is False
        assert "already_contacted" in results[1].reject_reason
        assert "age_exceeded" in results[1].reject_reason
        assert "salary_exceeded" in results[1].reject_reason
        assert "education_below_min" in results[1].reject_reason


# ---------------------------------------------------------------------------
# 4. L2 Concurrency, Clamping & Error Isolation Tests
# ---------------------------------------------------------------------------


class TestL2TextScreener:
    async def test_l2_bounded_concurrency_and_error_isolation(self) -> None:
        in_flight = 0
        max_in_flight = 0

        class StubLLM:
            async def complete_json(
                self,
                *,
                system_prompt: str,
                user_prompt: str,
                model: str,
                image_paths: list[str] | None = None,
                temperature: float = 0.2,
            ) -> LLMResponse:
                nonlocal in_flight, max_in_flight
                del system_prompt, image_paths, temperature
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                try:
                    await asyncio.sleep(0.02)
                    if "exp_fail" in user_prompt:
                        raise RuntimeError("upstream timeout")
                    if "exp_clamp" in user_prompt:
                        payload = {
                            "candidate_id": "exp_clamp",
                            "prelim_score": 135,
                            "tier": "INVALID_TIER",
                            "match_highlights": ["超强匹配"],
                            "gaps_or_risks": [],
                            "need_deep_dive": True,
                            "reasoning": "分数需截断至100并回退评级为S",
                        }
                    else:
                        payload = {
                            "candidate_id": "exp_ok",
                            "prelim_score": 68,
                            "tier": "B",
                            "match_highlights": ["基础扎实"],
                            "gaps_or_risks": ["Agent 经验偏少"],
                            "need_deep_dive": False,
                            "reasoning": "低于72分阈值",
                        }
                    return LLMResponse(
                        content=json.dumps(payload, ensure_ascii=False),
                        parsed_json=payload,
                        model=model,
                        prompt_tokens=120,
                        completion_tokens=45,
                    )
                finally:
                    in_flight -= 1

            async def aclose(self) -> None:
                return None

        settings = AppSettings(
            llm=LLMSettings(provider="mock", l2_concurrency=2, model_l2="gpt-4o-mini"),
            privacy=PrivacySettings(mask_pii_before_llm=True),
        )
        screener = L2TextScreener(_make_profile(), StubLLM(), settings)
        candidates = [
            _make_candidate(expect_id="exp_clamp"),
            _make_candidate(expect_id="exp_fail"),
            _make_candidate(expect_id="exp_ok_1"),
            _make_candidate(expect_id="exp_ok_2"),
            _make_candidate(expect_id="exp_ok_3"),
        ]

        results = await screener.evaluate_batch(candidates)
        assert max_in_flight <= 2
        assert len(results) == 5

        by_id = {r.expect_id: r for r in results}
        assert by_id["exp_clamp"].passed is True
        assert by_id["exp_clamp"].score == 100.0
        assert by_id["exp_clamp"].tier == Tier.S

        assert by_id["exp_fail"].passed is False
        assert by_id["exp_fail"].score == 0.0
        assert by_id["exp_fail"].reject_reason.startswith("llm_error:")
        assert "upstream timeout" in by_id["exp_fail"].reject_reason

        assert by_id["exp_ok_1"].passed is False
        assert by_id["exp_ok_1"].score == 68.0
        assert by_id["exp_ok_1"].tier == Tier.B

    def test_tier_from_score_boundaries(self) -> None:
        assert tier_from_score(85.0) == Tier.S
        assert tier_from_score(84.9) == Tier.A
        assert tier_from_score(72.0) == Tier.A
        assert tier_from_score(71.9) == Tier.B
        assert tier_from_score(55.0) == Tier.B
        assert tier_from_score(54.9) == Tier.C


# ---------------------------------------------------------------------------
# 5. L3 Deep Multimodal Review Tests (with Pillow PNG)
# ---------------------------------------------------------------------------


class TestL3DeepReviewer:
    async def test_l3_deep_review_with_pillow_png_and_mock_transport(
        self, tmp_path: Path
    ) -> None:
        png_path = tmp_path / "candidate_canvas_1.png"
        image = Image.new("RGB", (64, 48), color=(30, 60, 90))
        image.save(png_path, format="PNG")
        expected_b64 = base64.b64encode(png_path.read_bytes()).decode("ascii")

        non_image_file = tmp_path / "notes.txt"
        non_image_file.write_text("not an image", encoding="utf-8")

        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured["body"] = body
            l3_json = {
                "candidate_id": "exp_top_1",
                "final_score": 89.5,
                "tier": "S",
                "must_have_checks": {
                    "具备真实生产环境 LLM/Agent 项目落地经验": (
                        "PASS - Canvas简历显示主导日均50万次调用的Agent平台"
                    ),
                    "扎实的 Python 或 TypeScript 后端工程能力": "PASS - 5年Python高并发架构经验",
                },
                "match_highlights": [
                    "主导企业级多 Agent 编排引擎落地",
                    "熟悉 MCP 协议并有开源贡献",
                ],
                "gaps_or_risks": [
                    "需确认对复杂评测体系的量化指标设计深度",
                ],
                "interview_questions": [
                    "请拆解你在多 Agent 编排中如何解决工具调用失败与状态恢复？",
                    "MCP Server 在高并发场景下的鉴权与限流是如何设计的？",
                    "如何评估 RAG/Agent 上线后的准确率回归？",
                ],
                "greeting_draft": (
                    "你好！看到你在多 Agent 编排框架和 MCP 协议落地方面经验非常扎实，"
                    "我们正在招高级 AI Agent 工程师，方便进一步交流吗？"
                ),
                "reasoning": "综合文本与Canvas截图核验，核心工程深度和匹配度均为S级。",
            }
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o",
                    "choices": [{"message": {"content": json.dumps(l3_json, ensure_ascii=False)}}],
                    "usage": {"prompt_tokens": 920, "completion_tokens": 240},
                },
            )

        llm_client = OpenAICompatLLMClient(
            base_url="https://api.example.com/v1",
            api_key="sk-vision",
            transport=httpx.MockTransport(handler),
        )
        settings = AppSettings(
            llm=LLMSettings(provider="openai_compat", api_key="sk-vision", model_l3="gpt-4o"),
            privacy=PrivacySettings(mask_pii_before_llm=True),
        )
        reviewer = L3DeepReviewer(
            _make_profile(),
            llm_client,
            settings,
            allow_unmasked_screenshots=True,
        )

        candidate = _make_candidate(
            expect_id="exp_top_1",
            name="李明",
            detail_text=(
                "详细经历：李明负责公司核心 Agent 引擎，"
                "手机 13900139000，邮箱liming@ai.cn联系。"
            ),
            screenshot_paths=[
                str(png_path),
                str(tmp_path / "does_not_exist.png"),
                str(non_image_file),
            ],
        )

        try:
            result = await reviewer.evaluate_one(candidate)
        finally:
            await llm_client.aclose()

        # Verify multimodal request payload filtered to only the valid PNG and masked PII
        user_content = captured["body"]["messages"][1]["content"]
        assert isinstance(user_content, list)
        assert len(user_content) == 2
        text_part = user_content[0]["text"]
        assert "李明" not in text_part
        assert "13900139000" not in text_part
        assert "liming@ai.cn" not in text_part
        assert "[NAME_REDACTED]" in text_part
        assert "[PHONE_REDACTED]" in text_part
        assert "[EMAIL_REDACTED]" in text_part
        assert user_content[1]["image_url"]["url"] == f"data:image/png;base64,{expected_b64}"

        # Verify parsed L3 EvaluationResult
        assert result.stage == EvaluationStage.L3
        assert result.passed is True
        assert result.score == 89.5
        assert result.tier == Tier.S
        assert result.model == "gpt-4o"
        assert len(result.must_have_checks) == 2
        assert len(result.match_highlights) == 2
        assert len(result.gaps_or_risks) == 1
        assert len(result.interview_questions) == 3
        assert "Agent" in result.greeting_draft
        assert result.token_usage == {"prompt_tokens": 920, "completion_tokens": 240}

    async def test_l3_privacy_withholds_screenshots_for_cloud_and_allows_local_or_unmasked(
        self, tmp_path: Path
    ) -> None:
        png_path = tmp_path / "canvas_private.png"
        Image.new("RGB", (32, 32), color=(40, 80, 120)).save(png_path, format="PNG")
        candidate = _make_candidate(
            expect_id="exp_priv_1",
            name="李明",
            detail_text="李明主导了生产级多 Agent 编排系统。",
            screenshot_paths=[str(png_path)],
        )

        def make_handler(captured_bodies: list[dict[str, Any]]) -> Any:
            def handler(request: httpx.Request) -> httpx.Response:
                captured_bodies.append(json.loads(request.content.decode("utf-8")))
                payload = {
                    "candidate_id": "exp_priv_1",
                    "final_score": 85.0,
                    "tier": "S",
                    "must_have_checks": {"Python": "PASS - 熟悉 Python"},
                    "match_highlights": ["架构扎实"],
                    "gaps_or_risks": ["常规核实点"],
                    "interview_questions": ["问题1", "问题2"],
                    "greeting_draft": "你好！",
                    "reasoning": "良好",
                }
                return httpx.Response(
                    200,
                    json={
                        "model": "gpt-4o",
                        "choices": [
                            {"message": {"content": json.dumps(payload, ensure_ascii=False)}}
                        ],
                        "usage": {"prompt_tokens": 300, "completion_tokens": 90},
                    },
                )

            return handler

        # 1. External cloud LLM + mask_pii_before_llm=True (allow_unmasked_screenshots=False)
        #    => screenshots MUST be withheld and a privacy note appended to gaps_or_risks.
        cloud_bodies: list[dict[str, Any]] = []
        cloud_client = OpenAICompatLLMClient(
            base_url="https://api.example.com/v1",
            api_key="sk-cloud",
            transport=httpx.MockTransport(make_handler(cloud_bodies)),
        )
        cloud_settings = AppSettings(
            llm=LLMSettings(
                provider="openai_compat",
                base_url="https://api.example.com/v1",
                api_key="sk-cloud",
                model_l3="gpt-4o",
            ),
            privacy=PrivacySettings(mask_pii_before_llm=True),
        )
        cloud_reviewer = L3DeepReviewer(_make_profile(), cloud_client, cloud_settings)
        try:
            blocked_res = await cloud_reviewer.evaluate_one(candidate)
            # Explicit method-level opt-in sends screenshots
            opt_in_res = await cloud_reviewer.evaluate_one(
                candidate, allow_unmasked_screenshots=True
            )
        finally:
            await cloud_client.aclose()

        assert isinstance(cloud_bodies[0]["messages"][1]["content"], str)
        assert "原始简历截图" in " ".join(blocked_res.gaps_or_risks)
        assert any("mask_pii_before_llm=true" in g for g in blocked_res.gaps_or_risks)

        assert isinstance(cloud_bodies[1]["messages"][1]["content"], list)
        assert len(cloud_bodies[1]["messages"][1]["content"]) == 2
        assert not any("mask_pii_before_llm=true" in g for g in opt_in_res.gaps_or_risks)

        # 2. Local LLM endpoint (127.0.0.1) + mask_pii_before_llm=True => screenshots ARE sent.
        local_bodies: list[dict[str, Any]] = []
        local_client = OpenAICompatLLMClient(
            base_url="http://127.0.0.1:11434/v1",
            api_key="",
            transport=httpx.MockTransport(make_handler(local_bodies)),
        )
        local_settings = AppSettings(
            llm=LLMSettings(
                provider="ollama",
                base_url="http://127.0.0.1:11434/v1",
                api_key="",
                model_l3="qwen2.5vl",
            ),
            privacy=PrivacySettings(mask_pii_before_llm=True),
        )
        local_reviewer = L3DeepReviewer(_make_profile(), local_client, local_settings)
        try:
            local_res = await local_reviewer.evaluate_one(candidate)
        finally:
            await local_client.aclose()

        assert isinstance(local_bodies[0]["messages"][1]["content"], list)
        assert len(local_bodies[0]["messages"][1]["content"]) == 2
        assert not any("mask_pii_before_llm=true" in g for g in local_res.gaps_or_risks)

        # 3. External cloud LLM + mask_pii_before_llm=False => screenshots ARE sent.
        unmasked_bodies: list[dict[str, Any]] = []
        unmasked_client = OpenAICompatLLMClient(
            base_url="https://api.example.com/v1",
            api_key="sk-cloud",
            transport=httpx.MockTransport(make_handler(unmasked_bodies)),
        )
        unmasked_settings = AppSettings(
            llm=LLMSettings(
                provider="openai_compat",
                base_url="https://api.example.com/v1",
                api_key="sk-cloud",
                model_l3="gpt-4o",
            ),
            privacy=PrivacySettings(mask_pii_before_llm=False),
        )
        unmasked_reviewer = L3DeepReviewer(_make_profile(), unmasked_client, unmasked_settings)
        try:
            unmasked_res = await unmasked_reviewer.evaluate_one(candidate)
        finally:
            await unmasked_client.aclose()

        assert isinstance(unmasked_bodies[0]["messages"][1]["content"], list)
        assert len(unmasked_bodies[0]["messages"][1]["content"]) == 2
        assert not any("mask_pii_before_llm=true" in g for g in unmasked_res.gaps_or_risks)

        # 4. MockLLMClient + mask_pii_before_llm=True => screenshots ARE sent.
        mock_reviewer = L3DeepReviewer(_make_profile(), MockLLMClient(), cloud_settings)
        mock_res = await mock_reviewer.evaluate_one(candidate)
        assert any("截图" in h for h in mock_res.match_highlights)
        assert not any("mask_pii_before_llm=true" in g for g in mock_res.gaps_or_risks)

    async def test_l3_batch_error_isolation(self) -> None:
        class FlakyL3LLM:
            async def complete_json(
                self,
                *,
                system_prompt: str,
                user_prompt: str,
                model: str,
                image_paths: list[str] | None = None,
                temperature: float = 0.2,
            ) -> LLMResponse:
                del system_prompt, image_paths, temperature
                if "exp_boom" in user_prompt:
                    raise LLMClientError("vision model unavailable")
                payload = {
                    "candidate_id": "exp_good",
                    "final_score": 82,
                    "tier": "A",
                    "must_have_checks": {"Python": "PASS"},
                    "match_highlights": ["架构扎实"],
                    "gaps_or_risks": ["MCP 深度待确认"],
                    "interview_questions": ["问题1", "问题2"],
                    "greeting_draft": "你好，欢迎交流！",
                    "reasoning": "匹配良好",
                }
                return LLMResponse(
                    content=json.dumps(payload, ensure_ascii=False),
                    parsed_json=payload,
                    model=model,
                    prompt_tokens=200,
                    completion_tokens=80,
                )

            async def aclose(self) -> None:
                return None

        settings = AppSettings(llm=LLMSettings(provider="mock", model_l3="gpt-4o"))
        reviewer = L3DeepReviewer(_make_profile(), FlakyL3LLM(), settings)
        results = await reviewer.evaluate_batch(
            [_make_candidate(expect_id="exp_good"), _make_candidate(expect_id="exp_boom")]
        )
        assert len(results) == 2
        assert results[0].passed is True
        assert results[0].stage == EvaluationStage.L3
        assert results[1].passed is False
        assert results[1].stage == EvaluationStage.L3
        assert results[1].reject_reason.startswith("llm_error:")
