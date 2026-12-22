"""Offline demo collectors for candidates (with Canvas PNG showcase) and market jobs."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from autoboss.models import CandidateRecord, Education, MarketJobRecord, WorkExperience
from autoboss.screener.pii import mask_name

_CANDIDATE_FONT_PATHS: tuple[str, ...] = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\arial.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/PingFang.ttc",
)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a TrueType font supporting CJK if available, falling back to Pillow default."""
    for font_path in _CANDIDATE_FONT_PATHS:
        if Path(font_path).is_file():
            try:
                return ImageFont.truetype(font_path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _generate_canvas_resume_png(output_path: Path) -> Path:
    """Render a realistic Canvas-style resume PNG image for L3 vision fallback demos."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    width, height = 960, 1240
    image = Image.new("RGB", (width, height), color=(248, 250, 252))
    draw = ImageDraw.Draw(image)

    title_font = _load_font(30)
    subtitle_font = _load_font(20)
    section_font = _load_font(22)
    body_font = _load_font(18)

    # Top header banner
    draw.rectangle([(0, 0), (width, 145)], fill=(23, 37, 84))
    draw.text(
        (40, 28),
        "LIN ZHIWEI (林**)  |  Senior AI Agent & MCP Systems Engineer",
        fill=(255, 255, 255),
        font=title_font,
    )
    draw.text(
        (40, 76),
        "Shanghai  |  6 Years Exp  |  Zhejiang University (B.S. Software Engineering)  |  32-42K",
        fill=(191, 219, 254),
        font=subtitle_font,
    )
    draw.text(
        (40, 108),
        "Canvas-Rendered Resume Snapshot (Showcase for L3 Multimodal Vision Fallback)",
        fill=(147, 197, 253),
        font=body_font,
    )

    sections: list[tuple[str, list[str]]] = [
        (
            "CORE SKILLS & ARCHITECTURE",
            [
                "- Languages: Python 3.12 (asyncio, FastAPI, Pydantic), TypeScript, Go",
                (
                    "- AI Agent Stack: LangGraph, MCP Protocol (FastMCP), "
                    "Function Calling, RAG Eval"
                ),
                (
                    "- Automation & Infra: Playwright / CDP Browser Automation, "
                    "Docker, K8s, Redis"
                ),
            ],
        ),
        (
            "EXPERIENCE 1: Lead AI Agent Engineer @ Xinghe Cloud (2022.05 - Present)",
            [
                (
                    "- Architected production multi-agent workflow engine "
                    "serving 120k+ daily tasks."
                ),
                "- Designed internal MCP Server hub exposing 45+ ERP/CRM/Browser tools.",
                "- Built CDP + Playwright browser automation sandbox (P99 latency < 1.8s).",
                "- Built offline LLM eval harness cutting agent hallucination rate by 42%.",
            ],
        ),
        (
            "EXPERIENCE 2: Senior Python Backend @ Yunfan Data Tech (2020.07 - 2022.04)",
            [
                "- Owned high-concurrency Python/FastAPI data pipeline (8,000 QPS peak).",
                "- Led distributed task scheduler migration to K8s with 99.95% SLA.",
                "- Open-source contributor to LangGraph and FastMCP plugins (1.2k+ stars).",
            ],
        ),
        (
            "EDUCATION & HIGHLIGHTS",
            [
                "- Zhejiang University | B.S. in Software Engineering (2016 - 2020)",
                (
                    "- Published engineering notes on MCP tool-calling "
                    "guardrails & observability."
                ),
            ],
        ),
    ]

    cursor_y = 175
    for header, lines in sections:
        card_height = 52 + len(lines) * 34 + 18
        draw.rounded_rectangle(
            [(32, cursor_y), (width - 32, cursor_y + card_height)],
            radius=12,
            fill=(255, 255, 255),
            outline=(203, 213, 225),
            width=2,
        )
        draw.rectangle(
            [(32, cursor_y + 12), (40, cursor_y + 42)],
            fill=(37, 99, 235),
        )
        draw.text((54, cursor_y + 14), header, fill=(15, 23, 42), font=section_font)

        line_y = cursor_y + 54
        for line in lines:
            draw.text((54, line_y), line, fill=(51, 65, 85), font=body_font)
            line_y += 34

        cursor_y += card_height + 24

    image.save(output_path, format="PNG")
    return output_path


def build_demo_candidates(
    job_id: str,
    screenshots_dir: Path | None = None,
) -> list[CandidateRecord]:
    """Build 10 realistic Chinese tech demo candidates for senior-ai-agent-eng-2026.

    Distribution:
    - 2 strong S-tier AI Agent / MCP / Python production engineers (candidate #2 has
      minimal detail_text + a generated Canvas-like PNG when screenshots_dir is given)
    - 3 solid A/B-tier candidates with varied strengths and gaps
    - 1 weak C-tier candidate with pure-demo / job-hopping red flags
    - 4 candidates triggering distinct L1 hard-rule rejections:
      (a) salary 65K > 50K max
      (b) active_status == "半年前活跃"
      (c) already_contacted == True
      (d) education == "大专" < "本科"
    """
    canvas_screenshots: list[str] = []
    if screenshots_dir is not None:
        png_path = _generate_canvas_resume_png(
            Path(screenshots_dir) / "sample_cand_02_canvas_resume.png"
        )
        canvas_screenshots = [str(png_path)]

    candidates: list[CandidateRecord] = [
        # 1. S-tier: Full production AI Agent + MCP + Python/TS architect
        CandidateRecord(
            expect_id="sample_cand_01",
            job_id=job_id,
            source="demo",
            name="陈思远",
            name_masked=mask_name("陈思远", "sample_cand_01"),
            gender="男",
            age=32,
            years_experience=7.0,
            education="硕士",
            school="上海交通大学",
            city="上海",
            expected_position="高级 AI Agent 工程师",
            salary_text="35-45K",
            salary_k_min=35.0,
            salary_k_max=45.0,
            active_status="刚刚活跃",
            apply_status="离职-随时到岗",
            already_contacted=False,
            keyword_matched="AI Agent",
            skills=[
                "Python",
                "TypeScript",
                "AI Agent",
                "LLM",
                "MCP",
                "LangGraph",
                "FastAPI",
                "RAG",
                "Kubernetes",
            ],
            summary_text=(
                "7年 Python/TypeScript 后端与高并发系统架构经验，近3年主导企业级生产环境 "
                "LLM/Agent 编排平台与 MCP 协议网关落地，"
                "支持日均百万级工具调用，活跃开源项目贡献者。"
            ),
            work_experiences=[
                WorkExperience(
                    company="星澜智能科技",
                    title="AI Agent 架构师",
                    start_date="2022-04",
                    end_date="至今",
                    duration_text="3年+",
                    description=(
                        "主导企业级多 Agent 工作流编排引擎（LangGraph + FastAPI + TypeScript）"
                        "生产上线；设计并落地标准化 MCP 协议网关与权限隔离沙箱，接入 60+ 业务工具；"
                        "建立 RAG 与 Function Calling 自动化评测体系，"
                        "将任务成功率从 71% 提升至 93%。"
                    ),
                ),
                WorkExperience(
                    company="沪联云计算",
                    title="资深 Python 后端工程师",
                    start_date="2019-07",
                    end_date="2022-03",
                    duration_text="2年8个月",
                    description=(
                        "负责高并发分布式微服务网关与异步任务调度系统架构演进，"
                        "支撑峰值 15,000 QPS，"
                        "并开源内部 Python 异步限流库（GitHub 2.1k Stars）。"
                    ),
                ),
            ],
            educations=[
                Education(
                    school="上海交通大学",
                    major="计算机科学与技术",
                    degree="硕士",
                    start_date="2016-09",
                    end_date="2019-06",
                ),
                Education(
                    school="华东理工大学",
                    major="软件工程",
                    degree="本科",
                    start_date="2012-09",
                    end_date="2016-06",
                ),
            ],
            detail_text=(
                "【个人优势】7年扎实 Python/TypeScript 后端工程与高并发系统架构背景，"
                "完整主导过多 Agent 编排平台、MCP 协议生态与 RAG 评测流水线在生产环境落地。\n"
                "【核心项目】企业级智能体编排中台（2022-至今）：基于 LangGraph 与自研状态机"
                "构建复杂工作流编排，支持断点续跑、人工审批流（Human-in-the-loop）与多租户限流；"
                "封装统一 MCP Server 标准，服务 40+ 企业客户，生产可用性 99.96%。\n"
                "【开源贡献】LangGraph / FastMCP 生态活跃贡献者，"
                "提交多项异步并发与工具 Schema 校验 PR。"
            ),
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_01",
        ),
        # 2. S-tier: Canvas-rendered resume showcase (minimal detail_text + Pillow PNG)
        CandidateRecord(
            expect_id="sample_cand_02",
            job_id=job_id,
            source="demo",
            name="林知微",
            name_masked=mask_name("林知微", "sample_cand_02"),
            gender="女",
            age=30,
            years_experience=6.0,
            education="本科",
            school="浙江大学",
            city="上海",
            expected_position="AI Agent 工程负责人",
            salary_text="32-42K",
            salary_k_min=32.0,
            salary_k_max=42.0,
            active_status="今日活跃",
            apply_status="在职-考虑机会",
            already_contacted=False,
            keyword_matched="MCP",
            skills=[
                "Python",
                "TypeScript",
                "MCP",
                "LangGraph",
                "Browser Automation",
                "Playwright",
                "FastAPI",
                "Docker",
            ],
            summary_text=(
                "6年 Python 后端与生产级 AI Agent 系统落地经验，主导 MCP Server 工具平台与 "
                "Browser Automation（Playwright/CDP）自动化执行引擎上线，"
                "有高并发系统架构与开源项目贡献经历。"
            ),
            work_experiences=[
                WorkExperience(
                    company="星河云智科技",
                    title="资深 AI Agent 工程师",
                    start_date="2022-05",
                    end_date="至今",
                    duration_text="3年+",
                    description=(
                        "主导生产环境多 Agent 工作流编排与 MCP 协议集成，构建基于 CDP/Playwright 的"
                        "浏览器自动化执行器，支撑日均 12 万次企业自动化任务稳定上线。"
                    ),
                ),
                WorkExperience(
                    company="云帆数据技术",
                    title="高级 Python 后端工程师",
                    start_date="2020-07",
                    end_date="2022-04",
                    duration_text="1年9个月",
                    description=(
                        "负责高并发 FastAPI 数据服务与分布式任务队列架构，维护开源 MCP 插件。"
                    ),
                ),
            ],
            educations=[
                Education(
                    school="浙江大学",
                    major="软件工程",
                    degree="本科",
                    start_date="2016-09",
                    end_date="2020-06",
                ),
            ],
            # Intentionally minimal detail_text to showcase L3 vision fallback on Canvas PNG
            detail_text=(
                "（页面简历正文为 Canvas 渲染，文本抓取受限，请结合附带 PNG 截图进行 L3 视觉核验）"
            ),
            screenshot_paths=canvas_screenshots,
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_02",
        ),
        # 3. A-tier: Strong Python backend + RAG/LLM Q&A delivery, lacks multi-agent & MCP depth
        CandidateRecord(
            expect_id="sample_cand_03",
            job_id=job_id,
            source="demo",
            name="周明轩",
            name_masked=mask_name("周明轩", "sample_cand_03"),
            gender="男",
            age=31,
            years_experience=5.5,
            education="硕士",
            school="复旦大学",
            city="上海",
            expected_position="大模型应用开发工程师",
            salary_text="30-38K",
            salary_k_min=30.0,
            salary_k_max=38.0,
            active_status="3日内活跃",
            apply_status="在职-月内到岗",
            already_contacted=False,
            keyword_matched="LLM 应用开发",
            skills=["Python", "LLM", "RAG", "LangChain", "FastAPI", "PostgreSQL", "Milvus"],
            summary_text=(
                "5.5年 Python 后端研发与企业级知识库 RAG / LLM 问答系统线上交付经验，"
                "擅长向量检索召回优化与提示词调优，聚焦单轮问答链路与接口稳定性保障。"
            ),
            work_experiences=[
                WorkExperience(
                    company="智汇金融信息",
                    title="高级大模型应用工程师",
                    start_date="2023-01",
                    end_date="至今",
                    duration_text="2年+",
                    description=(
                        "负责合规金融知识库 RAG 系统研发与交付，优化混合检索（BM25 + Milvus）"
                        "与 Rerank 链路，问答准确率提升 26%；使用 FastAPI 提供推理聚合接口。"
                    ),
                ),
                WorkExperience(
                    company="申城数据科技",
                    title="Python 后端工程师",
                    start_date="2020-07",
                    end_date="2022-12",
                    duration_text="2年5个月",
                    description="负责金融数据采集与清洗服务研发，建设 PostgreSQL 与异步调度任务。",
                ),
            ],
            educations=[
                Education(
                    school="复旦大学",
                    major="软件工程",
                    degree="硕士",
                    start_date="2017-09",
                    end_date="2020-06",
                ),
            ],
            detail_text=(
                "【核心履历】5.5年 Python 后端研发经验，具备企业级 RAG 知识库交付能力，"
                "熟悉评测集构建与召回调优。"
                "【待补齐项】主要聚焦单轮检索问答链路，较少涉及复杂多智能体自主规划与工具生态标准。"
            ),
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_03",
        ),
        # 4. A-tier: Strong TypeScript fullstack + SaaS Copilot workflow, lighter backend depth
        CandidateRecord(
            expect_id="sample_cand_04",
            job_id=job_id,
            source="demo",
            name="许嘉怡",
            name_masked=mask_name("许嘉怡", "sample_cand_04"),
            gender="女",
            age=28,
            years_experience=4.0,
            education="本科",
            school="南京大学",
            city="上海",
            expected_position="AI 应用全栈工程师",
            salary_text="26-35K",
            salary_k_min=26.0,
            salary_k_max=35.0,
            active_status="本周活跃",
            apply_status="在职-考虑机会",
            already_contacted=False,
            keyword_matched="AI Agent",
            skills=["TypeScript", "Node.js", "React", "AI Agent", "Function Calling", "Docker"],
            summary_text=(
                "4年 TypeScript / Node.js 全栈与 AI Copilot 交互产品研发经验，"
                "主导过基于 Function Calling 的 SaaS 智能助手上线与可视化流程画布开发，"
                "偏全栈与交互侧。"
            ),
            work_experiences=[
                WorkExperience(
                    company="轻舟协作软件",
                    title="高级前端 / AI 应用工程师",
                    start_date="2022-08",
                    end_date="至今",
                    duration_text="2年+",
                    description=(
                        "主导 SaaS 文档产品的 AI Copilot 与 Agent 工具调用模块上线，"
                        "基于 TypeScript 实现流式 SSE 渲染、工具参数校验与节点画布编辑体验。"
                    ),
                ),
                WorkExperience(
                    company="蓝鲸互动网络",
                    title="全栈开发工程师",
                    start_date="2021-07",
                    end_date="2022-07",
                    duration_text="1年",
                    description="负责 React + Node.js 企业后台开发与 BFF 接口层维护。",
                ),
            ],
            educations=[
                Education(
                    school="南京大学",
                    major="计算机科学与技术",
                    degree="本科",
                    start_date="2017-09",
                    end_date="2021-06",
                ),
            ],
            detail_text=(
                "【核心履历】TypeScript 全栈能力出色，主导过 SaaS Copilot 线上交付，"
                "具备良好产品意识与交互设计能力；但在大规模服务端并发与模型评测方向仍需历练。"
            ),
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_04",
        ),
        # 5. B-tier: Traditional Python/Java data engineer dabbling in OpenAI API scripts
        CandidateRecord(
            expect_id="sample_cand_05",
            job_id=job_id,
            source="demo",
            name="孙浩然",
            name_masked=mask_name("孙浩然", "sample_cand_05"),
            gender="男",
            age=29,
            years_experience=4.0,
            education="本科",
            school="武汉理工大学",
            city="上海",
            expected_position="Python 开发工程师",
            salary_text="22-30K",
            salary_k_min=22.0,
            salary_k_max=30.0,
            active_status="本周活跃",
            apply_status="在职-月内到岗",
            already_contacted=False,
            keyword_matched="大模型工程",
            skills=["Python", "Java", "SQL", "MySQL", "Redis", "OpenAI"],
            summary_text=(
                "4年传统企业信息系统与数据报表接口开发经验，熟练掌握 Python/SQL 数据清洗，"
                "近期在团队内部尝试接入 OpenAI 接口实现周报汇总脚本，尚未参与复杂智能体系统研发。"
            ),
            work_experiences=[
                WorkExperience(
                    company="东华商贸信息",
                    title="Python 开发工程师",
                    start_date="2022-03",
                    end_date="至今",
                    duration_text="3年",
                    description=(
                        "维护公司 ERP 数据同步脚本、定时 ETL 报表任务及内部管理接口；"
                        "业余尝试封装 OpenAI API 编写部门会议纪要自动整理工具。"
                    ),
                ),
                WorkExperience(
                    company="楚天软件外包",
                    title="初级软件工程师",
                    start_date="2021-03",
                    end_date="2022-02",
                    duration_text="11个月",
                    description="参与 Java 后台 CRUD 模块与 SQL 查询报表编写。",
                ),
            ],
            educations=[
                Education(
                    school="武汉理工大学",
                    major="信息与计算科学",
                    degree="本科",
                    start_date="2016-09",
                    end_date="2020-06",
                ),
            ],
            detail_text=(
                "【工作内容】主要承担企业内部数据同步、定时脚本与常规 CRUD 维护工作。"
                "【转岗意愿】希望转型 AI 方向，具备基础 Python 编码能力，"
                "但缺乏真实智能体工程与评测经历。"
            ),
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_05",
        ),
        # 6. C-tier: Red flags (4 jobs in 3 years, training bootcamp + pure demo wrapper)
        CandidateRecord(
            expect_id="sample_cand_06",
            job_id=job_id,
            source="demo",
            name="吴凯文",
            name_masked=mask_name("吴凯文", "sample_cand_06"),
            gender="男",
            age=27,
            years_experience=3.0,
            education="本科",
            school="上海建桥学院",
            city="上海",
            expected_position="AI Agent 开发工程师",
            salary_text="20-26K",
            salary_k_min=20.0,
            salary_k_max=26.0,
            active_status="今日活跃",
            apply_status="离职-随时到岗",
            already_contacted=False,
            keyword_matched="AI Agent",
            skills=["Python", "Prompt Engineering"],
            summary_text=(
                "参加过 3 个月大模型应用培训班，近 3 年换过 4 段工作（频繁跳槽），"
                "主要做过纯Demo 级别的套壳聊天机器人与提示词调试项目，暂无真实工程落地经历。"
            ),
            work_experiences=[
                WorkExperience(
                    company="微光电商工作室",
                    title="AI 专员",
                    start_date="2025-02",
                    end_date="2025-07",
                    duration_text="5个月",
                    description="使用低代码平台搭建客服套壳问答 Demo，未正式推广使用。",
                ),
                WorkExperience(
                    company="启航教育咨询",
                    title="Python 助教",
                    start_date="2024-05",
                    end_date="2024-12",
                    duration_text="7个月",
                    description="协助培训班学员跑通 LangChain 入门纯Demo 代码样例。",
                ),
                WorkExperience(
                    company="迅捷外包服务",
                    title="实施支持",
                    start_date="2023-08",
                    end_date="2024-03",
                    duration_text="7个月",
                    description="负责客户现场软件安装与基础外包打杂支持。",
                ),
                WorkExperience(
                    company="星火新媒体",
                    title="运营技术助理",
                    start_date="2022-10",
                    end_date="2023-06",
                    duration_text="8个月",
                    description="负责公众号排版工具与基础脚本维护。",
                ),
            ],
            educations=[
                Education(
                    school="上海建桥学院",
                    major="信息管理与信息系统",
                    degree="本科",
                    start_date="2018-09",
                    end_date="2022-06",
                ),
            ],
            detail_text=(
                "【经历说明】近 3 年累计 4 段工作经历，存在频繁跳槽情况；"
                "AI 相关履历均来自培训班课程作业及套壳纯Demo 演示，未独立承担过后端服务开发。"
            ),
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_06",
        ),
        # 7. L1 Reject (a): Expected salary 65K > 50K max
        CandidateRecord(
            expect_id="sample_cand_07",
            job_id=job_id,
            source="demo",
            name="赵景明",
            name_masked=mask_name("赵景明", "sample_cand_07"),
            gender="男",
            age=36,
            years_experience=10.0,
            education="博士",
            school="清华大学",
            city="上海",
            expected_position="AI 首席架构师",
            salary_text="65-80K",
            salary_k_min=65.0,
            salary_k_max=80.0,
            active_status="刚刚活跃",
            apply_status="在职-考虑机会",
            already_contacted=False,
            keyword_matched="AI Agent",
            skills=["Python", "C++", "LLM", "AI Agent", "PyTorch", "vLLM", "Kubernetes"],
            summary_text=(
                "10年大模型底层推理与多 Agent 平台研发经验，"
                "曾任头部 AI 独角兽技术总监，期望薪资 65-80K。"
            ),
            work_experiences=[
                WorkExperience(
                    company="极光大模型研究院",
                    title="技术总监",
                    start_date="2021-01",
                    end_date="至今",
                    duration_text="4年+",
                    description="领导 40 人研发团队建设多模态大模型推理引擎与企业级 Agent 平台。",
                ),
            ],
            educations=[
                Education(
                    school="清华大学",
                    major="计算机科学与技术",
                    degree="博士",
                    start_date="2011-09",
                    end_date="2016-06",
                ),
            ],
            detail_text=(
                "资深大模型与 Agent 领域技术负责人，背景极强，"
                "但期望月薪 65-80K 超出岗位 50K 预算上限。"
            ),
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_07",
        ),
        # 8. L1 Reject (b): Excluded active_status == "半年前活跃"
        CandidateRecord(
            expect_id="sample_cand_08",
            job_id=job_id,
            source="demo",
            name="钱宇航",
            name_masked=mask_name("钱宇航", "sample_cand_08"),
            gender="男",
            age=31,
            years_experience=6.0,
            education="硕士",
            school="同济大学",
            city="上海",
            expected_position="高级 AI 工程开发",
            salary_text="30-42K",
            salary_k_min=30.0,
            salary_k_max=42.0,
            active_status="半年前活跃",
            apply_status="在职-暂不考虑",
            already_contacted=False,
            keyword_matched="LangGraph",
            skills=["Python", "LangGraph", "FastAPI", "RAG", "Docker"],
            summary_text=(
                "6年 Python 后端与 LLM 工作流开发经验，"
                "熟悉 LangGraph 与 RAG 检索架构，但长期未登录平台。"
            ),
            work_experiences=[
                WorkExperience(
                    company="申智工业互联网",
                    title="高级 AI 后端工程师",
                    start_date="2021-06",
                    end_date="至今",
                    duration_text="3年+",
                    description="负责工业知识库问答系统与 Agent 工具调度引擎开发。",
                ),
            ],
            educations=[
                Education(
                    school="同济大学",
                    major="控制科学与工程",
                    degree="硕士",
                    start_date="2016-09",
                    end_date="2019-06",
                ),
            ],
            detail_text=(
                "技术匹配度良好，但账号状态为半年前活跃且暂不考虑机会，"
                "L1 规则应自动跳过以节省沟通成本。"
            ),
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_08",
        ),
        # 9. L1 Reject (c): already_contacted == True
        CandidateRecord(
            expect_id="sample_cand_09",
            job_id=job_id,
            source="demo",
            name="冯雅婷",
            name_masked=mask_name("冯雅婷", "sample_cand_09"),
            gender="女",
            age=29,
            years_experience=5.0,
            education="本科",
            school="华东师范大学",
            city="上海",
            expected_position="高级 AI Agent 工程师",
            salary_text="28-38K",
            salary_k_min=28.0,
            salary_k_max=38.0,
            active_status="今日活跃",
            apply_status="在职-考虑机会",
            already_contacted=True,
            keyword_matched="AI Agent",
            skills=["Python", "TypeScript", "AI Agent", "MCP", "FastAPI"],
            summary_text=(
                "5年 Python/TypeScript 研发与企业级 Agent 工具链落地经验，"
                "此前已由招聘团队沟通联系过。"
            ),
            work_experiences=[
                WorkExperience(
                    company="浦江智能软件",
                    title="资深研发工程师",
                    start_date="2021-09",
                    end_date="至今",
                    duration_text="3年+",
                    description="负责智能客服 Agent 编排和 MCP 工具接入服务研发。",
                ),
            ],
            educations=[
                Education(
                    school="华东师范大学",
                    major="软件工程",
                    degree="本科",
                    start_date="2016-09",
                    end_date="2020-06",
                ),
            ],
            detail_text=(
                "候选人各项条件达标，但标记为已沟通过（already_contacted=True），"
                "L1 阶段避免重复打扰。"
            ),
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_09",
        ),
        # 10. L1 Reject (d): education == "大专" < "本科"
        CandidateRecord(
            expect_id="sample_cand_10",
            job_id=job_id,
            source="demo",
            name="郑子轩",
            name_masked=mask_name("郑子轩", "sample_cand_10"),
            gender="男",
            age=28,
            years_experience=5.0,
            education="大专",
            school="上海电子信息职业技术学院",
            city="上海",
            expected_position="Python / AI 应用开发",
            salary_text="24-32K",
            salary_k_min=24.0,
            salary_k_max=32.0,
            active_status="刚刚活跃",
            apply_status="离职-随时到岗",
            already_contacted=False,
            keyword_matched="LLM 应用开发",
            skills=["Python", "FastAPI", "LangChain", "Docker", "Redis"],
            summary_text=(
                "5年 Python Web 与大模型应用对接开发经验，"
                "熟悉 FastAPI 与异步任务处理，大专学历。"
            ),
            work_experiences=[
                WorkExperience(
                    company="沪西数科",
                    title="Python 开发工程师",
                    start_date="2021-03",
                    end_date="至今",
                    duration_text="4年",
                    description="负责企业内部机器人助手接口、爬虫与 FastAPI 服务维护。",
                ),
            ],
            educations=[
                Education(
                    school="上海电子信息职业技术学院",
                    major="计算机应用技术",
                    degree="大专",
                    start_date="2016-09",
                    end_date="2019-06",
                ),
            ],
            detail_text="具备一定 Python 业务开发实战经历，但学历为大专，低于岗位最低本科要求。",
            share_url="https://www.zhipin.com/web/boss/candidate/sample_cand_10",
        ),
    ]

    return candidates


def build_demo_market_jobs(
    keyword: str = "AI Agent",
    city: str = "上海",
) -> list[MarketJobRecord]:
    """Build 12 realistic MarketJobRecord entries (20K-60K) for offline market-scan demos."""
    entries: list[tuple[str, str, str, float, float, str, str, list[str]]] = [
        (
            f"高级 {keyword} 工程师",
            "星辰智能科技",
            "35-55K·15薪",
            35.0,
            55.0,
            "5-10年",
            "硕士",
            ["Python", "AI Agent", "MCP", "LangGraph", "FastAPI", "Kubernetes"],
        ),
        (
            f"{keyword} 平台架构师",
            "云帆大模型",
            "45-60K·16薪",
            45.0,
            60.0,
            "5-10年",
            "硕士",
            ["Python", "TypeScript", "AI Agent", "MCP", "RAG", "vLLM", "Docker"],
        ),
        (
            "大模型应用开发工程师",
            "浦江金融数科",
            "28-42K·14薪",
            28.0,
            42.0,
            "3-5年",
            "本科",
            ["Python", "LLM", "RAG", "LangChain", "FastAPI", "Milvus"],
        ),
        (
            f"{keyword} 研发工程师",
            "轻舟协作软件",
            "30-45K",
            30.0,
            45.0,
            "3-5年",
            "本科",
            ["TypeScript", "Python", "AI Agent", "Function Calling", "Node.js", "React"],
        ),
        (
            "LLM 工程化与评测专家",
            "极光智能研究院",
            "35-50K·15薪",
            35.0,
            50.0,
            "5-10年",
            "硕士",
            ["Python", "LLM", "RAG", "PyTorch", "LangGraph", "SQL"],
        ),
        (
            "AI 工作流后端工程师",
            "智汇企业服务",
            "25-40K·14薪",
            25.0,
            40.0,
            "3-5年",
            "本科",
            ["Python", "FastAPI", "AI Agent", "Redis", "PostgreSQL", "Docker"],
        ),
        (
            "智能体与浏览器自动化工程师",
            "灵境自动化科技",
            "32-48K",
            32.0,
            48.0,
            "3-5年",
            "本科",
            ["Python", "TypeScript", "MCP", "Playwright", "AI Agent", "Docker"],
        ),
        (
            "大模型全栈应用工程师",
            "微澜数字创新",
            "22-35K",
            22.0,
            35.0,
            "1-3年",
            "本科",
            ["TypeScript", "React", "Python", "LLM", "Prompt Engineering"],
        ),
        (
            "AI 应用开发工程师（RAG/Agent）",
            "东海医疗AI",
            "20-30K·13薪",
            20.0,
            30.0,
            "1-3年",
            "本科",
            ["Python", "RAG", "LangChain", "FastAPI", "MySQL"],
        ),
        (
            f"资深 {keyword} 后端专家",
            "磐石云原生",
            "40-58K·15薪",
            40.0,
            58.0,
            "5-10年",
            "本科",
            ["Python", "Go", "AI Agent", "MCP", "Kubernetes", "Kafka"],
        ),
        (
            "企业级知识库与 Agent 工程师",
            "申城智造工业",
            "26-38K·14薪",
            26.0,
            38.0,
            "3-5年",
            "本科",
            ["Python", "LLM", "RAG", "Elasticsearch", "FastAPI", "Docker"],
        ),
        (
            "多智能体系统研发工程师",
            "前沿机器人实验室",
            "38-55K·16薪",
            38.0,
            55.0,
            "3-5年",
            "硕士",
            ["Python", "AI Agent", "LangGraph", "MCP", "PyTorch", "C++"],
        ),
    ]

    return [
        MarketJobRecord(
            job_name=job_name,
            company_name=company_name,
            city=city,
            salary_desc=salary_desc,
            salary_k_min=salary_k_min,
            salary_k_max=salary_k_max,
            experience=experience,
            degree=degree,
            skills=skills,
            raw={
                "source": "demo_market",
                "keyword": keyword,
                "city": city,
                "index": idx,
            },
        )
        for idx, (
            job_name,
            company_name,
            salary_desc,
            salary_k_min,
            salary_k_max,
            experience,
            degree,
            skills,
        ) in enumerate(entries, start=1)
    ]
