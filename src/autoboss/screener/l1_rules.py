"""L1 deterministic hard-filter rule engine (0 LLM tokens)."""

from __future__ import annotations

from autoboss.config import ProfileConfig
from autoboss.models import CandidateRecord, EvaluationResult, EvaluationStage

EDUCATION_RANK: dict[str, int] = {
    "初中": 1,
    "中专": 2,
    "高中": 2,
    "大专": 3,
    "专科": 3,
    "本科": 4,
    "硕士": 5,
    "研究生": 5,
    "MBA": 5,
    "EMBA": 5,
    "博士": 6,
}

# Sorted by descending rank then descending token length so "EMBA" matches before "MBA".
_SORTED_EDUCATION_KEYS: tuple[str, ...] = tuple(
    sorted(EDUCATION_RANK.keys(), key=lambda key: (EDUCATION_RANK[key], len(key)), reverse=True)
)


def education_rank(degree: str) -> int | None:
    """Resolve an education string into a numeric rank using EDUCATION_RANK."""
    cleaned = degree.strip()
    if not cleaned:
        return None
    if cleaned in EDUCATION_RANK:
        return EDUCATION_RANK[cleaned]
    upper = cleaned.upper()
    for key in _SORTED_EDUCATION_KEYS:
        if key.upper() in upper:
            return EDUCATION_RANK[key]
    return None


def _candidate_education_info(candidate: CandidateRecord) -> tuple[str, int | None]:
    """Return the candidate's highest recognizable education label and rank."""
    best_label = candidate.education.strip()
    best_rank = education_rank(best_label)

    for edu in candidate.educations:
        rank = education_rank(edu.degree)
        if rank is not None and (best_rank is None or rank > best_rank):
            best_rank = rank
            best_label = edu.degree.strip()

    return best_label, best_rank


class L1RuleScreener:
    """Deterministic L1 hard-rule screener configured by ProfileConfig.filter_l1."""

    def __init__(self, profile: ProfileConfig) -> None:
        self.profile = profile

    def evaluate(self, candidate: CandidateRecord) -> EvaluationResult:
        """Evaluate a single candidate against all L1 hard filters."""
        cfg = self.profile.filter_l1
        reasons: list[str] = []

        # 1. Already contacted
        if cfg.exclude_already_contacted and candidate.already_contacted:
            reasons.append("already_contacted")

        # 2. Active status exclusion
        if cfg.exclude_active_status and candidate.active_status.strip():
            active_norm = candidate.active_status.strip().lower()
            for excluded in cfg.exclude_active_status:
                excluded_norm = excluded.strip().lower()
                if excluded_norm and excluded_norm in active_norm:
                    reasons.append(f"excluded_active_status:{candidate.active_status.strip()}")
                    break

        # 3. Maximum expected salary (reject if candidate's minimum expected salary exceeds cap)
        effective_salary_min = (
            candidate.salary_k_min
            if candidate.salary_k_min is not None
            else candidate.salary_k_max
        )
        if (
            cfg.max_expected_salary_k is not None
            and effective_salary_min is not None
            and effective_salary_min > cfg.max_expected_salary_k
        ):
            reasons.append(
                f"salary_exceeded:{effective_salary_min:g}K>{cfg.max_expected_salary_k:g}K"
            )

        # 4. Minimum expected salary (reject if candidate's salary_k_max is below floor)
        if (
            cfg.min_expected_salary_k is not None
            and candidate.salary_k_max is not None
            and candidate.salary_k_max < cfg.min_expected_salary_k
        ):
            reasons.append(
                f"salary_below_min:{candidate.salary_k_max:g}K<{cfg.min_expected_salary_k:g}K"
            )

        # 5. Experience years bounds
        if (
            cfg.min_years is not None
            and candidate.years_experience is not None
            and candidate.years_experience < cfg.min_years
        ):
            reasons.append(
                f"experience_too_low:{candidate.years_experience:g}<{cfg.min_years:g}"
            )

        if (
            cfg.max_years is not None
            and candidate.years_experience is not None
            and candidate.years_experience > cfg.max_years
        ):
            reasons.append(
                f"experience_too_high:{candidate.years_experience:g}>{cfg.max_years:g}"
            )

        # 6. Maximum age
        if cfg.max_age is not None and candidate.age is not None and candidate.age > cfg.max_age:
            reasons.append(f"age_exceeded:{candidate.age}>{cfg.max_age}")

        # 7. Minimum education
        if cfg.min_education:
            required_rank = education_rank(cfg.min_education)
            cand_label, cand_rank = _candidate_education_info(candidate)
            if required_rank is not None and cand_rank is not None and cand_rank < required_rank:
                reasons.append(f"education_below_min:{cand_label}<{cfg.min_education}")

        # 8. Excluded companies (work_experiences + summary_text)
        if cfg.exclude_companies_contains:
            company_corpus_parts = [candidate.summary_text]
            for exp in candidate.work_experiences:
                company_corpus_parts.append(exp.company)
                company_corpus_parts.append(exp.description)
            company_corpus = "\n".join(part for part in company_corpus_parts if part).lower()
            for blocked in cfg.exclude_companies_contains:
                blocked_clean = blocked.strip()
                if blocked_clean and blocked_clean.lower() in company_corpus:
                    reasons.append(f"excluded_company:{blocked_clean}")

        # 9. Required any keywords (case-insensitive across skills/summary/position/experiences)
        required_keywords = [kw.strip() for kw in cfg.required_any_keywords if kw.strip()]
        if required_keywords:
            keyword_corpus_parts = [
                candidate.expected_position,
                candidate.summary_text,
                candidate.detail_text,
                " ".join(candidate.skills),
            ]
            for exp in candidate.work_experiences:
                keyword_corpus_parts.extend([exp.company, exp.title, exp.description])
            keyword_corpus = "\n".join(part for part in keyword_corpus_parts if part).lower()
            if not any(kw.lower() in keyword_corpus for kw in required_keywords):
                reasons.append(f"missing_required_keywords:{'|'.join(required_keywords)}")

        job_id = candidate.job_id or self.profile.job.id
        if reasons:
            reason_text = "; ".join(reasons)
            return EvaluationResult(
                expect_id=candidate.expect_id,
                job_id=job_id,
                stage=EvaluationStage.L1,
                passed=False,
                score=0.0,
                model="l1_rules",
                reject_reason=reason_text,
                reasoning=f"L1 规则淘汰: {reason_text}",
            )

        return EvaluationResult(
            expect_id=candidate.expect_id,
            job_id=job_id,
            stage=EvaluationStage.L1,
            passed=True,
            score=100.0,
            model="l1_rules",
            reasoning="通过全部 L1 硬性规则校验。",
        )

    def evaluate_batch(self, candidates: list[CandidateRecord]) -> list[EvaluationResult]:
        """Evaluate a list of candidates sequentially in deterministic order."""
        return [self.evaluate(candidate) for candidate in candidates]
