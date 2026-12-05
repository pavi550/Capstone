from typing import Literal

from pydantic import BaseModel, Field

from coding_agent.core.enums import ReviewVerdict, Severity
from coding_agent.core.metrics import ReviewMetrics
from coding_agent.schemas.planning import ImplementationPlan, RequirementInput

REVIEW_SCHEMA_VERSION = "1.0.0"


class ReviewerFinding(BaseModel):
    finding_id: str
    reviewer_id: str
    category: Literal[
        "correctness",
        "security",
        "performance",
        "maintainability",
        "testing",
        "style",
    ]
    severity: Severity
    file_path: str
    line_number: int | None = Field(default=None, ge=1)
    title: str
    description: str
    recommended_change: str = ""
    evidence_ref: str | None = None
    verified_critical_security: bool = False


class IndividualReview(BaseModel):
    reviewer_id: Literal["gpt", "claude", "gemini"] | str
    model_name: str
    verdict: ReviewVerdict
    summary: str
    findings: list[ReviewerFinding] = Field(default_factory=list)
    duration_seconds: float = Field(default=0.0, ge=0.0)
    is_mock: bool = False


class ConsolidatedFinding(BaseModel):
    consolidated_id: str
    category: str
    severity: Severity
    file_path: str
    line_number: int | None = Field(default=None, ge=1)
    title: str
    description: str
    recommended_change: str = ""
    supporting_reviewers: list[str] = Field(default_factory=list)
    dissenting_reviewers: list[str] = Field(default_factory=list)
    consensus_type: Literal["unanimous", "majority", "minority_preserved_security", "conflicting"]
    verified_critical_security: bool = False
    evidence_references: list[str] = Field(default_factory=list)


class ReviewerAgreement(BaseModel):
    total_unique_findings: int = Field(default=0, ge=0)
    consensus_count: int = Field(default=0, ge=0)
    conflicting_count: int = Field(default=0, ge=0)
    agreement_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    aggregation_strategy: Literal[
        "independent_parallel",
        "majority_vote",
        "weighted_vote",
        "consensus",
        "judge_adjudication",
    ] = "majority_vote"


class CodeReviewInput(BaseModel):
    schema_version: str = REVIEW_SCHEMA_VERSION
    requirement: RequirementInput
    approved_plan: ImplementationPlan
    repository_context_summary: str = ""
    unified_diff: str = ""
    implementation_artifact_id: str
    testing_artifact_id: str | None = None
    quality_artifact_id: str | None = None
    testing_passed: bool | None = None
    verified_critical_security_findings: list[str] = Field(default_factory=list)
    review_policy: dict[str, str | float | bool] = Field(default_factory=dict)
    phase: Literal["initial", "consolidated"] = "consolidated"
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class CodeReviewOutput(BaseModel):
    schema_version: str = REVIEW_SCHEMA_VERSION
    phase: Literal["initial", "consolidated"] = "consolidated"
    gpt_review: IndividualReview | None = None
    claude_review: IndividualReview | None = None
    gemini_review: IndividualReview | None = None
    normalized_findings: list[ReviewerFinding] = Field(default_factory=list)
    consolidated_findings: list[ConsolidatedFinding] = Field(default_factory=list)
    consensus_findings: list[ConsolidatedFinding] = Field(default_factory=list)
    conflicting_findings: list[ConsolidatedFinding] = Field(default_factory=list)
    agreement: ReviewerAgreement = Field(default_factory=ReviewerAgreement)
    severity_counts: dict[str, int] = Field(default_factory=dict)
    recommended_changes: list[str] = Field(default_factory=list)
    verdict: ReviewVerdict = ReviewVerdict.COMMENT
    code_modified: bool = False
    evidence_references: list[str] = Field(default_factory=list)
    metrics: ReviewMetrics = Field(default_factory=ReviewMetrics)
    is_mock: bool = False
