"""Unit tests for LocalResumeCollector and offline demo collectors."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import pytest
from docx import Document
from PIL import Image

from autoboss.collector.demo import build_demo_candidates, build_demo_market_jobs
from autoboss.collector.local_files import (
    LocalResumeCollector,
    compute_local_expect_id,
    extract_age,
    extract_education,
    extract_name,
    extract_salary,
    extract_skills,
    extract_years_experience,
)
from autoboss.config import AppSettings, load_profile
from autoboss.models import Tier
from autoboss.screener import L1RuleScreener, L2TextScreener, L3DeepReviewer, MockLLMClient


def _build_minimal_pdf_bytes(lines: list[str]) -> bytes:
    """Create a valid minimal PDF 1.4 document with extractable ASCII text lines."""
    escaped_ops: list[str] = ["BT", "/F1 12 Tf", "50 750 Td", "16 TL"]
    for idx, line in enumerate(lines):
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx == 0:
            escaped_ops.append(f"({safe}) Tj")
        else:
            escaped_ops.append(f"T* ({safe}) Tj")
    escaped_ops.append("ET")
    stream_bytes = "\n".join(escaped_ops).encode("latin-1")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("latin-1")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        ),
    ]

    header = b"%PDF-1.4\n"
    body = bytearray(header)
    offsets = [0]
    for obj in objects:
        offsets.append(len(body))
        body.extend(obj)

    xref_offset = len(body)
    body.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
    body.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        body.extend(f"{offset:010d} 00000 n \n".encode("latin-1"))

    body.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("latin-1")
    )
    return bytes(body)


def _write_sample_docx(path: Path, paragraphs: list[str], table_rows: list[list[str]]) -> None:
    """Create a real .docx resume file using python-docx."""
    doc = Document()
    for para in paragraphs:
        doc.add_paragraph(para)
    if table_rows:
        table = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, cell_val in enumerate(row):
                table.cell(r_idx, c_idx).text = cell_val
    doc.save(str(path))


# ---------------------------------------------------------------------------
# 1. LocalResumeCollector & Heuristic Parsing Tests
# ---------------------------------------------------------------------------


class TestLocalResumeHeuristics:
    def test_extract_salary_variants(self) -> None:
        assert extract_salary("期望薪资：25-40K·15薪") == ("25-40K", 25.0, 40.0)
        assert extract_salary("目标月薪 30K") == ("30K", 30.0, 30.0)
        assert extract_salary("期望薪资：面议") == ("面议", None, None)
        assert extract_salary("擅长处理 128K 上下文窗口和 4K 视频") == ("", None, None)

    def test_extract_years_education_age_and_name(self) -> None:
        text = (
            "姓名：张伟\n"
            "29岁 | 工作经验：5年 | 期望城市：上海\n"
            "学历：复旦大学 硕士（2018-2021），上海大学 本科（2014-2018）"
        )
        assert extract_name(text, Path("candidate_001.txt")) == "张伟"
        assert extract_age(text) == 29
        assert extract_years_experience(text) == 5.0
        assert extract_education(text) == "硕士"

        assert extract_years_experience("具备 3-5年 后端开发经验") == 4.0
        assert extract_name("无姓名字段的简历正文", Path("简历_李明_Python工程师.md")) == "李明"

    def test_extract_skills_word_boundaries_and_extra_keywords(self) -> None:
        text = (
            "曾在 Google 负责 cloud storage 平台，主用 Python、TypeScript、MCP、LangGraph "
            "和 FastAPI 搭建大模型工程系统。"
        )
        skills, matched_extra = extract_skills(
            text, extra_keywords=["大模型工程", "AI Agent", "MCP"]
        )
        assert "Python" in skills
        assert "TypeScript" in skills
        assert "MCP" in skills
        assert "LangGraph" in skills
        assert "FastAPI" in skills
        assert "大模型工程" in skills
        # Boundary guard: "Google" should not trigger "Go"; "storage" should not trigger "RAG"
        assert "Go" not in skills
        assert "RAG" not in skills
        assert matched_extra == ["大模型工程", "MCP"]


class TestLocalResumeCollector:
    def test_collect_txt_md_docx_pdf_and_deterministic_id(self, tmp_path: Path) -> None:
        # 1. .txt resume (> 1500 chars to verify summary_text truncation)
        long_padding = "项目细节补充：高并发企业级智能体编排服务稳定上线。" * 80
        txt_content = (
            "姓名：张伟\n"
            "29岁 | 5年工作经验 | 期望城市：上海 | 期望薪资：25-40K\n"
            "学历：硕士（上海交通大学）\n"
            "核心技术栈：Python, TypeScript, LLM, Agent, MCP, RAG, LangGraph, FastAPI, Docker\n"
            f"项目简介：主导大模型工程落地。{long_padding}"
        )
        txt_path = tmp_path / "resume_01.txt"
        txt_bytes = txt_content.encode("utf-8")
        txt_path.write_bytes(txt_bytes)

        # 2. .md resume in nested subdirectory (tests recursive scanning + filename name fallback)
        sub_dir = tmp_path / "nested"
        sub_dir.mkdir()
        md_path = sub_dir / "李明-AI工程师.md"
        md_path.write_text(
            "# 个人简历\n\n年龄：31岁 | 3-5年研发经验 | 本科 | 30K\n\n"
            "熟练使用 Python、Kubernetes、PyTorch、React、SQL 构建生产系统。",
            encoding="utf-8",
        )

        # 3. Real .docx resume with paragraphs + table
        docx_path = tmp_path / "王芳_架构师.docx"
        _write_sample_docx(
            docx_path,
            paragraphs=[
                "姓名：王芳",
                "33岁 | 8年工作经验 | 期望薪资：面议",
                "核心经历：使用 Go、Java、Docker 与 Agent 框架打造企业平台。",
            ],
            table_rows=[
                ["教育背景", "清华大学", "计算机博士"],
                ["技术关键词", "Python / MCP / LangGraph", "生产落地"],
            ],
        )

        # 4. Real minimal .pdf resume
        pdf_path = tmp_path / "AlexChen_Agent.pdf"
        pdf_bytes = _build_minimal_pdf_bytes(
            [
                "Alex Chen - Senior AI Agent Engineer",
                "Expected Salary: 35-48K | Python TypeScript MCP RAG Docker",
                "Built production LangGraph and FastAPI agent workflows.",
            ]
        )
        pdf_path.write_bytes(pdf_bytes)

        # 5. Ignored files: unsupported extension and Office lock temp file
        (tmp_path / "notes.json").write_text('{"ignore": true}', encoding="utf-8")
        (tmp_path / "~$王芳_架构师.docx").write_bytes(b"office lock file")

        collector = LocalResumeCollector()
        records = collector.collect_from_dir(
            tmp_path,
            job_id="senior-ai-agent-eng-2026",
            keywords=["大模型工程", "MCP", "LangGraph"],
            recursive=True,
        )

        assert len(records) == 4
        by_name = {rec.name: rec for rec in records}
        assert set(by_name.keys()) == {"张伟", "李明", "王芳", "AlexChen"}

        # Check .txt record & deterministic expect_id
        zw = by_name["张伟"]
        expected_id = f"local_{hashlib.sha256(txt_bytes).hexdigest()[:16]}"
        assert zw.expect_id == expected_id
        assert zw.expect_id == compute_local_expect_id(txt_bytes)
        assert zw.job_id == "senior-ai-agent-eng-2026"
        assert zw.source == "local_file"
        assert zw.active_status == "本地简历"
        assert zw.name_masked == "张**"
        assert zw.salary_text == "25-40K"
        assert zw.salary_k_min == 25.0
        assert zw.salary_k_max == 40.0
        assert zw.years_experience == 5.0
        assert zw.education == "硕士"
        assert zw.age == 29
        assert zw.city == "上海"
        assert len(zw.summary_text) == 1500
        assert len(zw.detail_text) > 1500
        expected_skills = {
            "Python",
            "TypeScript",
            "LLM",
            "Agent",
            "MCP",
            "RAG",
            "LangGraph",
            "大模型工程",
        }
        assert expected_skills <= set(zw.skills)

        # Re-importing the exact same directory yields identical expect_ids
        records_again = collector.collect_from_dir(
            tmp_path, job_id="senior-ai-agent-eng-2026", recursive=True
        )
        assert [r.expect_id for r in records_again] == [r.expect_id for r in records]

        # Check .md record
        lm = by_name["李明"]
        assert lm.name_masked == "李**"
        assert lm.salary_text == "30K"
        assert lm.salary_k_min == 30.0
        assert lm.salary_k_max == 30.0
        assert lm.years_experience == 4.0
        assert lm.education == "本科"
        assert lm.age == 31
        assert {"Python", "Kubernetes", "PyTorch", "React", "SQL"} <= set(lm.skills)

        # Check .docx record (including table extraction)
        wf = by_name["王芳"]
        assert wf.salary_text == "面议"
        assert wf.salary_k_min is None
        assert wf.salary_k_max is None
        assert wf.education == "博士"
        assert wf.age == 33
        assert wf.years_experience == 8.0
        assert {"Go", "Java", "Docker", "Python", "MCP", "LangGraph"} <= set(wf.skills)

        # Check .pdf record
        ac = by_name["AlexChen"]
        assert ac.salary_text == "35-48K"
        assert ac.salary_k_min == 35.0
        assert ac.salary_k_max == 48.0
        assert {"Python", "TypeScript", "MCP", "RAG", "Docker", "LangGraph", "FastAPI"} <= set(
            ac.skills
        )

        # Check non-recursive mode skips nested/李明-AI工程师.md
        top_level_only = collector.collect_from_dir(
            tmp_path, job_id="senior-ai-agent-eng-2026", recursive=False
        )
        assert len(top_level_only) == 3
        assert "李明" not in {r.name for r in top_level_only}

    def test_corrupt_and_empty_files_skipped_gracefully(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "valid.txt").write_text(
            "姓名：赵敏\n30岁 | 6年工作经验 | 本科 | 28-38K | Python FastAPI MCP",
            encoding="utf-8",
        )
        (tmp_path / "corrupt.pdf").write_bytes(b"%PDF-1.4\nnot-a-valid-pdf-body")
        (tmp_path / "corrupt.docx").write_bytes(b"definitely-not-a-zip-docx")
        (tmp_path / "bad_utf8.txt").write_bytes(b"\xff\xfe\x80\x81invalid-utf8")
        (tmp_path / "empty.md").write_text("   \n\t  ", encoding="utf-8")

        collector = LocalResumeCollector()
        with caplog.at_level(logging.WARNING):
            records = collector.collect_from_dir(tmp_path, job_id="job-1")

        assert len(records) == 1
        assert records[0].name == "赵敏"
        assert len(caplog.records) >= 4

    def test_gbk_encoded_txt_resume_loads_cleanly(self, tmp_path: Path) -> None:
        gbk_content = (
            "姓名：陈浩\n"
            "32岁 | 7年工作经验 | 期望城市：上海 | 期望薪资：32-45K\n"
            "学历：硕士（复旦大学）\n"
            "核心技能：Python、FastAPI、LangGraph、MCP、RAG，主导企业级智能体平台上线。"
        )
        gbk_path = tmp_path / "陈浩_GBK简历.txt"
        gbk_path.write_bytes(gbk_content.encode("gbk"))

        collector = LocalResumeCollector()
        record = collector.collect_file(gbk_path, job_id="job-gbk", keywords=["MCP"])

        assert record is not None
        assert record.name == "陈浩"
        assert record.name_masked == "陈**"
        assert record.age == 32
        assert record.years_experience == 7.0
        assert record.city == "上海"
        assert record.education == "硕士"
        assert record.salary_k_min == 32.0
        assert record.salary_k_max == 45.0
        assert {"Python", "FastAPI", "LangGraph", "MCP", "RAG"} <= set(record.skills)

    def test_missing_directory_raises_file_not_found(self, tmp_path: Path) -> None:
        collector = LocalResumeCollector()
        with pytest.raises(FileNotFoundError):
            collector.collect_from_dir(tmp_path / "does_not_exist", job_id="job-1")


# ---------------------------------------------------------------------------
# 2. Offline Demo Collectors Tests
# ---------------------------------------------------------------------------


class TestDemoCollectors:
    def test_build_demo_candidates_structure_and_canvas_png(self, tmp_path: Path) -> None:
        job_id = "senior-ai-agent-eng-2026"
        screenshots_dir = tmp_path / "screenshots"
        candidates = build_demo_candidates(job_id=job_id, screenshots_dir=screenshots_dir)

        assert len(candidates) == 10
        assert len({c.expect_id for c in candidates}) == 10

        for cand in candidates:
            assert cand.job_id == job_id
            assert cand.source == "demo"
            assert cand.name
            assert cand.name_masked.endswith("**")
            assert cand.share_url.startswith("https://")
            assert cand.summary_text
            assert cand.detail_text
            assert cand.skills
            assert cand.work_experiences
            assert cand.educations

        # Verify Canvas-like PNG generated for the second S-tier candidate
        canvas_cand = next(c for c in candidates if c.expect_id == "sample_cand_02")
        assert len(canvas_cand.detail_text) < 100
        assert len(canvas_cand.screenshot_paths) == 1

        png_path = Path(canvas_cand.screenshot_paths[0])
        assert png_path.is_file()
        assert png_path.parent == screenshots_dir
        with Image.open(png_path) as img:
            assert img.format == "PNG"
            assert img.width >= 800
            assert img.height >= 1000

        # Without screenshots_dir, no screenshot path is attached
        no_png_candidates = build_demo_candidates(job_id=job_id, screenshots_dir=None)
        no_png_canvas = next(c for c in no_png_candidates if c.expect_id == "sample_cand_02")
        assert no_png_canvas.screenshot_paths == []

    async def test_demo_candidates_funnel_archetypes_end_to_end(self, tmp_path: Path) -> None:
        profile_path = Path(__file__).resolve().parents[1] / "config" / "profile.example.yaml"
        profile = load_profile(profile_path)

        candidates = build_demo_candidates(
            job_id=profile.job.id,
            screenshots_dir=tmp_path / "demo_shots",
        )

        # Stage L1: 4 distinct hard-rule rejections + 6 pass
        l1_screener = L1RuleScreener(profile)
        l1_results = l1_screener.evaluate_batch(candidates)
        l1_by_id = {res.expect_id: res for res in l1_results}

        passed_candidates = [c for c in candidates if l1_by_id[c.expect_id].passed]
        rejected_results = [r for r in l1_results if not r.passed]

        assert len(passed_candidates) == 6
        assert len(rejected_results) == 4
        assert "salary_exceeded" in l1_by_id["sample_cand_07"].reject_reason
        assert "excluded_active_status:半年前活跃" in l1_by_id["sample_cand_08"].reject_reason
        assert "already_contacted" in l1_by_id["sample_cand_09"].reject_reason
        assert "education_below_min:大专<本科" in l1_by_id["sample_cand_10"].reject_reason

        # Stage L2 with MockLLMClient: S-tier, A/B-tier, and C-tier weak candidate present
        settings = AppSettings()
        mock_llm = MockLLMClient()
        l2_screener = L2TextScreener(profile, mock_llm, settings)
        l2_results = await l2_screener.evaluate_batch(passed_candidates)
        l2_by_id = {res.expect_id: res for res in l2_results}

        assert l2_by_id["sample_cand_01"].tier == Tier.S
        assert l2_by_id["sample_cand_02"].tier == Tier.S
        assert l2_by_id["sample_cand_03"].tier == Tier.A
        assert l2_by_id["sample_cand_04"].tier == Tier.A
        assert l2_by_id["sample_cand_05"].tier == Tier.B
        assert l2_by_id["sample_cand_06"].tier == Tier.C

        # Stage L3 vision fallback check on Canvas candidate #2
        canvas_cand = next(c for c in passed_candidates if c.expect_id == "sample_cand_02")
        l3_reviewer = L3DeepReviewer(profile, mock_llm, settings)
        l3_res = await l3_reviewer.evaluate_one(canvas_cand)
        assert l3_res.passed is True
        assert l3_res.tier in {Tier.S, Tier.A}
        assert any("截图" in item for item in l3_res.match_highlights)

    def test_build_demo_market_jobs(self) -> None:
        jobs = build_demo_market_jobs()
        assert len(jobs) == 12
        assert all(job.city == "上海" for job in jobs)
        assert all(job.company_name and job.job_name and job.salary_desc for job in jobs)
        assert all(job.skills for job in jobs)
        assert all(job.experience and job.degree for job in jobs)

        mins = [job.salary_k_min for job in jobs if job.salary_k_min is not None]
        maxs = [job.salary_k_max for job in jobs if job.salary_k_max is not None]
        assert len(mins) == 12
        assert len(maxs) == 12
        assert min(mins) == 20.0
        assert max(maxs) == 60.0
        assert len(set(zip(mins, maxs, strict=True))) >= 10

        custom_jobs = build_demo_market_jobs(keyword="LLM 工程", city="北京")
        assert len(custom_jobs) == 12
        assert all(job.city == "北京" for job in custom_jobs)
        assert any("LLM 工程" in job.job_name for job in custom_jobs)
