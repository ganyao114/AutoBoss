"""Markdown decision report generator for AutoBoss screening runs."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from autoboss.config import ProfileConfig
from autoboss.models import (
    CandidateDetailBundle,
    RunRecord,
    Tier,
    utc_now,
)

_TIER_ORDER: dict[Tier | None, int] = {
    Tier.S: 0,
    Tier.A: 1,
    Tier.B: 2,
    Tier.C: 3,
    None: 4,
}

_NEGATIVE_CJK_OR_SYMBOL_TOKENS = (
    "不是",
    "不符合",
    "未满足",
    "不满足",
    "未通过",
    "不通过",
    "缺失",
    "缺少",
    "缺乏",
    "无",
    "❌",
    "✗",
)

_POSITIVE_CJK_OR_SYMBOL_TOKENS = (
    "满足",
    "通过",
    "符合",
    "具备",
    "是",
    "✅",
    "✓",
)

_NEGATIVE_ASCII_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:no|fail|failed|false|missing)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_POSITIVE_ASCII_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:pass|passed|met|yes|true)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def _escape_md_cell(value: str) -> str:
    """Escape pipes and newlines so text renders safely inside a GFM table cell."""
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ").strip()
    if not cleaned:
        return "-"
    return cleaned.replace("|", r"\|")


def _format_number(value: float) -> str:
    """Format numeric value cleanly without trailing '.0'."""
    if value.is_integer():
        return str(int(value))
    return f"{value:.1f}"


def _format_salary_range(salary_range_k: tuple[float, float]) -> str:
    """Format a salary range in K units."""
    low, high = salary_range_k
    return f"{_format_number(low)}K - {_format_number(high)}K"


def _format_candidate_salary(bundle: CandidateDetailBundle) -> str:
    """Format expected salary from text or parsed min/max bounds."""
    candidate = bundle.candidate
    if candidate.salary_text.strip():
        return candidate.salary_text.strip()
    if candidate.salary_k_min is not None and candidate.salary_k_max is not None:
        return (
            f"{_format_number(candidate.salary_k_min)}-"
            f"{_format_number(candidate.salary_k_max)}K"
        )
    if candidate.salary_k_min is not None:
        return f"{_format_number(candidate.salary_k_min)}K+"
    if candidate.salary_k_max is not None:
        return f"<={_format_number(candidate.salary_k_max)}K"
    return "-"


def _format_years(years: float | None) -> str:
    """Format candidate years of experience."""
    if years is None:
        return "-"
    return f"{_format_number(years)}年"


def _candidate_label(bundle: CandidateDetailBundle) -> str:
    """Return privacy-safe display label combining masked name and expect_id."""
    candidate = bundle.candidate
    masked = candidate.name_masked.strip()
    if masked and masked != candidate.expect_id:
        return f"{masked} ({candidate.expect_id})"
    return candidate.expect_id


def _sort_bundles(bundles: list[CandidateDetailBundle]) -> list[CandidateDetailBundle]:
    """Sort bundles by best_score descending, then tier and expect_id."""
    return sorted(
        bundles,
        key=lambda b: (-b.best_score, _TIER_ORDER.get(b.best_tier, 4), b.candidate.expect_id),
    )


def _extract_highlights(bundle: CandidateDetailBundle) -> list[str]:
    """Pick match highlights preferring L3 over L2."""
    if bundle.l3 is not None and bundle.l3.match_highlights:
        return bundle.l3.match_highlights
    if bundle.l2 is not None and bundle.l2.match_highlights:
        return bundle.l2.match_highlights
    return []


def _extract_risks(bundle: CandidateDetailBundle) -> list[str]:
    """Pick gaps/risks preferring L3 over L2."""
    if bundle.l3 is not None and bundle.l3.gaps_or_risks:
        return bundle.l3.gaps_or_risks
    if bundle.l2 is not None and bundle.l2.gaps_or_risks:
        return bundle.l2.gaps_or_risks
    return []


def _extract_reject_reason(bundle: CandidateDetailBundle) -> str:
    """Extract rejection reason from L1, L2, or L3 if present."""
    for evaluation in (bundle.l1, bundle.l2, bundle.l3):
        if evaluation is not None and evaluation.reject_reason.strip():
            return evaluation.reject_reason.strip()
    return ""


def _key_highlight(bundle: CandidateDetailBundle) -> str:
    """Return a single concise highlight or reject reason for the comparison table."""
    highlights = _extract_highlights(bundle)
    if highlights:
        return highlights[0]
    reject_reason = _extract_reject_reason(bundle)
    if reject_reason:
        return f"淘汰: {reject_reason}"
    return "-"


def _format_share_url_cell(share_url: str) -> str:
    """Format share URL as a safe Markdown link inside a table cell."""
    cleaned = share_url.strip()
    if not cleaned:
        return "-"
    safe_url = cleaned.replace(" ", "%20").replace("|", "%7C").replace("\n", "")
    return f"[查看简历]({safe_url})"


def _is_check_passed(status_text: str) -> bool:
    """Determine whether a must-have check verdict indicates a pass."""
    cleaned = status_text.strip()
    if not cleaned:
        return False
    if any(token in cleaned for token in _NEGATIVE_CJK_OR_SYMBOL_TOKENS):
        return False
    if _NEGATIVE_ASCII_RE.search(cleaned):
        return False
    if any(token in cleaned for token in _POSITIVE_CJK_OR_SYMBOL_TOKENS):
        return True
    return _POSITIVE_ASCII_RE.search(cleaned) is not None


def _format_blockquote(text: str) -> list[str]:
    """Render text (possibly multi-line) as a GFM blockquote."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if not lines:
        return []
    return [f"> {line}" if line.strip() else ">" for line in lines]


def _render_funnel_section(run: RunRecord) -> list[str]:
    """Render funnel counters, token usage, and optional circuit breaker banner."""
    lines: list[str] = ["## 运行漏斗与成本统计", ""]
    stats = run.stats

    if stats.circuit_broken:
        reason = stats.circuit_break_reason.strip() or "检测到风控验证或异常响应，已自动暂停。"
        lines.extend(
            [
                "> [!WARNING]",
                f"> **风控熔断警告**：本次运行触发熔断并提前中止。原因：{reason}",
                "",
            ]
        )

    duration_text = "-"
    if run.ended_at is not None:
        elapsed_sec = max(0.0, (run.ended_at - run.started_at).total_seconds())
        minutes, seconds = divmod(int(elapsed_sec), 60)
        duration_text = f"{minutes}分{seconds}秒" if minutes else f"{seconds}秒"

    lines.append(
        f"- **运行 ID**：`{run.run_id}` ｜ **模式**：`{run.mode}` ｜ "
        f"**状态**：`{run.status}` ｜ **耗时**：{duration_text}"
    )
    lines.append("")

    total_tokens = stats.prompt_tokens + stats.completion_tokens
    rows = [
        ("扫描候选人总数", f"{stats.scanned}"),
        ("新增入库候选人", f"{stats.new_candidates}"),
        ("冷却期去重跳过", f"{stats.duplicates_skipped}"),
        ("L1 规则过滤通过", f"{stats.l1_passed}"),
        ("L1 规则过滤淘汰", f"{stats.l1_rejected}"),
        ("L2 初筛入围（Shortlisted）", f"{stats.l2_shortlisted}"),
        ("L2 初筛未达标（Low）", f"{stats.l2_low}"),
        ("L3 深度精评完成", f"{stats.l3_reviewed}"),
        ("异常/错误数", f"{stats.errors}"),
        ("Prompt Tokens", f"{stats.prompt_tokens:,}"),
        ("Completion Tokens", f"{stats.completion_tokens:,}"),
        ("合计 Tokens", f"{total_tokens:,}"),
    ]

    lines.extend(["| 指标 | 数值 |", "| :--- | ---: |"])
    for label, value in rows:
        lines.append(f"| {label} | {value} |")
    lines.append("")
    return lines


def _render_tier_distribution(bundles: list[CandidateDetailBundle]) -> list[str]:
    """Render S/A/B/C tier counts summary table."""
    counts = Counter(b.best_tier for b in bundles)
    total = len(bundles)
    unrated = counts.get(None, 0)

    lines = [
        "## 候选人评级分布",
        "",
        "| S 级 | A 级 | B 级 | C 级 | 未评级 | 合计 |",
        "| :---: | :---: | :---: | :---: | :---: | :---: |",
        (
            f"| {counts.get(Tier.S, 0)} | {counts.get(Tier.A, 0)} | "
            f"{counts.get(Tier.B, 0)} | {counts.get(Tier.C, 0)} | "
            f"{unrated} | {total} |"
        ),
        "",
    ]
    return lines


def _render_comparison_table(sorted_bundles: list[CandidateDetailBundle]) -> list[str]:
    """Render top candidates horizontal comparison table."""
    lines = ["## Top 候选人对比总表", ""]
    if not sorted_bundles:
        lines.extend(["> 暂无候选人记录。", ""])
        return lines

    lines.extend(
        [
            (
                "| 排名 | 候选人 | 评级 | 综合分 | 状态 | 期望薪资 | 年限 | 学历 | "
                "活跃状态 | 核心亮点 | 分享链接 |"
            ),
            "| :---: | :--- | :---: | ---: | :--- | :--- | :---: | :--- | :--- | :--- | :---: |",
        ]
    )

    for rank, bundle in enumerate(sorted_bundles, start=1):
        candidate = bundle.candidate
        tier_text = bundle.best_tier.value if bundle.best_tier is not None else "-"
        row = [
            str(rank),
            _escape_md_cell(_candidate_label(bundle)),
            _escape_md_cell(tier_text),
            f"{bundle.best_score:.1f}",
            _escape_md_cell(candidate.state.value),
            _escape_md_cell(_format_candidate_salary(bundle)),
            _escape_md_cell(_format_years(candidate.years_experience)),
            _escape_md_cell(candidate.education),
            _escape_md_cell(candidate.active_status),
            _escape_md_cell(_key_highlight(bundle)),
            _format_share_url_cell(candidate.share_url),
        ]
        lines.append("| " + " | ".join(row) + " |")

    lines.append("")
    return lines


def _render_candidate_cards(
    sorted_bundles: list[CandidateDetailBundle],
    top_detail_limit: int,
) -> list[str]:
    """Render detailed candidate cards for the top N candidates."""
    lines = ["## 重点候选人详情卡片", ""]
    limit = max(0, top_detail_limit)
    selected = sorted_bundles[:limit]

    if not selected:
        lines.extend(["> 暂无可展示的候选人详情。", ""])
        return lines

    for rank, bundle in enumerate(selected, start=1):
        candidate = bundle.candidate
        tier_text = bundle.best_tier.value if bundle.best_tier is not None else "未评级"
        title_label = _candidate_label(bundle)
        lines.append(f"### #{rank} {title_label}")
        lines.append("")

        score_parts = [f"综合 **{bundle.best_score:.1f}**"]
        if bundle.l2 is not None:
            score_parts.append(f"L2: {bundle.l2.score:.1f}")
        if bundle.l3 is not None:
            score_parts.append(f"L3: {bundle.l3.score:.1f}")
        score_summary = "（" + " / ".join(score_parts) + "）"

        edu_parts = [part for part in (candidate.education, candidate.school) if part.strip()]
        edu_text = " · ".join(edu_parts) if edu_parts else "-"

        meta_items = [
            f"**评级**：{tier_text}",
            f"**评分**：{score_summary}",
            f"**状态**：`{candidate.state.value}`",
            f"**期望薪资**：{_format_candidate_salary(bundle)}",
            f"**经验**：{_format_years(candidate.years_experience)}",
            f"**学历**：{edu_text}",
            f"**城市**：{candidate.city or '-'}",
            f"**活跃度**：{candidate.active_status or '-'}",
        ]
        lines.append("- " + " ｜ ".join(meta_items))

        if candidate.skills:
            lines.append(f"- **技能标签**：{', '.join(candidate.skills)}")
        if candidate.keyword_matched.strip():
            lines.append(f"- **命中关键词**：`{candidate.keyword_matched.strip()}`")
        if candidate.share_url.strip():
            lines.append(f"- **分享链接**：{candidate.share_url.strip()}")
        lines.append("")

        if bundle.l3 is not None and bundle.l3.must_have_checks:
            lines.append("#### Must-Have 核对清单")
            lines.append("")
            for criterion, verdict in bundle.l3.must_have_checks.items():
                mark = "x" if _is_check_passed(verdict) else " "
                lines.append(f"- [{mark}] **{criterion}**：{verdict}")
            lines.append("")

        highlights = _extract_highlights(bundle)
        if highlights:
            lines.append("#### 匹配亮点")
            lines.append("")
            for item in highlights:
                lines.append(f"- {item}")
            lines.append("")

        risks = _extract_risks(bundle)
        if risks:
            lines.append("#### 风险与差距")
            lines.append("")
            for item in risks:
                lines.append(f"- {item}")
            lines.append("")

        if bundle.l3 is not None and bundle.l3.interview_questions:
            lines.append("#### 定制面试追问")
            lines.append("")
            for idx, question in enumerate(bundle.l3.interview_questions, start=1):
                lines.append(f"{idx}. {question}")
            lines.append("")

        if bundle.l3 is not None and bundle.l3.greeting_draft.strip():
            lines.append("#### 推荐破冰话术")
            lines.append("")
            lines.extend(_format_blockquote(bundle.l3.greeting_draft.strip()))
            lines.append("")

        reasoning_entries: list[str] = []
        if bundle.l3 is not None and bundle.l3.reasoning.strip():
            reasoning_entries.append(f"- **L3 深度评语**：{bundle.l3.reasoning.strip()}")
        if bundle.l2 is not None and bundle.l2.reasoning.strip():
            reasoning_entries.append(f"- **L2 初筛评语**：{bundle.l2.reasoning.strip()}")

        l1_reject = (
            bundle.l1.reject_reason.strip()
            if bundle.l1 is not None and bundle.l1.reject_reason.strip()
            else ""
        )
        if l1_reject:
            reasoning_entries.append(f"- **L1 淘汰原因**：`{l1_reject}`")
        else:
            other_reject = _extract_reject_reason(bundle)
            if other_reject:
                reasoning_entries.append(f"- **淘汰原因**：`{other_reject}`")

        if reasoning_entries:
            lines.append("#### 评估依据与说明")
            lines.append("")
            lines.extend(reasoning_entries)
            lines.append("")

        lines.append("---")
        lines.append("")

    return lines


def render_markdown_report(
    profile: ProfileConfig,
    bundles: list[CandidateDetailBundle],
    run: RunRecord | None = None,
    *,
    top_detail_limit: int = 20,
) -> str:
    """Render a Chinese GFM Markdown decision report for screened candidates."""
    generated_at = utc_now().strftime("%Y-%m-%d %H:%M:%S UTC")
    job = profile.job
    sorted_bundles = _sort_bundles(bundles)

    lines: list[str] = [
        f"# AutoBoss 候选人筛选决策报告 — {job.title}",
        "",
        f"- **岗位 ID**：`{job.id}`",
        f"- **工作城市**：{job.city or '-'}",
        f"- **预算薪资**：{_format_salary_range(job.salary_range_k)}",
        f"- **生成时间**：{generated_at}",
        "",
    ]

    if run is not None:
        lines.extend(_render_funnel_section(run))

    lines.extend(_render_tier_distribution(sorted_bundles))
    lines.extend(_render_comparison_table(sorted_bundles))
    lines.extend(_render_candidate_cards(sorted_bundles, top_detail_limit=top_detail_limit))

    return "\n".join(lines).rstrip() + "\n"


def write_markdown_report(
    output_path: Path,
    profile: ProfileConfig,
    bundles: list[CandidateDetailBundle],
    run: RunRecord | None = None,
    *,
    top_detail_limit: int = 20,
) -> Path:
    """Render and write a UTF-8 Markdown report to disk, creating parent directories."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = render_markdown_report(
        profile,
        bundles,
        run,
        top_detail_limit=top_detail_limit,
    )
    path.write_text(content, encoding="utf-8")
    return path
