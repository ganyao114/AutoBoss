"""CSV wide-table exporter for AutoBoss screening results."""

from __future__ import annotations

import csv
from pathlib import Path

from autoboss.models import CandidateDetailBundle, Tier

CSV_COLUMNS: tuple[str, ...] = (
    "expect_id",
    "name_masked",
    "state",
    "best_tier",
    "best_score",
    "l2_score",
    "l3_score",
    "salary_text",
    "years_experience",
    "education",
    "school",
    "city",
    "active_status",
    "keyword_matched",
    "skills",
    "match_highlights",
    "gaps_or_risks",
    "interview_questions",
    "greeting_draft",
    "share_url",
    "reject_reason",
    "updated_at",
)

_TIER_ORDER: dict[Tier | None, int] = {
    Tier.S: 0,
    Tier.A: 1,
    Tier.B: 2,
    Tier.C: 3,
    None: 4,
}


def _format_score(score: float) -> str:
    """Format score to one decimal place."""
    return f"{score:.1f}"


def _format_years(years: float | None) -> str:
    """Format years of experience cleanly or return empty string."""
    if years is None:
        return ""
    if years.is_integer():
        return str(int(years))
    return f"{years:.1f}"


def _extract_highlights(bundle: CandidateDetailBundle) -> list[str]:
    if bundle.l3 is not None and bundle.l3.match_highlights:
        return bundle.l3.match_highlights
    if bundle.l2 is not None and bundle.l2.match_highlights:
        return bundle.l2.match_highlights
    return []


def _extract_risks(bundle: CandidateDetailBundle) -> list[str]:
    if bundle.l3 is not None and bundle.l3.gaps_or_risks:
        return bundle.l3.gaps_or_risks
    if bundle.l2 is not None and bundle.l2.gaps_or_risks:
        return bundle.l2.gaps_or_risks
    return []


def _extract_reject_reason(bundle: CandidateDetailBundle) -> str:
    for evaluation in (bundle.l1, bundle.l2, bundle.l3):
        if evaluation is not None and evaluation.reject_reason.strip():
            return evaluation.reject_reason.strip()
    return ""


def _bundle_to_row(bundle: CandidateDetailBundle) -> dict[str, str]:
    """Convert a CandidateDetailBundle to a flat CSV row dictionary."""
    candidate = bundle.candidate
    return {
        "expect_id": candidate.expect_id,
        "name_masked": candidate.name_masked,
        "state": candidate.state.value,
        "best_tier": bundle.best_tier.value if bundle.best_tier is not None else "",
        "best_score": _format_score(bundle.best_score),
        "l2_score": _format_score(bundle.l2.score) if bundle.l2 is not None else "",
        "l3_score": _format_score(bundle.l3.score) if bundle.l3 is not None else "",
        "salary_text": candidate.salary_text,
        "years_experience": _format_years(candidate.years_experience),
        "education": candidate.education,
        "school": candidate.school,
        "city": candidate.city,
        "active_status": candidate.active_status,
        "keyword_matched": candidate.keyword_matched,
        "skills": "; ".join(candidate.skills),
        "match_highlights": "; ".join(_extract_highlights(bundle)),
        "gaps_or_risks": "; ".join(_extract_risks(bundle)),
        "interview_questions": (
            "; ".join(bundle.l3.interview_questions) if bundle.l3 is not None else ""
        ),
        "greeting_draft": bundle.l3.greeting_draft if bundle.l3 is not None else "",
        "share_url": candidate.share_url,
        "reject_reason": _extract_reject_reason(bundle),
        "updated_at": candidate.updated_at.isoformat(),
    }


def export_candidates_csv(
    output_path: Path,
    bundles: list[CandidateDetailBundle],
) -> Path:
    """Export candidates to an Excel-friendly UTF-8 BOM CSV file."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    sorted_bundles = sorted(
        bundles,
        key=lambda b: (-b.best_score, _TIER_ORDER.get(b.best_tier, 4), b.candidate.expect_id),
    )

    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(CSV_COLUMNS))
        writer.writeheader()
        for bundle in sorted_bundles:
            writer.writerow(_bundle_to_row(bundle))

    return path
