from __future__ import annotations

import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from coding_agent.config import settings
from coding_agent.core.enums import ReviewVerdict, Severity
from coding_agent.llm.provider import get_structured_llm
from coding_agent.schemas.execution import (
    CIRunRecord,
    CorrectionAttemptRecord,
    PRReviewRecord,
    ReviewFindingRecord,
    TestingEvidenceRecord,
    ValidationEvidenceRecord,
)
from coding_agent.schemas.planning import ImplementationPlan, RequirementInput
from coding_agent.schemas.review import IndividualReview, ReviewerFinding
from coding_agent.stages.code_review.service import consolidate_reviews


class StructuredReviewItem(BaseModel):
    severity: Literal["critical", "high", "medium", "low", "info"] = "medium"
    category: Literal[
        "correctness",
        "security",
        "performance",
        "maintainability",
        "testing",
        "style",
    ] = "correctness"
    file_path: str
    line_number: int | None = None
    title: str
    description: str
    supporting_evidence: str = ""
    recommended_correction: str = ""
    associated_acceptance_criterion: str | None = None
    confirmed: bool = True
    actionable: bool = True
    responsible_agent: Literal["coding_agent", "test_case_agent"] = "coding_agent"


class StructuredPRReviewResponse(BaseModel):
    verdict: Literal["approve", "comment", "request_changes", "block"] = "approve"
    summary: str
    findings: list[StructuredReviewItem] = Field(default_factory=list)


def run_pr_review_agent(
    *,
    jira_issue_key: str,
    requirement: RequirementInput,
    approved_plan: ImplementationPlan,
    head_commit_sha: str,
    base_commit_sha: str,
    unified_diff: str,
    modified_files: list[str],
    testing_evidence: TestingEvidenceRecord | None,
    validation_evidence: ValidationEvidenceRecord | None,
    ci_record: CIRunRecord | None,
    correction_history: list[CorrectionAttemptRecord],
    pr_number: int | None = None,
    pr_url: str | None = None,
) -> PRReviewRecord:
    """Independently review the exact published PR/commit revision and produce structured findings."""
    t0 = time.perf_counter()
    diff_excerpt = unified_diff[:18000] if len(unified_diff) > 18000 else unified_diff
    ac_text = "\n".join(
        f"AC{i}: {ac}" for i, ac in enumerate(requirement.acceptance_criteria, start=1)
    ) or "None"
    test_summary = (
        f"passed={testing_evidence.passed_tests}, failed={testing_evidence.failed_tests}, "
        f"skipped={testing_evidence.skipped_tests}, verified={testing_evidence.evidence_verified}"
        if testing_evidence
        else "No testing evidence"
    )
    val_summary = (
        f"mandatory_passed={validation_evidence.mandatory_gates_passed}, "
        f"security_findings={len(validation_evidence.security_findings)}, "
        f"secret_findings={len(validation_evidence.secret_findings)}"
        if validation_evidence
        else "No validation evidence"
    )
    ci_summary = f"{ci_record.status} ({ci_record.summary})" if ci_record else "No CI record"
    prior_corr = (
        "\n".join(
            f"- Attempt #{c.attempt_number} ({c.phase}): {', '.join(c.trigger_reasons)} -> resolved={c.resolved}"
            for c in correction_history
        )
        or "None"
    )

    prompt = f"""You are an independent Enterprise AI Pull Request Review Agent.
Review the EXACT commit revision below against the approved requirement, acceptance criteria, and evidence.

STRICT RULES:
1. Base every finding strictly on verifiable lines in the diff below. NEVER fabricate defects.
2. Distinguish confirmed defects (`confirmed=true`) from speculative/unverified observations (`confirmed=false`).
3. Only mark `actionable=true` for real defects that should trigger automated correction (severity critical/high or genuine functional/test bug).
4. Route implementation/security defects to `coding_agent` and genuine generated-test defects to `test_case_agent`.
5. If the implementation cleanly satisfies all acceptance criteria and tests pass with no real defects, return `verdict="approve"` and an empty findings list.

Jira Issue: {jira_issue_key} — {requirement.title}
PR Reference: #{pr_number if pr_number else 'local'} ({pr_url or 'pre-publication'})
Base Commit SHA: {base_commit_sha}
Reviewed Head Commit SHA: {head_commit_sha}

Acceptance Criteria:
{ac_text}

Approved Technical Approach:
{approved_plan.technical_approach}

Modified Files:
{chr(10).join(f"- {f}" for f in modified_files)}

Test Execution Evidence: {test_summary}
Validation Evidence: {val_summary}
CI Evidence: {ci_summary}

Previous Correction History:
{prior_corr}

Unified Diff (Exact Commit {head_commit_sha}):
```diff
{diff_excerpt}
```
"""

    structured_llm = get_structured_llm(StructuredPRReviewResponse)
    raw_review: StructuredPRReviewResponse = structured_llm.invoke(prompt)

    reviewer_findings: list[ReviewerFinding] = []
    structured_records: list[ReviewFindingRecord] = []

    for idx, item in enumerate(raw_review.findings, start=1):
        fid = f"PR-REV-{idx:03d}"
        is_crit_sec = item.category == "security" and item.severity == "critical" and item.confirmed
        reviewer_findings.append(
            ReviewerFinding(
                finding_id=fid,
                reviewer_id=settings.llm_provider,
                category=item.category,
                severity=Severity(item.severity),
                file_path=item.file_path,
                line_number=item.line_number,
                title=item.title,
                description=item.description,
                recommended_change=item.recommended_correction,
                evidence_ref=item.supporting_evidence or head_commit_sha,
                verified_critical_security=is_crit_sec,
            )
        )
        structured_records.append(
            ReviewFindingRecord(
                finding_id=fid,
                severity=item.severity,
                category=item.category,
                file_path=item.file_path,
                line_number=item.line_number,
                description=f"{item.title}: {item.description}" if item.title else item.description,
                supporting_evidence=item.supporting_evidence or f"commit:{head_commit_sha[:10]}",
                recommended_correction=item.recommended_correction,
                associated_acceptance_criterion=item.associated_acceptance_criterion,
                reviewed_commit_sha=head_commit_sha,
                confirmed=item.confirmed,
                actionable=item.actionable and item.confirmed,
                responsible_agent=item.responsible_agent,
                supporting_reviewers=[f"{settings.llm_provider}:{settings.llm_model}"],
            )
        )

    # Also incorporate any verified critical/high security findings from Validation Agent
    if validation_evidence:
        for s_idx, sec in enumerate(validation_evidence.security_findings, start=1):
            if sec.get("severity") in {"critical", "high"}:
                fid = f"VAL-SEC-{s_idx:03d}"
                structured_records.append(
                    ReviewFindingRecord(
                        finding_id=fid,
                        severity=sec["severity"],
                        category="security",
                        file_path=sec.get("file_path", "diff"),
                        line_number=sec.get("line_number"),
                        description=sec.get("message", "Security finding from Validation Agent"),
                        supporting_evidence="validation_agent:security_guardrails",
                        recommended_correction="Resolve security guardrail finding before approval.",
                        reviewed_commit_sha=head_commit_sha,
                        confirmed=True,
                        actionable=True,
                        responsible_agent="coding_agent",
                        supporting_reviewers=["validation_agent"],
                    )
                )

    individual = IndividualReview(
        reviewer_id=settings.llm_provider,
        model_name=settings.llm_model,
        verdict=ReviewVerdict(raw_review.verdict),
        summary=raw_review.summary,
        findings=reviewer_findings,
        duration_seconds=round(time.perf_counter() - t0, 3),
        is_mock=False,
    )
    _, _, _, _, agreement, consolidated_verdict = consolidate_reviews([individual])

    # Respect blocking security findings over permissive LLM verdict
    final_verdict = raw_review.verdict
    if any(f.severity == "critical" and f.confirmed for f in structured_records):
        final_verdict = "block"
    elif any(f.actionable and f.severity in {"critical", "high"} for f in structured_records):
        final_verdict = "request_changes"
    elif consolidated_verdict == ReviewVerdict.BLOCK:
        final_verdict = "block"

    confirmed_count = sum(1 for f in structured_records if f.confirmed)
    unverified_count = sum(1 for f in structured_records if not f.confirmed)

    return PRReviewRecord(
        review_id=f"rev-{uuid4().hex[:10]}",
        reviewed_commit_sha=head_commit_sha,
        pr_number=pr_number,
        pr_url=pr_url,
        verdict=final_verdict,  # type: ignore[arg-type]
        summary=raw_review.summary,
        findings=structured_records,
        confirmed_count=confirmed_count,
        unverified_count=unverified_count,
        published_to_pr=False,
        reviewer_models=[f"{settings.llm_provider}:{settings.llm_model}"],
        agreement_ratio=agreement.agreement_ratio,
        duration_seconds=round(time.perf_counter() - t0, 3),
        stale=False,
    )
