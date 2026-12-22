"""Unit tests for the AutoBoss reporting and notification layer."""

from __future__ import annotations

import csv
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from autoboss.config import JobConfig, NotifierSettings, ProfileConfig
from autoboss.models import (
    CandidateDetailBundle,
    CandidateRecord,
    CandidateState,
    EvaluationResult,
    EvaluationStage,
    RunRecord,
    RunStats,
    Tier,
)
from autoboss.reporter import (
    CSV_COLUMNS,
    build_webhook_payload,
    export_candidates_csv,
    render_markdown_report,
    send_webhook_notification,
    write_markdown_report,
)
from autoboss.reporter.markdown_report import _is_check_passed


def _sample_profile() -> ProfileConfig:
    return ProfileConfig(
        job=JobConfig(
            id="senior-ai-agent-2026",
            title="高级 AI Agent 工程师",
            city="上海",
            salary_range_k=(25.0, 45.0),
            experience_years=(3.0, 10.0),
            education_min="本科",
            jd_summary="负责企业级 Agent 编排引擎与 MCP 平台研发。",
        )
    )


def _sample_bundles() -> list[CandidateDetailBundle]:
    ts = datetime(2026, 4, 1, 10, 30, 0, tzinfo=UTC)

    # Candidate 1: L3 reviewed (S tier)
    c1 = CandidateRecord(
        expect_id="exp_001",
        job_id="senior-ai-agent-2026",
        name="张伟",
        name_masked="张先生",
        years_experience=6.0,
        education="硕士",
        school="上海交通大学",
        city="上海",
        salary_text="35-42K",
        salary_k_min=35.0,
        salary_k_max=42.0,
        active_status="刚刚活跃",
        keyword_matched="AI Agent",
        skills=["Python", "LangGraph", "MCP"],
        share_url="https://zpurl.cn/abc123",
        state=CandidateState.L3_REVIEWED,
        first_seen_at=ts,
        updated_at=ts,
    )
    c1_l1 = EvaluationResult(
        expect_id="exp_001",
        job_id="senior-ai-agent-2026",
        stage=EvaluationStage.L1,
        passed=True,
        score=100.0,
    )
    c1_l2 = EvaluationResult(
        expect_id="exp_001",
        job_id="senior-ai-agent-2026",
        stage=EvaluationStage.L2,
        passed=True,
        score=86.0,
        tier=Tier.A,
        model="gpt-4o-mini",
        match_highlights=["6年后端与Agent经验"],
        gaps_or_risks=["需核实生产规模"],
        reasoning="初筛匹配度高。",
    )
    c1_l3 = EvaluationResult(
        expect_id="exp_001",
        job_id="senior-ai-agent-2026",
        stage=EvaluationStage.L3,
        passed=True,
        score=94.5,
        tier=Tier.S,
        model="gpt-4o",
        match_highlights=[
            "主导生产级多 Agent 编排平台落地",
            "深入使用 MCP 与工具调用评测体系",
        ],
        gaps_or_risks=["近一年跨部门转岗，需确认稳定性"],
        must_have_checks={
            "生产级 LLM/Agent 项目经验": "满足，负责日均10万次调用编排平台",
            "Python 后端工程能力": "通过，6年高并发服务经验",
            "开源社区贡献": "未满足，简历未体现",
        },
        interview_questions=[
            "请拆解多 Agent 编排中的失败重试与状态持久化设计？",
            "如何量化评估 RAG 与 Tool Calling 的线上准确率？",
        ],
        greeting_draft=(
            "张先生您好，看到您在企业级 Agent 编排与 MCP 落地方面的实战经验非常契合。\n"
            "期待与您进一步交流我们的核心架构岗位！"
        ),
        reasoning="综合技术深度与业务落地能力极强，强烈建议优先邀约。",
    )

    # Candidate 2: L2 shortlisted only (A tier)
    c2 = CandidateRecord(
        expect_id="exp_002",
        job_id="senior-ai-agent-2026",
        name="李娜",
        name_masked="李女士",
        years_experience=4.5,
        education="本科",
        school="浙江大学",
        city="上海",
        salary_text="28-35K",
        active_status="今日活跃",
        keyword_matched="LLM 应用开发",
        skills=["Python", "FastAPI", "RAG"],
        share_url="https://zpurl.cn/def456",
        state=CandidateState.L2_SHORTLISTED,
        first_seen_at=ts,
        updated_at=ts,
    )
    c2_l1 = EvaluationResult(
        expect_id="exp_002",
        job_id="senior-ai-agent-2026",
        stage=EvaluationStage.L1,
        passed=True,
        score=100.0,
    )
    c2_l2 = EvaluationResult(
        expect_id="exp_002",
        job_id="senior-ai-agent-2026",
        stage=EvaluationStage.L2,
        passed=True,
        score=81.0,
        tier=Tier.A,
        model="gpt-4o-mini",
        match_highlights=["扎实的 FastAPI 与 RAG 工程经验"],
        gaps_or_risks=["缺少复杂多 Agent 编排案例"],
        reasoning="工程基础扎实，值得进一步核验。",
    )

    # Candidate 3: L1 rejected
    c3 = CandidateRecord(
        expect_id="exp_003",
        job_id="senior-ai-agent-2026",
        name="王强",
        name_masked="王先生",
        years_experience=1.0,
        education="大专",
        school="某职业技术学院",
        city="上海",
        salary_text="55-65K",
        active_status="半年前活跃",
        keyword_matched="大模型",
        skills=["Python"],
        state=CandidateState.L1_REJECTED,
        first_seen_at=ts,
        updated_at=ts,
    )
    c3_l1 = EvaluationResult(
        expect_id="exp_003",
        job_id="senior-ai-agent-2026",
        stage=EvaluationStage.L1,
        passed=False,
        score=0.0,
        reject_reason="salary_exceeded: 65K > 50K",
    )

    # Return intentionally unsorted to verify descending sort by best_score
    return [
        CandidateDetailBundle(candidate=c3, l1=c3_l1),
        CandidateDetailBundle(candidate=c2, l1=c2_l1, l2=c2_l2),
        CandidateDetailBundle(candidate=c1, l1=c1_l1, l2=c1_l2, l3=c1_l3),
    ]


def _sample_run(*, circuit_broken: bool = False, reason: str = "") -> RunRecord:
    started = datetime(2026, 4, 1, 10, 0, 0, tzinfo=UTC)
    ended = started + timedelta(minutes=8, seconds=15)
    return RunRecord(
        run_id="run_20260401_1000",
        job_id="senior-ai-agent-2026",
        mode="full",
        started_at=started,
        ended_at=ended,
        status="CIRCUIT_BROKEN" if circuit_broken else "COMPLETED",
        stats=RunStats(
            scanned=120,
            new_candidates=90,
            duplicates_skipped=30,
            l1_passed=50,
            l1_rejected=40,
            l2_shortlisted=12,
            l2_low=38,
            l3_reviewed=5,
            errors=1,
            prompt_tokens=45000,
            completion_tokens=12300,
            circuit_broken=circuit_broken,
            circuit_break_reason=reason,
        ),
    )


def test_render_markdown_report_full_bundles() -> None:
    profile = _sample_profile()
    bundles = _sample_bundles()
    run = _sample_run(circuit_broken=False)

    md = render_markdown_report(profile, bundles, run, top_detail_limit=20)

    # Header checks
    assert "高级 AI Agent 工程师" in md
    assert "`senior-ai-agent-2026`" in md
    assert "上海" in md
    assert "25K - 45K" in md
    assert "生成时间" in md

    # Funnel & token summary checks
    assert "run_20260401_1000" in md
    assert "| 扫描候选人总数 | 120 |" in md
    assert "| 新增入库候选人 | 90 |" in md
    assert "| 冷却期去重跳过 | 30 |" in md
    assert "| L1 规则过滤通过 | 50 |" in md
    assert "| L1 规则过滤淘汰 | 40 |" in md
    assert "| L2 初筛入围（Shortlisted） | 12 |" in md
    assert "| L2 初筛未达标（Low） | 38 |" in md
    assert "| L3 深度精评完成 | 5 |" in md
    assert "| Prompt Tokens | 45,000 |" in md
    assert "| Completion Tokens | 12,300 |" in md
    assert "| 合计 Tokens | 57,300 |" in md
    assert "风控熔断警告" not in md

    # Tier distribution (1 S, 1 A, 0 B, 0 C, 1 unrated, 3 total)
    assert "| 1 | 1 | 0 | 0 | 1 | 3 |" in md

    # Ordering by best_score descending: exp_001 (94.5) -> exp_002 (81.0) -> exp_003 (0.0)
    pos_1 = md.index("### #1 张先生 (exp_001)")
    pos_2 = md.index("### #2 李女士 (exp_002)")
    pos_3 = md.index("### #3 王先生 (exp_003)")
    assert pos_1 < pos_2 < pos_3

    # L3 card details: checklist, highlights, risks, interview questions, blockquote greeting
    assert "- [x] **生产级 LLM/Agent 项目经验**：满足，负责日均10万次调用编排平台" in md
    assert "- [x] **Python 后端工程能力**：通过，6年高并发服务经验" in md
    assert "- [ ] **开源社区贡献**：未满足，简历未体现" in md
    assert "- 主导生产级多 Agent 编排平台落地" in md
    assert "- 近一年跨部门转岗，需确认稳定性" in md
    assert "1. 请拆解多 Agent 编排中的失败重试与状态持久化设计？" in md
    assert "2. 如何量化评估 RAG 与 Tool Calling 的线上准确率？" in md
    assert "> 张先生您好，看到您在企业级 Agent 编排与 MCP 落地方面的实战经验非常契合。" in md
    assert "> 期待与您进一步交流我们的核心架构岗位！" in md
    assert "**L3 深度评语**：综合技术深度与业务落地能力极强，强烈建议优先邀约。" in md
    assert "**L2 初筛评语**：初筛匹配度高。" in md

    # L1 rejection reason present
    assert "**L1 淘汰原因**：`salary_exceeded: 65K > 50K`" in md

    # Share link in table
    assert "[查看简历](https://zpurl.cn/abc123)" in md


def test_is_check_passed_word_boundaries_and_cjk_negatives() -> None:
    assert _is_check_passed("PASS - 熟悉 Node.js") is True
    assert _is_check_passed("不是核心研发") is False
    assert _is_check_passed("不符合岗位要求") is False
    assert _is_check_passed("未满足硬性条件") is False
    assert _is_check_passed("不满足年限要求") is False
    assert _is_check_passed("缺失生产部署经验") is False
    assert _is_check_passed("缺乏高并发架构实践") is False
    assert _is_check_passed("无相关经验") is False
    assert _is_check_passed("NO - 缺少项目经历") is False
    assert _is_check_passed("FAIL - 简历未体现") is False
    assert _is_check_passed("YES - 具备扎实工程能力") is True
    assert _is_check_passed("PASSED - 精通 TypeScript/Node.js") is True
    assert _is_check_passed("PARTIAL - 需面试进一步核实") is False
    assert _is_check_passed("") is False


def test_render_markdown_report_must_have_check_node_js_and_negative_cjk() -> None:
    profile = _sample_profile()
    cand = CandidateRecord(
        expect_id="exp_check",
        job_id=profile.job.id,
        name_masked="陈先生",
        state=CandidateState.L3_REVIEWED,
    )
    l3 = EvaluationResult(
        expect_id="exp_check",
        job_id=profile.job.id,
        stage=EvaluationStage.L3,
        passed=True,
        score=88.0,
        tier=Tier.S,
        must_have_checks={
            "Node.js 工程能力": "PASS - 熟悉 Node.js",
            "核心研发角色": "不是核心研发",
        },
    )
    md = render_markdown_report(profile, [CandidateDetailBundle(candidate=cand, l3=l3)])
    assert "- [x] **Node.js 工程能力**：PASS - 熟悉 Node.js" in md
    assert "- [ ] **核心研发角色**：不是核心研发" in md


def test_render_markdown_report_respects_top_detail_limit() -> None:
    profile = _sample_profile()
    bundles = _sample_bundles()

    md = render_markdown_report(profile, bundles, run=None, top_detail_limit=1)

    # All 3 appear in comparison table
    assert "exp_001" in md
    assert "exp_002" in md
    assert "exp_003" in md
    # Only top 1 gets a detailed card
    assert "### #1 张先生 (exp_001)" in md
    assert "### #2 李女士 (exp_002)" not in md
    assert "### #3 王先生 (exp_003)" not in md


def test_render_markdown_report_escapes_pipes_and_newlines_in_table() -> None:
    profile = _sample_profile()
    tricky_candidate = CandidateRecord(
        expect_id="exp_pipe",
        job_id=profile.job.id,
        name_masked="赵|先生\n备注",
        salary_text="30K|面议\r\n可谈",
        years_experience=5.0,
        education="本科|双一流",
        active_status="刚刚活跃\n在线",
        share_url="https://zpurl.cn/a|b",
        state=CandidateState.L2_SHORTLISTED,
    )
    tricky_l2 = EvaluationResult(
        expect_id="exp_pipe",
        job_id=profile.job.id,
        stage=EvaluationStage.L2,
        passed=True,
        score=88.0,
        tier=Tier.A,
        match_highlights=["精通 Python | Go\n有大型 Agent 经验"],
    )
    md = render_markdown_report(
        profile,
        [CandidateDetailBundle(candidate=tricky_candidate, l2=tricky_l2)],
    )

    # Find the comparison table row for exp_pipe
    table_rows = [line for line in md.splitlines() if line.startswith("| 1 |")]
    assert len(table_rows) == 1
    row = table_rows[0]

    # Must stay a single line with escaped pipes and no raw newlines
    assert "\n" not in row
    assert r"赵\|先生 备注" in row
    assert r"30K\|面议 可谈" in row
    assert r"精通 Python \| Go 有大型 Agent 经验" in row
    assert "https://zpurl.cn/a%7Cb" in row

    # Count unescaped pipes: 11 columns => 12 unescaped '|' characters
    unescaped_pipes = row.replace(r"\|", "").count("|")
    assert unescaped_pipes == 12


def test_render_markdown_report_circuit_breaker_banner() -> None:
    profile = _sample_profile()
    run = _sample_run(circuit_broken=True, reason="触发安全滑块验证 (code=37)")

    md = render_markdown_report(profile, [], run)

    assert "> [!WARNING]" in md
    assert "风控熔断警告" in md
    assert "触发安全滑块验证 (code=37)" in md


def test_render_markdown_report_empty_bundles() -> None:
    profile = _sample_profile()

    md = render_markdown_report(profile, [], run=None)

    assert "高级 AI Agent 工程师" in md
    assert "| 0 | 0 | 0 | 0 | 0 | 0 |" in md
    assert "暂无候选人记录" in md
    assert "暂无可展示的候选人详情" in md


def test_write_markdown_report_creates_dirs_and_writes_utf8(tmp_path: Path) -> None:
    profile = _sample_profile()
    bundles = _sample_bundles()
    output_file = tmp_path / "nested" / "reports" / "decision.md"

    written_path = write_markdown_report(output_file, profile, bundles, _sample_run())

    assert written_path == output_file
    assert output_file.exists()
    content = output_file.read_text(encoding="utf-8")
    assert "高级 AI Agent 工程师" in content
    assert "张先生 (exp_001)" in content


def test_export_candidates_csv_utf8_bom_and_columns(tmp_path: Path) -> None:
    bundles = _sample_bundles()
    output_file = tmp_path / "exports" / "candidates.csv"

    exported_path = export_candidates_csv(output_file, bundles)

    assert exported_path == output_file
    assert output_file.exists()

    # Verify UTF-8 BOM for Excel on Windows
    raw_bytes = output_file.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")

    # Parse using csv.DictReader with utf-8-sig
    with output_file.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == list(CSV_COLUMNS)
        rows = list(reader)

    assert len(rows) == 3

    # Row 0: exp_001 (highest score 94.5)
    r0 = rows[0]
    assert r0["expect_id"] == "exp_001"
    assert r0["name_masked"] == "张先生"
    assert r0["state"] == "L3_REVIEWED"
    assert r0["best_tier"] == "S"
    assert r0["best_score"] == "94.5"
    assert r0["l2_score"] == "86.0"
    assert r0["l3_score"] == "94.5"
    assert r0["salary_text"] == "35-42K"
    assert r0["years_experience"] == "6"
    assert r0["education"] == "硕士"
    assert r0["school"] == "上海交通大学"
    assert r0["city"] == "上海"
    assert r0["active_status"] == "刚刚活跃"
    assert r0["keyword_matched"] == "AI Agent"
    assert r0["skills"] == "Python; LangGraph; MCP"
    assert "主导生产级多 Agent 编排平台落地" in r0["match_highlights"]
    assert "近一年跨部门转岗" in r0["gaps_or_risks"]
    assert "状态持久化设计" in r0["interview_questions"]
    assert "张先生您好" in r0["greeting_draft"]
    assert r0["share_url"] == "https://zpurl.cn/abc123"
    assert r0["reject_reason"] == ""
    assert r0["updated_at"] == "2026-04-01T10:30:00+00:00"

    # Row 1: exp_002 (L2 only)
    r1 = rows[1]
    assert r1["expect_id"] == "exp_002"
    assert r1["best_tier"] == "A"
    assert r1["best_score"] == "81.0"
    assert r1["l2_score"] == "81.0"
    assert r1["l3_score"] == ""
    assert r1["years_experience"] == "4.5"
    assert r1["interview_questions"] == ""
    assert r1["greeting_draft"] == ""

    # Row 2: exp_003 (L1 rejected)
    r2 = rows[2]
    assert r2["expect_id"] == "exp_003"
    assert r2["state"] == "L1_REJECTED"
    assert r2["best_tier"] == ""
    assert r2["best_score"] == "0.0"
    assert r2["reject_reason"] == "salary_exceeded: 65K > 50K"


def test_export_candidates_csv_empty(tmp_path: Path) -> None:
    output_file = tmp_path / "empty.csv"
    export_candidates_csv(output_file, [])

    assert output_file.read_bytes().startswith(b"\xef\xbb\xbf")
    with output_file.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == list(CSV_COLUMNS)
        assert list(reader) == []


def test_build_webhook_payload_feishu() -> None:
    payload = build_webhook_payload(
        "feishu",
        "AutoBoss 筛选完成",
        ["扫描 120 人", "S级 2 人"],
    )
    assert payload["msg_type"] == "post"
    zh_cn = payload["content"]["post"]["zh_cn"]
    assert zh_cn["title"] == "AutoBoss 筛选完成"
    assert zh_cn["content"] == [
        [{"tag": "text", "text": "扫描 120 人"}],
        [{"tag": "text", "text": "S级 2 人"}],
    ]


def test_build_webhook_payload_wecom() -> None:
    payload = build_webhook_payload(
        "wecom",
        "AutoBoss 筛选完成",
        ["- 扫描 120 人", "- S级 2 人"],
    )
    assert payload["msgtype"] == "markdown"
    content = payload["markdown"]["content"]
    assert content.startswith("### AutoBoss 筛选完成\n")
    assert "- 扫描 120 人" in content
    assert "- S级 2 人" in content


def test_build_webhook_payload_generic() -> None:
    payload = build_webhook_payload(
        "generic",
        "AutoBoss 筛选完成",
        ["扫描 120 人", "S级 2 人"],
    )
    assert payload == {
        "title": "AutoBoss 筛选完成",
        "lines": ["扫描 120 人", "S级 2 人"],
        "text": "AutoBoss 筛选完成\n扫描 120 人\nS级 2 人",
    }


@pytest.mark.asyncio
async def test_send_webhook_notification_success() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["json"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"code": 0, "msg": "ok"})

    settings = NotifierSettings(
        webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test-token",
        webhook_type="feishu",
    )
    ok = await send_webhook_notification(
        settings,
        "AutoBoss 日报",
        ["L3 精评完成 5 人"],
        transport=httpx.MockTransport(handler),
    )

    assert ok is True
    assert captured["method"] == "POST"
    assert captured["url"] == settings.webhook_url
    assert captured["json"]["msg_type"] == "post"


@pytest.mark.asyncio
async def test_send_webhook_notification_server_error_returns_false() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal Server Error")

    settings = NotifierSettings(
        webhook_url="https://example.com/webhook",
        webhook_type="wecom",
    )
    ok = await send_webhook_notification(
        settings,
        "AutoBoss 告警",
        ["触发风控熔断"],
        transport=httpx.MockTransport(handler),
    )

    assert ok is False


@pytest.mark.asyncio
async def test_send_webhook_notification_network_exception_returns_false() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    settings = NotifierSettings(
        webhook_url="https://example.com/webhook",
        webhook_type="generic",
    )
    ok = await send_webhook_notification(
        settings,
        "AutoBoss 告警",
        ["网络测试"],
        transport=httpx.MockTransport(handler),
    )

    assert ok is False


@pytest.mark.asyncio
async def test_send_webhook_notification_empty_url_is_noop() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200)

    settings = NotifierSettings(webhook_url="", webhook_type="generic")
    ok = await send_webhook_notification(
        settings,
        "标题",
        ["内容"],
        transport=httpx.MockTransport(handler),
    )

    assert ok is False
    assert called is False
