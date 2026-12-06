from typing import Literal

from pydantic import BaseModel, Field

from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import ExecutionMode, QualityGateOutcome, StageId, StageStatus
from coding_agent.core.execution_context import WorkspaceRef
from coding_agent.schemas.planning import (
    ApprovalState,
    ImplementationPlan,
    JiraTicketRef,
    RequirementAnalysis,
    RequirementInput,
    TaskBreakdown,
)

WORKFLOW_SCHEMA_VERSION = "1.0.0"


class PlanningStageInput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    requirement: RequirementInput
    jira_ticket: JiraTicketRef | None = None
    repository_knowledge_ref: str | None = None
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class PlanningStageOutput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    requirement: RequirementInput
    jira_ticket: JiraTicketRef | None = None
    analysis: RequirementAnalysis
    breakdown: TaskBreakdown
    plan: ImplementationPlan
    approval: ApprovalState = Field(default_factory=ApprovalState)
    requirement_traceability: dict[str, list[str]] = Field(default_factory=dict)
    is_mock: bool = False


class RepositoryContextInput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    requirement: RequirementInput
    target_repository_path: str = "repos/spring-petclinic"
    force_refresh: bool = False
    include_github_context: bool = False
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class RepositoryContextOutput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    target_repository: str
    baseline_commit: str = "unknown"
    working_tree_fingerprint: str = "unknown"
    cache_hit: bool = False
    total_files_indexed: int = 0
    source_files_indexed: int = 0
    test_files_indexed: int = 0
    test_methods_indexed: int = 0
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    build_systems: list[str] = Field(default_factory=list)
    relevant_source_files: list[str] = Field(default_factory=list)
    relevant_test_files: list[str] = Field(default_factory=list)
    coding_standards: list[str] = Field(default_factory=list)
    knowledge_base_cache_path: str | None = None
    github_status: str = "unavailable"
    github_sync_status: str = "unknown"
    github_context: dict | None = None
    summary: str = ""
    warnings: list[str] = Field(default_factory=list)
    is_mock: bool = False


class PlanValidationInput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    requirement: RequirementInput
    plan: ImplementationPlan
    repository_context: RepositoryContextOutput
    approval: ApprovalState
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class PlanValidationOutput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    valid: bool
    plan_approved: bool
    implementation_authorized: bool
    validated_target_files: list[str] = Field(default_factory=list)
    missing_context_items: list[str] = Field(default_factory=list)
    guardrail_checks: dict[str, bool] = Field(default_factory=dict)
    summary: str = ""
    is_mock: bool = False


class FinalApprovalInput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    requirement_title: str
    quality_gate_outcome: QualityGateOutcome
    overall_score: float | None = None
    hard_gate_failures: list[str] = Field(default_factory=list)
    review_verdict: str = "comment"
    reviewer: str | None = None
    decision: Literal["pending", "approved", "rejected"] = "pending"
    feedback: str = ""
    upstream_contains_mock: bool = False
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class FinalApprovalOutput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    decision: Literal["pending", "approved", "rejected", "blocked_mock"]
    production_delivery_authorized: bool = False
    reviewer: str | None = None
    feedback: str = ""
    blocking_reasons: list[str] = Field(default_factory=list)
    is_mock: bool = False


class DeliveryInput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    jira_issue_key: str | None = None
    implementation_artifact_id: str
    workspace: WorkspaceRef
    final_approval: FinalApprovalOutput
    quality_gate_outcome: QualityGateOutcome
    dry_run: bool = True
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class DeliveryOutput(BaseModel):
    schema_version: str = WORKFLOW_SCHEMA_VERSION
    delivered: bool = False
    dry_run: bool = True
    branch_name: str | None = None
    pull_request_url: str | None = None
    jira_updated: bool = False
    definition_of_done_satisfied: bool = False
    blocking_reasons: list[str] = Field(default_factory=list)
    summary: str = ""
    is_mock: bool = False


class WorkflowRunRequest(BaseModel):
    requirement: RequirementInput
    jira_issue_key: str | None = None
    execution_mode: ExecutionMode = ExecutionMode.MOCK
    stage_variants: dict[str, str] = Field(default_factory=dict)
    auto_approve_in_mock: bool = True
    target_repository: str = "repos/spring-petclinic"
    baseline_commit: str = "mock-baseline-cp3"


class WorkflowRunResult(BaseModel):
    run_id: str
    thread_id: str
    execution_mode: ExecutionMode
    status: StageStatus
    stage_statuses: dict[StageId, StageStatus] = Field(default_factory=dict)
    artifacts: list[ArtifactReference] = Field(default_factory=list)
    quality_gate_outcome: QualityGateOutcome = QualityGateOutcome.INCOMPLETE
    definition_of_done_satisfied: bool = False
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    total_execution_seconds: float = 0.0
