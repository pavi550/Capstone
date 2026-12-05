from collections import defaultdict

from coding_agent.core.enums import ReviewVerdict, Severity
from coding_agent.schemas.review import (
    ConsolidatedFinding,
    IndividualReview,
    ReviewerAgreement,
    ReviewerFinding,
)

_SEVERITY_ORDER = {
    Severity.CRITICAL: 4,
    Severity.HIGH: 3,
    Severity.MEDIUM: 2,
    Severity.LOW: 1,
    Severity.INFO: 0,
}


def consolidate_reviews(
    reviews: list[IndividualReview],
    *,
    strategy: str = "majority_vote",
    verified_critical_security_ids: list[str] | None = None,
) -> tuple[
    list[ReviewerFinding],
    list[ConsolidatedFinding],
    list[ConsolidatedFinding],
    list[ConsolidatedFinding],
    ReviewerAgreement,
    ReviewVerdict,
]:
    """Deterministically deduplicate and aggregate multi-LLM code reviews.

    Governance invariant: a majority vote NEVER suppresses a verified critical
    security finding.
    """
    verified_ids = set(verified_critical_security_ids or [])
    all_reviewers = [review.reviewer_id for review in reviews]
    normalized: list[ReviewerFinding] = []
    grouped: dict[tuple[str, int | None, str], list[ReviewerFinding]] = defaultdict(list)

    for review in reviews:
        for finding in review.findings:
            normalized.append(finding)
            key = (finding.file_path, finding.line_number, finding.category)
            grouped[key].append(finding)

    consolidated: list[ConsolidatedFinding] = []
    consensus: list[ConsolidatedFinding] = []
    conflicting: list[ConsolidatedFinding] = []
    total_reviewers = max(len(all_reviewers), 1)
    majority_threshold = (total_reviewers // 2) + 1

    for idx, ((file_path, line_number, category), group) in enumerate(sorted(grouped.items()), start=1):
        supporters = sorted({f.reviewer_id for f in group})
        dissenters = [r for r in all_reviewers if r not in supporters]
        highest = max(group, key=lambda f: _SEVERITY_ORDER[f.severity])
        is_verified_critical = any(
            f.verified_critical_security or f.finding_id in verified_ids for f in group
        )

        if len(supporters) == total_reviewers:
            consensus_type = "unanimous"
        elif len(supporters) >= majority_threshold:
            consensus_type = "majority"
        elif is_verified_critical:
            # Critical security governance rule: never dismiss by majority vote.
            consensus_type = "minority_preserved_security"
        else:
            consensus_type = "conflicting"

        entry = ConsolidatedFinding(
            consolidated_id=f"REV-{idx:03d}",
            category=category,
            severity=Severity.CRITICAL if is_verified_critical else highest.severity,
            file_path=file_path,
            line_number=line_number,
            title=highest.title,
            description=highest.description,
            recommended_change=highest.recommended_change,
            supporting_reviewers=supporters,
            dissenting_reviewers=dissenters,
            consensus_type=consensus_type,
            verified_critical_security=is_verified_critical,
            evidence_references=[f.evidence_ref for f in group if f.evidence_ref],
        )
        consolidated.append(entry)
        if consensus_type in {"unanimous", "majority", "minority_preserved_security"}:
            consensus.append(entry)
        else:
            conflicting.append(entry)

    total_unique = len(consolidated)
    agreement_ratio = round(len(consensus) / total_unique, 4) if total_unique else 1.0
    agreement = ReviewerAgreement(
        total_unique_findings=total_unique,
        consensus_count=len(consensus),
        conflicting_count=len(conflicting),
        agreement_ratio=agreement_ratio,
        aggregation_strategy=strategy,  # type: ignore[arg-type]
    )

    if any(f.verified_critical_security or f.severity == Severity.CRITICAL for f in consolidated):
        verdict = ReviewVerdict.BLOCK
    elif any(f.severity == Severity.HIGH for f in consensus):
        verdict = ReviewVerdict.REQUEST_CHANGES
    elif consensus:
        verdict = ReviewVerdict.COMMENT
    else:
        verdict = ReviewVerdict.APPROVE

    return normalized, consolidated, consensus, conflicting, agreement, verdict
