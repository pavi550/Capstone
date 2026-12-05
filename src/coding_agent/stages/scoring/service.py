from pathlib import Path
from typing import Any

import yaml

from coding_agent.config import REPO_ROOT
from coding_agent.core.enums import DataProvenance, QualityGateOutcome
from coding_agent.core.metrics import ScoringMetrics
from coding_agent.schemas.scoring import (
    DimensionScore,
    ProductivityComparison,
    ScoringInput,
    ScoringOutput,
)

DEFAULT_WEIGHTS: dict[str, float] = {
    "functional_completeness": 25.0,
    "testing": 20.0,
    "code_quality": 20.0,
    "security": 15.0,
    "maintainability": 10.0,
    "code_review": 10.0,
}

DEFAULT_QUALITY_GATE: dict[str, Any] = {
    "minimum_overall_score": 80.0,
    "block_on_verified_critical_security_findings": True,
    "block_on_required_test_failure": True,
    "require_human_approval": True,
}


def load_scoring_policy(policy_ref: str = "configs/scoring.yaml") -> tuple[dict[str, float], dict[str, Any]]:
    path = Path(policy_ref)
    if not path.is_absolute():
        path = REPO_ROOT / path
    if not path.is_file():
        return dict(DEFAULT_WEIGHTS), dict(DEFAULT_QUALITY_GATE)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    weights = {**DEFAULT_WEIGHTS, **{k: float(v) for k, v in (raw.get("scoring") or {}).items()}}
    gates = {**DEFAULT_QUALITY_GATE, **(raw.get("quality_gate") or {})}
    return weights, gates


def evaluate_scoring(validated_input: ScoringInput, *, is_mock: bool) -> ScoringOutput:
    weights, gates = load_scoring_policy(validated_input.scoring_config_ref)
    provenance = DataProvenance.MOCK if (is_mock or validated_input.upstream_contains_mock) else DataProvenance.MEASURED

    def make_dim(name: str, score: float | None, explanation: str) -> DimensionScore:
        weight = weights[name]
        if score is None:
            return DimensionScore(
                dimension=name,
                weight=weight,
                score=None,
                weighted_contribution=None,
                provenance=DataProvenance.UNAVAILABLE,
                explanation=f"Unavailable: {explanation}",
            )
        clamped = round(max(0.0, min(100.0, score)), 2)
        return DimensionScore(
            dimension=name,
            weight=weight,
            score=clamped,
            weighted_contribution=round(clamped * (weight / 100.0), 2),
            provenance=provenance,
            explanation=explanation,
        )

    func_score = (
        validated_input.functional_completeness_ratio * 100.0
        if validated_input.functional_completeness_ratio is not None
        else None
    )
    functional_dim = make_dim(
        "functional_completeness",
        func_score,
        "Measured requirement-to-change coverage." if func_score is not None else "Missing functional completeness measurement.",
    )

    if validated_input.tests_total is not None and validated_input.tests_total > 0 and validated_input.tests_passed is not None:
        pass_ratio = (validated_input.tests_passed / validated_input.tests_total) * 100.0
        cov = validated_input.line_coverage_percent
        test_score = (0.7 * pass_ratio + 0.3 * cov) if cov is not None else pass_ratio
        test_expl = f"{validated_input.tests_passed}/{validated_input.tests_total} tests passed."
    else:
        test_score = None
        test_expl = "No test execution metrics supplied."
    testing_dim = make_dim("testing", test_score, test_expl)

    if validated_input.new_quality_violations is not None:
        qual_score = max(0.0, 100.0 - validated_input.new_quality_violations * 10.0)
        qual_expl = f"{validated_input.new_quality_violations} newly introduced quality violations."
    else:
        qual_score = None
        qual_expl = "Missing static analysis metrics."
    quality_dim = make_dim("code_quality", qual_score, qual_expl)

    sec_score = max(
        0.0,
        100.0
        - validated_input.verified_critical_security_findings * 60.0
        - validated_input.high_security_findings * 25.0,
    )
    security_dim = make_dim(
        "security",
        sec_score,
        f"{validated_input.verified_critical_security_findings} verified critical, "
        f"{validated_input.high_security_findings} high security findings.",
    )

    if validated_input.maintainability_violations is not None:
        maint_score = max(0.0, 100.0 - validated_input.maintainability_violations * 8.0)
        maint_expl = f"{validated_input.maintainability_violations} maintainability findings."
    else:
        maint_score = None
        maint_expl = "Missing maintainability metrics."
    maint_dim = make_dim("maintainability", maint_score, maint_expl)

    if validated_input.reviewer_agreement_ratio is not None:
        rev_score = max(
            0.0,
            validated_input.reviewer_agreement_ratio * 100.0
            - validated_input.review_blocking_findings * 25.0,
        )
        rev_expl = (
            f"Reviewer agreement {validated_input.reviewer_agreement_ratio:.2f}; "
            f"{validated_input.review_blocking_findings} blocking findings."
        )
    else:
        rev_score = None
        rev_expl = "Missing code review agreement metrics."
    review_dim = make_dim("code_review", rev_score, rev_expl)

    dims = [functional_dim, testing_dim, quality_dim, security_dim, maint_dim, review_dim]
    available_weight = sum(d.weight for d in dims if d.score is not None)
    if available_weight == 100.0:
        overall_score: float | None = round(sum(d.weighted_contribution or 0.0 for d in dims), 2)
    elif available_weight > 0:
        # Partial measurements stay explicitly tracked; normalize only over available weight while flagging incomplete.
        overall_score = round(
            sum((d.score or 0.0) * d.weight for d in dims if d.score is not None) / available_weight,
            2,
        )
    else:
        overall_score = None

    hard_failures: list[str] = []
    if gates.get("block_on_verified_critical_security_findings", True) and validated_input.verified_critical_security_findings > 0:
        hard_failures.append(
            f"Verified critical security findings present ({validated_input.verified_critical_security_findings})."
        )
    if gates.get("block_on_required_test_failure", True) and (validated_input.tests_failed or 0) > 0:
        hard_failures.append(f"Required tests failed ({validated_input.tests_failed}).")
    if gates.get("require_human_approval", True) and not validated_input.human_plan_approved:
        hard_failures.append("Required human plan approval is missing.")
    min_score = float(gates.get("minimum_overall_score", 80.0))
    if overall_score is not None and overall_score < min_score:
        hard_failures.append(f"Overall weighted score {overall_score} is below minimum {min_score}.")

    if is_mock or validated_input.upstream_contains_mock:
        outcome = QualityGateOutcome.BLOCKED_MOCK
        hard_failures.append("Mock execution artifacts cannot satisfy a production quality gate.")
    elif hard_failures:
        outcome = QualityGateOutcome.FAILED
    elif available_weight < 100.0:
        outcome = QualityGateOutcome.INCOMPLETE
    else:
        outcome = QualityGateOutcome.PASSED

    manual_total = validated_input.manual_baseline.manual_duration_seconds
    ai_total = validated_input.total_automated_seconds + validated_input.total_human_seconds
    savings = (
        round((manual_total - ai_total) / manual_total, 4)
        if manual_total and manual_total > 0
        else None
    )
    productivity = ProductivityComparison(
        comparison_mode="agentic_ai_sdlc",
        total_automated_seconds=validated_input.total_automated_seconds,
        total_human_seconds=validated_input.total_human_seconds,
        estimated_total_cost_usd=validated_input.estimated_cost_usd,
        time_savings_ratio=savings,
        provenance=provenance if savings is not None else DataProvenance.UNAVAILABLE,
    )

    evidence_refs = [
        ref
        for ref in (
            validated_input.implementation_artifact_id,
            validated_input.testing_artifact_id,
            validated_input.quality_artifact_id,
            validated_input.review_artifact_id,
        )
        if ref
    ]
    explanation = (
        f"Deterministic weighted score={overall_score} (provisional weights); "
        f"quality_gate={outcome.value}."
    )
    return ScoringOutput(
        functional_completeness=functional_dim,
        testing=testing_dim,
        code_quality=quality_dim,
        security=security_dim,
        maintainability=maint_dim,
        code_review=review_dim,
        overall_weighted_score=overall_score,
        weights_provisional=True,
        hard_gate_failures=hard_failures,
        quality_gate_outcome=outcome,
        productivity=productivity,
        qualitative_assessments=list(validated_input.qualitative_notes),
        scoring_explanation=explanation,
        evidence_references=evidence_refs,
        metrics=ScoringMetrics(
            overall_score=overall_score,
            dimension_scores={d.dimension: d.score for d in dims},
            quality_gate_status=outcome.value,
            time_savings_ratio=savings,
        ),
        is_mock=is_mock or validated_input.upstream_contains_mock,
    )
