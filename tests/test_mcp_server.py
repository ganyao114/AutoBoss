"""Exercise the registered tools through FastMCP dispatch and structured responses."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

from autoboss import pipeline
from autoboss.cdp import CDPConnectionError
from autoboss.config import load_profile
from autoboss.mcp_server import mcp


async def test_registered_workflows(tmp_path, monkeypatch):
    expected = {
        "launch_browser",
        "check_environment",
        "clear_risk_lock",
        "configure_job",
        "collect_candidates",
        "fetch_candidate_detail",
        "save_evaluation",
        "list_inbound_candidates",
        "inspect_inbound_candidate",
        "pipeline_status",
        "run_screening",
        "list_candidates",
        "get_candidate_detail",
        "review_decision",
        "export_report",
        "greet_approved",
        "market_calibration",
    }
    assert {tool.name for tool in await mcp.list_tools()} == {"autoboss_" + s for s in expected}
    monkeypatch.setenv("AUTOBOSS_DB_PATH", str(tmp_path / "mcp.db"))
    monkeypatch.setattr(
        pipeline, "check_cdp_endpoint", AsyncMock(side_effect=CDPConnectionError("offline"))
    )
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        json.dumps(
            {
                "storage": {
                    "reports_dir": str(tmp_path / "reports"),
                    "screenshots_dir": str(tmp_path / "images"),
                }
            }
        ),
        encoding="utf-8",
    )
    profile = "config/profile.example.yaml"
    job_id = load_profile(profile).job.id

    async def call(name, **kwargs):
        result = await mcp.call_tool("autoboss_" + name, {"settings_path": str(settings), **kwargs})
        return result.structured_content

    check = await call("check_environment", profile_path=profile)
    assert not check["cdp"] and "api_key" not in check
    run = await call("run_screening", profile_path=profile, mode="demo", use_mock_llm=True)
    assert run["run"]["stats"]["scanned"] == 10
    status = await call("pipeline_status", job_id=job_id)
    assert status["total_candidates"] == 10
    listed = await call("list_candidates", job_id=job_id, states=["L3_REVIEWED"], limit=2)
    assert listed["count"] == 2
    first, second = [c["expect_id"] for c in listed["candidates"]]
    detail = await call("get_candidate_detail", job_id=job_id, expect_id=first)
    assert detail["candidate"]["expect_id"] == first and detail["l3"]["greeting_draft"]
    review = await call("review_decision", job_id=job_id, expect_ids=[first], decision="approve")
    assert review["updated"] == [first]
    paths = await call("export_report", profile_path=profile)
    assert len(paths) == 2 and all(Path(p).stat().st_size for p in paths.values())
    greetings = await call("greet_approved", profile_path=profile, expect_ids=[first, second])
    assert greetings["dry_run"] and greetings["count"] == 1
    assert greetings["results"][0]["expect_id"] == first
    market = await call(
        "market_calibration", keyword="Python", city="上海", profile_path=profile, demo=True
    )
    assert market["analysis"]["total_jobs"] == 12 and market["suggestions"]


async def test_candidate_privacy(tmp_path, monkeypatch):
    from autoboss.models import WorkExperience

    settings = tmp_path / "privacy.json"
    settings.write_text(
        json.dumps(
            {
                "privacy": {"mask_pii_before_llm": True},
                "storage": {"screenshots_dir": str(tmp_path / "screens")},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AUTOBOSS_DB_PATH", str(tmp_path / "privacy.db"))
    build = pipeline.build_demo_candidates
    sensitive = "李小明 13812345678 private@example.com"

    def candidates(*args, **kwargs):
        records = build(*args, **kwargs)
        for cand in records:
            cand.name = "李小明"
            cand.name_masked = "李**"
            cand.summary_text += " " + sensitive
            cand.detail_text += " " + sensitive
            cand.work_experiences.append(WorkExperience(description=sensitive))
        return records

    monkeypatch.setattr(pipeline, "build_demo_candidates", candidates)

    async def call(tool, **args):
        response = await mcp.call_tool("autoboss_" + tool, {"settings_path": str(settings), **args})
        data = response.structured_content
        text = json.dumps(data, ensure_ascii=False)
        assert "李**" in text and all(token not in text for token in sensitive.split())
        return data

    run = await call(
        "run_screening",
        profile_path="config/profile.example.yaml",
        mode="demo",
        use_mock_llm=True,
        export_reports=False,
    )
    assert "name" not in run["top_candidates"][0]["candidate"]
    job = run["run"]["job_id"]
    listed = await call("list_candidates", job_id=job)
    detail = await call(
        "get_candidate_detail", job_id=job, expect_id=listed["candidates"][0]["expect_id"]
    )
    assert "name" not in detail["candidate"]
    assert "[PHONE_REDACTED]" in detail["candidate"]["work_experiences"][-1]["description"]


async def test_agent_native_mcp_workflow(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("AUTOBOSS_WORKDIR", str(tmp_path))
    monkeypatch.setattr(
        pipeline, "check_cdp_endpoint", AsyncMock(side_effect=CDPConnectionError("offline"))
    )
    monkeypatch.setattr(
        pipeline, "launch_browser", lambda cfg, start_url=None: SimpleNamespace(pid=4321)
    )
    settings = tmp_path / "config" / "settings.yaml"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        json.dumps(
            {
                "storage": {
                    "db_path": "data/agent.db",
                    "reports_dir": "data/reports",
                    "screenshots_dir": "data/screens",
                }
            }
        ),
        encoding="utf-8",
    )

    async def call(name, **kwargs):
        result = await mcp.call_tool("autoboss_" + name, kwargs)
        return result.structured_content

    # 1. Agent launches login browser via MCP
    launched = await call("launch_browser")
    assert launched["launched"] is True and launched["pid"] == 4321

    # 2. Agent creates job profile from natural language (no manual YAML!)
    cfg = await call(
        "configure_job",
        job_id="mcp-ai-eng",
        title="AI Agent 工程师",
        city="上海",
        keywords=["AI Agent", "MCP"],
        salary_min_k=25,
        salary_max_k=45,
        must_have=["Python", "Agent"],
    )
    assert cfg["job_id"] == "mcp-ai-eng" and Path(cfg["profile_path"]).exists()

    # 3. Agent collects + L1 filters with ZERO external LLM API key
    collected = await call("collect_candidates", mode="demo")
    assert collected["l1_passed_count"] >= 4
    cand_id = collected["candidates"][0]["candidate"]["expect_id"]

    # 4. Agent saves its own L2/L3 evaluation directly into SQLite
    saved = await call(
        "save_evaluation",
        job_id="mcp-ai-eng",
        expect_id=cand_id,
        stage="L3",
        score=91.5,
        tier="S",
        passed=True,
        match_highlights=["强 Python + MCP 落地经验"],
        interview_questions=["请介绍你的多 Agent 容错架构"],
        greeting_draft="您好，看到您的 Agent 工程经验非常契合，方便聊聊吗？",
    )
    assert saved["candidate"]["state"] == "L3_REVIEWED"
    assert saved["l3"]["score"] == 91.5 and saved["l3"]["model"] == "mcp_agent"

    # 5. Agent fetches candidate detail (demo source returns stored bundle cleanly)
    detail = await call("fetch_candidate_detail", job_id="mcp-ai-eng", expect_id=cand_id)
    assert detail["candidate"]["expect_id"] == cand_id

    # 6. Export report & approve & dry-run greet
    reports = await call("export_report")
    assert Path(reports["markdown_report_path"]).exists()
    assert Path(reports["csv_report_path"]).exists()
    decision = await call(
        "review_decision", job_id="mcp-ai-eng", expect_ids=[cand_id], decision="approve"
    )
    assert decision["updated"] == [cand_id]
    preview = await call("greet_approved", expect_ids=[cand_id])
    assert preview["dry_run"] is True and preview["count"] == 1
    assert "Agent 工程经验" in preview["results"][0]["message"]


async def test_inbound_mcp_tools_mask_pii(tmp_path, monkeypatch):
    from autoboss.collector.boss_inbox import (
        InboundCandidateInspection,
        InboundCandidateSummary,
    )
    from autoboss.mcp_server import server

    monkeypatch.setenv("AUTOBOSS_WORKDIR", str(tmp_path))
    monkeypatch.setattr(
        server,
        "list_inbound_candidates",
        AsyncMock(
            return_value={
                "tab": "new_greetings",
                "tab_label": "新招呼",
                "unread_only": True,
                "job_filter": "全栈",
                "new_greeting_total": 12,
                "count": 1,
                "saved_to_job_id": "job-1",
                "saved_new_candidates": 1,
                "candidates": [
                    InboundCandidateSummary(
                        data_id="1001-0",
                        name="林测试",
                        name_masked="林**",
                        job_title="高级全栈工程师",
                        time_text="11:16",
                        unread_count=1,
                        last_message="我是林测试，手机13812345678，邮箱sample@example.com",
                    )
                ],
            }
        ),
    )
    monkeypatch.setattr(
        server,
        "inspect_inbound_candidate",
        AsyncMock(
            return_value=InboundCandidateInspection(
                data_id="1001-0",
                name="林测试",
                name_masked="林**",
                job_title="高级全栈工程师",
                header_summary="林测试 · 5年 · 35-45K",
                messages=["我是林测试，联系13812345678"],
                detail_text="林测试 熟悉MCP与Agent，邮箱sample@example.com",
                share_url="https://zpurl.cn/x",
                screenshot_paths=["data/screenshots/x.png"],
            )
        ),
    )

    listed = (
        await mcp.call_tool(
            "autoboss_list_inbound_candidates",
            {"tab": "new_greetings", "unread_only": True, "job_filter": "全栈"},
        )
    ).structured_content
    assert listed["new_greeting_total"] == 12 and listed["count"] == 1
    cand = listed["candidates"][0]
    assert "name" not in cand and cand["name_masked"] == "林**"
    assert "林测试" not in cand["last_message"]
    assert "[PHONE_REDACTED]" in cand["last_message"]
    assert "[EMAIL_REDACTED]" in cand["last_message"]

    insp = (
        await mcp.call_tool("autoboss_inspect_inbound_candidate", {"data_id": "1001-0"})
    ).structured_content
    assert "name" not in insp and insp["name_masked"] == "林**"
    assert "林测试" not in insp["detail_text"] and "13812345678" not in insp["messages"][0]
    assert insp["screenshot_paths"] == ["data/screenshots/x.png"]
