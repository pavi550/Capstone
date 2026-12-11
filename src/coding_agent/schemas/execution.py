from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from coding_agent.schemas.planning import (
    ImplementationPlan,
    JiraTicketRef,
    PlanningResult,
    RequirementInput,
    TaskBreakdown,
)

EXECUTION_SCHEMA_VERSION = "1.2.0"

TestingMode = Literal["basic", "standard", "full"]

_SECRET_PATTERNS = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|ATATT[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{30,})"
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def compute_plan_digest(
    requirement: RequirementInput | dict[str, Any],
    plan: ImplementationPlan | dict[str, Any],
    breakdown: TaskBreakdown | dict[str, Any] | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest of the approved implementation plan."""
    req_data = requirement.model_dump(mode="json") if isinstance(requirement, BaseModel) else requirement
    plan_data = plan.model_dump(mode="json") if isinstance(plan, BaseModel) else plan
    bd_data = (
        breakdown.model_dump(mode="json")
        if isinstance(breakdown, BaseModel)
        else (breakdown or {})
    )
    canonical = json.dumps(
        {
            "requirement": {
                "title": req_data.get("title", ""),
                "description": req_data.get("description", ""),
                "acceptance_criteria": req_data.get("acceptance_criteria", []),
                "testing_criteria": req_data.get("testing_criteria", []),
            },
            "plan": plan_data,
            "breakdown": bd_data,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ExecutionStageName(StrEnum):
    REQUIREMENT_ANALYSIS = "requirement_analysis"
    IMPLEMENTATION_PLAN = "implementation_plan"
    PLAN_APPROVAL = "plan_approval"
    GO_INITIATION = "go_initiation"
    BRANCH_CREATION = "branch_creation"
    CODING_AGENT = "coding_agent"
    TEST_CASE_AGENT = "test_case_agent"
    CODE_TEST_INTEGRATION = "code_test_integration"
    TESTING_AGENT = "testing_agent"
    VALIDATION_AGENT = "validation_agent"
    GIT_COMMIT = "git_commit"
    GIT_PUSH = "git_push"
    PR_CREATION = "pr_creation"
    CI_VERIFICATION = "ci_verification"
    REVIEW_AGENT = "review_agent"
    REVIEW_CORRECTION = "review_correction"
    HUMAN_APPROVAL = "human_approval"
    DEV_VALIDATION = "dev_validation"
    SCORING_REPORTING = "scoring_reporting"


ALL_EXECUTION_STAGES: tuple[ExecutionStageName, ...] = tuple(ExecutionStageName)

CONDITIONAL_STAGES: frozenset[ExecutionStageName] = frozenset(
    {
        ExecutionStageName.REVIEW_CORRECTION,
    }
)

STAGE_DISPLAY_LABELS: dict[ExecutionStageName, str] = {
    ExecutionStageName.REQUIREMENT_ANALYSIS: "1. Requirement Analysis",
    ExecutionStageName.IMPLEMENTATION_PLAN: "2. Implementation Plan Generation",
    ExecutionStageName.PLAN_APPROVAL: "3. Implementation Plan Approval",
    ExecutionStageName.GO_INITIATION: "4. GO / Execution Initiation",
    ExecutionStageName.BRANCH_CREATION: "5. Git Feature Branch Creation",
    ExecutionStageName.CODING_AGENT: "6. Coding Agent",
    ExecutionStageName.TEST_CASE_AGENT: "7. Test Case Agent",
    ExecutionStageName.CODE_TEST_INTEGRATION: "8. Code & Test Integration",
    ExecutionStageName.TESTING_AGENT: "9. Testing Agent",
    ExecutionStageName.VALIDATION_AGENT: "10. Validation Agent",
    ExecutionStageName.GIT_COMMIT: "11. Git Commit",
    ExecutionStageName.GIT_PUSH: "12. Git Push",
    ExecutionStageName.PR_CREATION: "13. Pull Request Creation",
    ExecutionStageName.CI_VERIFICATION: "14. CI Verification",
    ExecutionStageName.REVIEW_AGENT: "15. Review Agent",
    ExecutionStageName.REVIEW_CORRECTION: "16. Correction Cycle",
    ExecutionStageName.HUMAN_APPROVAL: "17. Human Review & Approval",
    ExecutionStageName.DEV_VALIDATION: "18. DEV Validation",
    ExecutionStageName.SCORING_REPORTING: "19. Scoring & Reporting",
}


class ExecutionRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    RETRYING = "retrying"
    AWAITING_AUTHORIZATION = "awaiting_authorization"
    AWAITING_HUMAN_APPROVAL = "awaiting_human_approval"
    CHANGES_REQUESTED = "changes_requested"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


TERMINAL_RUN_STATUSES: frozenset[str] = frozenset(
    {
        ExecutionRunStatus.COMPLETED.value,
        ExecutionRunStatus.FAILED.value,
        ExecutionRunStatus.BLOCKED.value,
        ExecutionRunStatus.REJECTED.value,
        ExecutionRunStatus.CANCELLED.value,
    }
)


class ExecutionStageStatus(StrEnum):
    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    AWAITING_AUTHORIZATION = "awaiting_authorization"
    AWAITING_HUMAN_APPROVAL = "awaiting_human_approval"
    INTERRUPTED = "interrupted"
    SKIPPED = "skipped"
    NOT_APPLICABLE = "not_applicable"
    CANCELLED = "cancelled"


class TargetRepoConfig(BaseModel):
    """Configurable target application repository identity (separate from Capstone framework)."""

    repo_url: str = ""
    local_path: str = "repos/spring-petclinic"
    base_branch: str = "main"
    git_remote: str = "origin"
    branch_naming_template: str = "feature/{jira_issue_key}"
    commit_message_template: str = "{jira_issue_key}: {summary}"
    pr_title_template: str = "{jira_issue_key}: {summary}"
    github_owner: str = ""
    github_repo: str = ""
    commit_author_name: str = ""
    commit_author_email: str = ""
    draft_pr: bool = False
    pr_labels: list[str] = Field(default_factory=list)
    test_runner: Literal["auto", "maven", "gradle", "pytest"] = "auto"

    @field_validator("repo_url", "local_path", "commit_author_name", "commit_author_email")
    @classmethod
    def reject_embedded_secrets(cls, value: str) -> str:
        if value and _SECRET_PATTERNS.search(value):
            raise ValueError("Credentials must not be embedded in TargetRepoConfig.")
        return value


class ExecutionAuthorization(BaseModel):
    """Explicit per-run authorization flags for external write actions."""

    authorize_branch_push: bool = False
    authorize_pr_creation: bool = False
    authorize_pr_review_comments: bool = False
    authorize_dev_validation: bool = False
    authorized_by: str | None = None
    authorized_at: str | None = None


class ExecutionStartRequest(BaseModel):
    """Payload sent when the user clicks GO after approving an implementation plan."""

    planning_result: PlanningResult
    plan_digest: str | None = None
    jira_issue_key: str | None = None
    jira_issue_url: str | None = None
    jira_actual_status: str | None = None
    target_repo: TargetRepoConfig | None = None
    authorization: ExecutionAuthorization = Field(default_factory=ExecutionAuthorization)
    max_correction_attempts: int | None = Field(default=None, ge=0, le=10)
    idempotency_key: str | None = None
    async_execution: bool = True
    allow_local_offline_ci_fallback: bool = True
    require_remote_ci: bool | None = None
    required_ci_checks: list[str] = Field(default_factory=list)
    permitted_skipped_ci_checks: list[str] = Field(default_factory=list)
    continue_on_test_validation_failure: bool = False
    skip_testing: bool | None = None
    skip_validation: bool | None = None
    skip_testing_and_validation: bool = False
    testing_mode: TestingMode = "basic"
    supersede_skipped_run: bool = False
    ci_remediation_mode: Literal["user_triggered", "automatic"] = "automatic"
    max_ci_remediation_attempts: int = Field(default=3, ge=1, le=10)

    @model_validator(mode="after")
    def _normalize_skip_flags(self) -> ExecutionStartRequest:
        """Keep independent skip_testing / skip_validation synchronized with legacy skip_testing_and_validation."""
        if self.skip_testing is None:
            self.skip_testing = bool(self.skip_testing_and_validation)
        if self.skip_validation is None:
            self.skip_validation = bool(self.skip_testing_and_validation)
        self.skip_testing_and_validation = bool(self.skip_testing and self.skip_validation)
        return self


class ExecutionAuthorizeRequest(BaseModel):
    authorize_branch_push: bool = True
    authorize_pr_creation: bool = True
    authorize_pr_review_comments: bool = False
    authorize_dev_validation: bool = False
    authorized_by: str = "operator"


class CIRemediationRequest(BaseModel):
    action: Literal["analyse", "fix", "retry_ci", "cancel"]
    user_instructions: str = ""
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    operator: str = "operator"
    async_execution: bool = True
    authorize_branch_push: bool | None = None
    authorize_pr_creation: bool | None = None


class ExecutionResumeRequest(BaseModel):
    """Payload to resume an existing paused, failed, blocked, or interrupted execution."""

    skip_testing: bool = False
    skip_validation: bool | None = None
    testing_mode: TestingMode | None = None
    fix_and_retry: bool = False
    extra_correction_attempts: int = Field(default=0, ge=0, le=3)
    operator: str = "operator"
    async_execution: bool = True


class RunFullRegressionRequest(BaseModel):
    """Optional on-demand full regression run on an existing execution workspace."""

    operator: str = "operator"
    async_execution: bool = False


class ExecutionCancelRequest(BaseModel):
    """Payload to cancel an existing execution and release branch ownership after worker termination."""

    reason: str = "Execution cancelled by user."
    operator: str = "operator"
    wait_timeout_seconds: float = Field(default=15.0, ge=0.5, le=60.0)


class ExecutionCancelAndRestartRequest(BaseModel):
    """Payload to cancel an existing execution, release branch ownership, and start a fresh execution."""

    operator: str = "operator"
    reason: str = "Cancelled by user to start a fresh execution."
    planning_result: PlanningResult | None = None
    target_repo: TargetRepoConfig | None = None
    authorization: ExecutionAuthorization | None = None
    skip_testing: bool = False
    skip_validation: bool = False
    testing_mode: TestingMode | None = None
    max_correction_attempts: int | None = Field(default=None, ge=0, le=10)
    ci_remediation_mode: Literal["user_triggered", "automatic"] | None = None
    max_ci_remediation_attempts: int | None = Field(default=None, ge=1, le=10)
    wait_timeout_seconds: float = Field(default=15.0, ge=0.5, le=60.0)
    async_execution: bool = True


class ExecutionRecoverySummary(BaseModel):
    """Actual backend recovery & branch ownership diagnostic summary for an execution run."""

    run_id: str
    jira_issue_key: str
    feature_branch: str = "-"
    target_repository: str = "-"
    current_status: str
    last_completed_phase: str | None = None
    first_incomplete_phase: str | None = None
    testing_agent_status: str = "pending"
    validation_agent_status: str = "pending"
    persisted_skip_testing: bool = False
    persisted_skip_validation: bool = False
    effective_testing_configuration: str = "Testing Enabled, Validation Enabled"
    last_failure_reason: str | None = None
    branch_ownership_status: str = "none"
    worker_active: bool = False
    can_resume: bool = False
    can_cancel_and_restart: bool = False
    plan_valid_for_restart: bool = False
    superseded_by_run_id: str | None = None
    restarted_from_run_id: str | None = None


class CIFailedJobEvidence(BaseModel):
    job_id: str | None = None
    job_name: str = ""
    workflow_name: str = ""
    workflow_run_id: str | None = None
    run_attempt: int = 1
    failed_step_name: str = ""
    conclusion: str = ""
    failed_command: str = ""
    html_url: str | None = None
    error_messages: list[str] = Field(default_factory=list)
    compiler_errors: list[str] = Field(default_factory=list)
    failed_tests: list[str] = Field(default_factory=list)
    stack_traces: list[str] = Field(default_factory=list)
    affected_files: list[str] = Field(default_factory=list)
    log_excerpt: str = ""
    logs_retrieved: bool = False
    log_retrieval_error: str | None = None


CIFailureDetailedClass = Literal[
    "test_defect",
    "code_defect",
    "compilation_error",
    "assertion_failure",
    "lint_failure",
    "formatting_failure",
    "dependency_failure",
    "security_failure",
    "coverage_failure",
    "configuration_failure",
    "infrastructure_failure",
    "network_timeout",
    "runner_unavailable",
    "authentication_failure",
    "policy_violation",
    "unknown_failure",
]


class CIFailureAnalysisRecord(BaseModel):
    analysed_at: str = Field(default_factory=utc_now_iso)
    commit_sha: str = ""
    repository: str = ""
    pr_number: int | None = None
    workflow_name: str = ""
    workflow_run_id: str | None = None
    workflow_run_url: str | None = None
    run_attempt: int = 1
    failed_checks: list[str] = Field(default_factory=list)
    failed_jobs: list[CIFailedJobEvidence] = Field(default_factory=list)
    failure_classification: CIFailureDetailedClass = "unknown_failure"
    responsible_agent: Literal["test_case_agent", "coding_agent", "ci_agent", "human", "both"] = "coding_agent"
    root_cause_summary: str = ""
    proposed_correction_approach: str = ""
    affected_files: list[str] = Field(default_factory=list)
    supporting_log_excerpt: str = ""
    human_intervention_required: bool = False
    human_intervention_reason: str = ""
    analysis_duration_seconds: float = 0.0
    ai_assisted: bool = False


class CIRemediationAttemptRecord(BaseModel):
    attempt_number: int
    action: Literal["fix", "retry_ci", "auto_fix"] = "fix"
    started_at: str = Field(default_factory=utc_now_iso)
    completed_at: str | None = None
    failure_classification: str = ""
    responsible_agent: str = ""
    user_instructions: str = ""
    modified_files: list[str] = Field(default_factory=list)
    correction_summary: str = ""
    commit_sha: str | None = None
    local_testing_status: str = "not_executed"
    local_testing_summary: str = ""
    local_testing_seconds: float = 0.0
    validation_passed: bool | None = None
    ci_workflow_run_id: str | None = None
    ci_result: str = "pending"
    duration_seconds: float = 0.0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    estimated_cost_usd: float | None = None
    error: str | None = None


CIRemediationStatus = Literal[
    "idle",
    "failure_detected",
    "awaiting_user_action",
    "analysing_failure",
    "correction_in_progress",
    "local_testing_in_progress",
    "validation_in_progress",
    "commit_created",
    "push_in_progress",
    "fresh_ci_queued",
    "fresh_ci_running",
    "ci_passed",
    "ci_failed",
    "max_attempts_exhausted",
    "human_intervention_required",
    "cancelled",
]


class CIRemediationState(BaseModel):
    status: CIRemediationStatus = "idle"
    mode: Literal["user_triggered", "automatic"] = "user_triggered"
    in_progress: bool = False
    current_attempt: int = 0
    max_attempts: int = 3
    last_action: str = ""
    status_message: str = ""
    latest_analysis: CIFailureAnalysisRecord | None = None
    attempts: list[CIRemediationAttemptRecord] = Field(default_factory=list)
    updated_at: str = Field(default_factory=utc_now_iso)


class HumanPRReviewRequest(BaseModel):
    decision: Literal["approve", "request_changes", "reject"]
    head_commit_sha: str
    reviewer: str = "human-reviewer"
    reviewer_identity_type: Literal["authenticated", "self_reported"] = "self_reported"
    comments: str = ""
    acknowledged_review: bool = True
    expected_artifact_digest: str | None = None
    active_review_seconds: float = Field(default=0.0, ge=0.0)
    human_modification_seconds: float = Field(default=0.0, ge=0.0)
    accepted_ai_findings: int = Field(default=0, ge=0)
    disputed_ai_findings: int = Field(default=0, ge=0)
    trigger_correction: bool = False


class StageExecutionRecord(BaseModel):
    stage: ExecutionStageName
    label: str
    status: ExecutionStageStatus = ExecutionStageStatus.PENDING
    mandatory: bool = True
    invalidated: bool = False
    started_at: str | None = None
    completed_at: str | None = None
    duration_seconds: float | None = Field(default=None, ge=0.0)
    attempt: int = Field(default=0, ge=0)
    current_activity: str = ""
    provider: str | None = None
    model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    modified_files: list[str] = Field(default_factory=list)
    summary: str = ""
    error: str | None = None
    artifact_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExecutionEventRecord(BaseModel):
    event_id: int | None = None
    timestamp: str = Field(default_factory=utc_now_iso)
    stage: str
    level: Literal["info", "warning", "error"] = "info"
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class BranchWorkspaceRecord(BaseModel):
    target_repo_path: str
    target_repo_url: str = ""
    base_branch: str
    base_commit_sha: str
    feature_branch: str
    feature_workspace_path: str
    coding_workspace_path: str
    testcase_workspace_path: str
    owner_run_id: str
    reused_existing_branch: bool = False
    created_at: str = Field(default_factory=utc_now_iso)


class AgentWorkOutput(BaseModel):
    agent_name: Literal["coding_agent", "test_case_agent"]
    status: Literal["completed", "failed", "cancelled"]
    workspace_path: str
    base_commit_sha: str
    started_at: str
    completed_at: str
    duration_seconds: float = Field(default=0.0, ge=0.0)
    modified_files: list[str] = Field(default_factory=list)
    created_files: list[str] = Field(default_factory=list)
    deleted_files: list[str] = Field(default_factory=list)
    unified_diff: str = ""
    artifact_digest: str = ""
    decisions: list[str] = Field(default_factory=list)
    requirement_mapping: dict[str, list[str]] = Field(default_factory=dict)
    preliminary_checks: list[str] = Field(default_factory=list)
    test_framework: str | None = None
    test_categories: dict[str, list[str]] = Field(default_factory=dict)
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    estimated_cost_usd: float | None = None
    provider: str = ""
    model: str = ""
    error: str | None = None
    reused_from_recovery: bool = False


class IntegrationResult(BaseModel):
    succeeded: bool
    integrated_files: list[str] = Field(default_factory=list)
    coding_files: list[str] = Field(default_factory=list)
    testcase_files: list[str] = Field(default_factory=list)
    conflicting_files: list[str] = Field(default_factory=list)
    protected_file_violations: list[str] = Field(default_factory=list)
    unified_diff: str = ""
    artifact_digest: str = ""
    summary: str = ""


class TestSelectionEntry(BaseModel):
    """Single deterministically selected test class or file with explicit selection reason."""

    __test__ = False

    test_id: str
    source_file: str = ""
    category: Literal[
        "generated",
        "modified_test",
        "related_unit",
        "related_integration",
        "smoke",
        "mandatory",
        "broadened_risk",
        "full_suite",
        "previously_failed",
    ] = "related_unit"
    reason: str = ""


class TestSelectionManifest(BaseModel):
    """Persisted, deterministic manifest of selected vs non-selected tests for an execution."""

    __test__ = False

    testing_mode: TestingMode = "basic"
    effective_mode: TestingMode = "basic"
    broadened: bool = False
    broadening_reasons: list[str] = Field(default_factory=list)
    adapter: str = ""
    artifact_digest: str = ""
    modified_files: list[str] = Field(default_factory=list)
    generated_test_files: list[str] = Field(default_factory=list)
    total_discovered_test_units: int = 0
    selected_tests: list[TestSelectionEntry] = Field(default_factory=list)
    not_selected_tests: list[str] = Field(default_factory=list)
    selection_reliable: bool = True
    selection_notes: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)


class TestingEvidenceRecord(BaseModel):
    __test__ = False

    jira_issue_key: str = ""
    execution_id: str = ""
    repository: str = ""
    feature_branch: str = ""
    testing_mode: TestingMode = "basic"
    effective_testing_mode: TestingMode = "basic"
    scope_broadened: bool = False
    broadening_reasons: list[str] = Field(default_factory=list)
    is_full_regression: bool = False
    selected_test_identifiers: list[str] = Field(default_factory=list)
    selected_test_count: int = 0
    not_selected_test_identifiers: list[str] = Field(default_factory=list)
    not_selected_test_count: int = 0
    selection_reasons: dict[str, str] = Field(default_factory=dict)
    selection_manifest: TestSelectionManifest | None = None
    execution_status: Literal[
        "passed",
        "failed",
        "blocked",
        "no_tests_discovered",
        "timed_out",
        "not_executed",
    ] = "not_executed"
    current_testing_phase: str = ""
    testing_activity_status: str = ""
    build_failed_before_tests: bool = False
    not_executed_tests_count: int = 0
    exit_code: int | None = None
    build_succeeded: bool = False
    build_command: str = ""
    targeted_command: str = ""
    test_command: str = ""
    adapter: str = "unknown"
    runtime_info: str = "Unavailable"
    started_at: str | None = None
    completed_at: str | None = None
    tests_discovered: int | None = None
    total_tests: int = 0
    passed_tests: int = 0
    failed_tests: int = 0
    skipped_tests: int = 0
    generated_tests_executed: int = 0
    generated_tests_passed: int = 0
    generated_tests_failed: int = 0
    generated_test_results: list[dict[str, Any]] = Field(default_factory=list)
    regression_tests_total: int = 0
    regression_tests_passed: int = 0
    regression_tests_failed: int = 0
    regression_tests_skipped: int = 0
    preexisting_baseline_failures: list[str] = Field(default_factory=list)
    new_regression_failures: int = 0
    duration_seconds: float = 0.0
    line_coverage_percent: float | None = None
    branch_coverage_percent: float | None = None
    report_paths: list[str] = Field(default_factory=list)
    generated_test_files: list[str] = Field(default_factory=list)
    failure_classification: Literal[
        "none",
        "application_compile_error",
        "test_compile_error",
        "test_assertion_failure",
        "regression_failure",
        "generated_tests_not_executed",
        "infrastructure_error",
        "dependency_failure",
        "environment_failure",
        "transient_infrastructure_failure",
        "policy_violation",
        "no_tests_discovered",
        "missing_report",
        "stale_report",
        "timeout",
    ] = "none"
    failure_subcategory: str = ""
    failure_details: list[str] = Field(default_factory=list)
    structured_errors: list[dict[str, Any]] = Field(default_factory=list)
    correction_attempt_count: int = 0
    logs_excerpt: str = ""
    evidence_verified: bool = False
    artifact_digest: str = ""
    static_analysis_summary: str = ""


class ValidationGateResult(BaseModel):
    gate_name: str
    passed: bool
    mandatory: bool = True
    details: str = ""


class ValidationEvidenceRecord(BaseModel):
    status: Literal["passed", "failed", "blocked"] = "failed"
    passed: bool = False
    mandatory_gates_passed: bool = False
    artifact_verified: bool = False
    missing_mandatory_evidence: list[str] = Field(default_factory=list)
    gates: list[ValidationGateResult] = Field(default_factory=list)
    blocking_reasons: list[str] = Field(default_factory=list)
    security_findings: list[dict[str, Any]] = Field(default_factory=list)
    secret_findings: list[dict[str, Any]] = Field(default_factory=list)
    static_findings: list[dict[str, Any]] = Field(default_factory=list)
    dependency_findings: list[dict[str, Any]] = Field(default_factory=list)
    protected_file_violations: list[str] = Field(default_factory=list)
    requirement_traceability: dict[str, list[str]] = Field(default_factory=dict)
    functional_acceptance_verified: bool = False
    independent_verification_status: str = "unverified"
    summary: str = ""


class CommitRecord(BaseModel):
    commit_sha: str
    commit_message: str
    branch_name: str
    changed_files: list[str] = Field(default_factory=list)
    diff_stat: str = ""
    artifact_digest: str = ""
    committed_at: str = Field(default_factory=utc_now_iso)
    attempt: int = 1


class PushRecord(BaseModel):
    pushed: bool = False
    remote: str = "origin"
    branch_name: str = ""
    published_commit_sha: str | None = None
    remote_verified: bool = False
    reconciled_existing: bool = False
    pushed_at: str | None = None
    blocking_reason: str | None = None


class PullRequestRecord(BaseModel):
    created: bool = False
    reused_existing: bool = False
    pr_number: int | None = None
    pr_url: str | None = None
    repository: str = ""
    title: str = ""
    base_branch: str = ""
    base_commit_sha: str = ""
    head_branch: str = ""
    head_commit_sha: str = ""
    status: str = "not_created"
    created_at: str | None = None
    updated_at: str | None = None
    body_markdown: str = ""
    blocking_reason: str | None = None


class CICheckRecord(BaseModel):
    check_run_id: str | None = None
    check_name: str
    workflow_name: str = ""
    workflow_run_id: str | None = None
    run_attempt: int = 1
    category: str = "general"
    mandatory: bool = True
    status: Literal["queued", "in_progress", "running", "completed", "missing", "cancelled"] = "queued"
    conclusion: str | None = None
    commit_sha: str = ""
    queued_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    duration_seconds: float | None = None
    html_url: str | None = None
    failure_summary: str = ""
    evidence_ref: str | None = None


class CIRunRecord(BaseModel):
    status: Literal[
        "passed",
        "failed",
        "running",
        "queued",
        "pending",
        "blocked",
        "local_verified",
        "not_started",
        "unavailable",
    ] = "not_started"
    mode: Literal["github_actions", "local_independent_policy"] = "local_independent_policy"
    repository: str = ""
    pr_number: int | None = None
    workflow_run_id: str | None = None
    workflow_run_url: str | None = None
    run_attempt: int = 1
    attempt_number: int = 1
    commit_sha: str = ""
    base_commit_sha: str = ""
    merge_commit_sha: str | None = None
    build_status: str = "unknown"
    test_status: str = "unknown"
    security_status: str = "unknown"
    total_checks: int = 0
    passed_checks: int = 0
    failed_checks: int = 0
    running_checks: int = 0
    queued_checks: int = 0
    missing_mandatory_checks: list[str] = Field(default_factory=list)
    skipped_checks: int = 0
    cancelled_checks: int = 0
    required_check_names: list[str] = Field(default_factory=list)
    permitted_skipped_checks: list[str] = Field(default_factory=list)
    checks: list[CICheckRecord] = Field(default_factory=list)
    independent_verification_evidence: list[str] = Field(default_factory=list)
    failure_classification: Literal[
        "implementation_defect",
        "test_defect",
        "infrastructure_error",
        "missing_credentials",
        "permission_error",
        "policy_violation",
        "none",
    ] = "none"
    workflow_logs_excerpt: str = ""
    queued_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    queue_seconds: float | None = None
    execution_seconds: float | None = None
    mandatory_passed: bool = False
    stale: bool = False
    summary: str = ""


class ReviewFindingRecord(BaseModel):
    finding_id: str
    severity: Literal["critical", "high", "medium", "low", "info"]
    category: str
    file_path: str
    line_number: int | None = None
    description: str
    supporting_evidence: str = ""
    recommended_correction: str = ""
    associated_acceptance_criterion: str | None = None
    reviewed_commit_sha: str = ""
    confirmed: bool = True
    actionable: bool = True
    responsible_agent: Literal["coding_agent", "test_case_agent"] = "coding_agent"
    supporting_reviewers: list[str] = Field(default_factory=list)


class PRReviewRecord(BaseModel):
    review_id: str = ""
    reviewed_commit_sha: str = ""
    pr_number: int | None = None
    pr_url: str | None = None
    verdict: Literal["approve", "comment", "request_changes", "block"] = "comment"
    summary: str = ""
    findings: list[ReviewFindingRecord] = Field(default_factory=list)
    confirmed_count: int = 0
    unverified_count: int = 0
    published_to_pr: bool = False
    published_comment_ids: list[str] = Field(default_factory=list)
    reviewer_models: list[str] = Field(default_factory=list)
    agreement_ratio: float | None = None
    duration_seconds: float = 0.0
    stale: bool = False
    reviewed_at: str = Field(default_factory=utc_now_iso)


class CorrectionAttemptRecord(BaseModel):
    attempt_number: int
    phase: Literal["pre_pr", "ci_failure", "post_review", "human_changes"]
    responsible_agent: Literal["coding_agent", "test_case_agent", "both"]
    trigger_reasons: list[str] = Field(default_factory=list)
    failure_classification: str = ""
    started_at: str = Field(default_factory=utc_now_iso)
    completed_at: str | None = None
    duration_seconds: float = 0.0
    resulting_commit_sha: str | None = None
    modified_files: list[str] = Field(default_factory=list)
    resolved: bool = False
    summary: str = ""


class HumanApprovalRecord(BaseModel):
    approval_id: str = ""
    decision: Literal["pending", "approve", "request_changes", "reject"] = "pending"
    bound_commit_sha: str = ""
    bound_artifact_digest: str = ""
    bound_plan_digest: str = ""
    bound_review_id: str = ""
    bound_review_digest: str = ""
    bound_ci_attempt: int = 0
    bound_ci_identity: str = ""
    repository: str = ""
    feature_branch: str = ""
    pr_number: int | None = None
    reviewer: str | None = None
    reviewer_identity_type: Literal["authenticated", "self_reported"] = "self_reported"
    acknowledged_review: bool = False
    comments: str = ""
    requested_at: str | None = None
    decided_at: str | None = None
    waiting_seconds: float = 0.0
    active_review_seconds: float = 0.0
    human_modification_seconds: float = 0.0
    accepted_ai_findings: int = 0
    disputed_ai_findings: int = 0
    signature: str = ""
    stale: bool = False
    invalidation_reason: str | None = None


class DevValidationRecord(BaseModel):
    executed: bool = False
    passed: bool = False
    approved_commit_sha: str = ""
    environment_type: Literal["isolated_local_dev", "remote_dev", "not_executed"] = "not_executed"
    build_succeeded: bool = False
    app_started: bool = False
    health_check_passed: bool = False
    smoke_tests_passed: bool = False
    cleanup_completed: bool = False
    duration_seconds: float = 0.0
    evidence: list[str] = Field(default_factory=list)
    blocking_reason: str | None = None
    summary: str = ""


class ExecutionMetricsSnapshot(BaseModel):
    requirement_analysis_seconds: float | None = None
    plan_generation_seconds: float | None = None
    plan_approval_waiting_seconds: float | None = None
    branch_creation_seconds: float = 0.0
    coding_agent_seconds: float = 0.0
    test_case_agent_seconds: float = 0.0
    parallel_wall_seconds: float = 0.0
    parallel_overlap_seconds: float = 0.0
    integration_seconds: float = 0.0
    testing_seconds: float = 0.0
    correction_testing_seconds: float = 0.0
    local_testing_mode: str = "basic"
    selected_tests_count: int = 0
    executed_tests_count: int = 0
    not_selected_tests_count: int = 0
    first_pass_test_success: bool | None = None
    final_test_success: bool | None = None
    ci_defects_missed_by_selective_testing: int = 0
    validation_seconds: float = 0.0
    commit_and_push_seconds: float = 0.0
    pr_creation_seconds: float = 0.0
    ci_queue_seconds: float | None = None
    ci_execution_seconds: float | None = None
    ci_failure_count: int = 0
    ci_rerun_count: int = 0
    ci_initial_failures: int = 0
    ci_failure_categories: dict[str, int] = Field(default_factory=dict)
    ci_remediation_attempts: int = 0
    ci_successful_corrections: int = 0
    ci_infrastructure_retries: int = 0
    ci_human_interventions: int = 0
    ci_analysis_seconds: float = 0.0
    ci_correction_seconds: float = 0.0
    ci_remediation_local_testing_seconds: float = 0.0
    ci_remediation_total_seconds: float = 0.0
    first_pass_ci_success: bool | None = None
    final_ci_success: bool | None = None
    ai_review_seconds: float = 0.0
    human_active_review_seconds: float = 0.0
    human_approval_waiting_seconds: float = 0.0
    human_modification_seconds: float = 0.0
    human_requested_changes_count: int = 0
    human_correction_cycles: int = 0
    first_pass_human_accepted: bool | None = None
    final_human_accepted: bool | None = None
    human_accepted_ai_findings: int = 0
    human_disputed_ai_findings: int = 0
    human_rejection_reasons: list[str] = Field(default_factory=list)
    review_comment_count: int = 0
    valid_review_findings: int = 0
    invalid_review_findings: int = 0
    correction_cycles: int = 0
    commit_count: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    provider_cost_usd: float | None = None
    dev_validation_seconds: float = 0.0
    total_end_to_end_seconds: float = 0.0
    automated_execution_seconds: float = 0.0
    first_pass_score: float | None = None
    final_score: float | None = None
    scoring_report: dict[str, Any] = Field(default_factory=dict)


class WorkflowProgressSnapshot(BaseModel):
    completed_mandatory_phases: int = 0
    total_applicable_mandatory_phases: int = 0
    progress_percent: float = 0.0
    invalidated_phases: list[str] = Field(default_factory=list)
    correction_attempts: int = 0


class JiraOverviewRow(BaseModel):
    jira_issue_key: str
    jira_summary: str
    jira_status: str = "Unknown"
    jira_url: str | None = None
    sdlc_status: str = "not_started"
    current_phase: str = "-"
    run_id: str | None = None
    historical_run_count: int = 0
    progress_percent: float = 0.0
    target_repository: str = "-"
    feature_branch: str = "-"
    pr_number: int | None = None
    pr_url: str | None = None
    ci_status: str = "not_started"
    started_at: str | None = None
    updated_at: str | None = None
    elapsed_seconds: float | None = None
    failure_or_blocking_reason: str = ""


class JiraOverviewResponse(BaseModel):
    total_issues: int = 0
    total_executions: int = 0
    running_count: int = 0
    completed_count: int = 0
    failed_count: int = 0
    blocked_count: int = 0
    approval_pending_count: int = 0
    jira_connected: bool = False
    jira_warning: str | None = None
    rows: list[JiraOverviewRow] = Field(default_factory=list)


class ManualEffortEstimateRecord(BaseModel):
    """LLM-estimated manual human engineering effort baseline for a specific executed SDLC task."""

    methodology_label: str = "LLM-Estimated Manual Baseline"
    estimated_by_provider: str = ""
    estimated_by_model: str = ""
    estimated_at: str = Field(default_factory=utc_now_iso)
    complexity_tier: Literal["Low", "Medium", "High", "Very High"] = "Medium"
    confidence: Literal["low", "medium", "high"] = "medium"
    requirement_analysis_minutes: float = Field(default=0.0, ge=0.0)
    design_and_planning_minutes: float = Field(default=0.0, ge=0.0)
    implementation_minutes: float = Field(default=0.0, ge=0.0)
    test_authoring_minutes: float = Field(default=0.0, ge=0.0)
    local_testing_and_debugging_minutes: float = Field(default=0.0, ge=0.0)
    code_review_and_rework_minutes: float = Field(default=0.0, ge=0.0)
    total_manual_minutes: float = Field(default=0.0, ge=0.0)
    assumptions: list[str] = Field(default_factory=list)
    rationale: str = ""


class ManualEffortEstimateRequest(BaseModel):
    """Request to compute (or refresh) an LLM-only manual effort estimate for an execution."""

    force: bool = False


class ExecutionRunRecord(BaseModel):
    schema_version: str = EXECUTION_SCHEMA_VERSION
    run_id: str
    idempotency_key: str
    thread_id: str | None = None
    jira_issue_key: str
    jira_issue_url: str | None = None
    jira_actual_status: str = "Unknown"
    jira_ticket: JiraTicketRef | None = None
    requirement: RequirementInput
    approved_plan: ImplementationPlan
    task_breakdown: TaskBreakdown | None = None
    plan_digest: str
    target_repo: TargetRepoConfig
    authorization: ExecutionAuthorization = Field(default_factory=ExecutionAuthorization)
    max_correction_attempts: int = 3
    allow_local_offline_ci_fallback: bool = True
    require_remote_ci: bool = False
    required_ci_checks: list[str] = Field(default_factory=list)
    permitted_skipped_ci_checks: list[str] = Field(default_factory=list)
    continue_on_test_validation_failure: bool = False
    skip_testing: bool = False
    skip_validation: bool = False
    skip_testing_and_validation: bool = False
    testing_mode: TestingMode = "basic"
    test_selection_manifest: TestSelectionManifest | None = None
    execution_classification: Literal["standard_benchmark", "diagnostic_skipped_local_gates"] = (
        "standard_benchmark"
    )
    unevaluated_criteria: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _reconcile_legacy_skip_flags(self) -> ExecutionRunRecord:
        if self.skip_testing_and_validation and not self.skip_testing and not self.skip_validation:
            self.skip_testing = True
            self.skip_validation = True
        return self
    status: ExecutionRunStatus = ExecutionRunStatus.QUEUED
    current_stage: ExecutionStageName = ExecutionStageName.PLAN_APPROVAL
    cancel_requested: bool = False
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    completed_at: str | None = None
    failure_reason: str | None = None
    blocking_reasons: list[str] = Field(default_factory=list)
    stages: list[StageExecutionRecord] = Field(default_factory=list)
    progress: WorkflowProgressSnapshot = Field(default_factory=WorkflowProgressSnapshot)
    branch_workspace: BranchWorkspaceRecord | None = None
    coding_output: AgentWorkOutput | None = None
    testcase_output: AgentWorkOutput | None = None
    integration_result: IntegrationResult | None = None
    testing_evidence: TestingEvidenceRecord | None = None
    validation_evidence: ValidationEvidenceRecord | None = None
    commits: list[CommitRecord] = Field(default_factory=list)
    current_commit_sha: str | None = None
    push_record: PushRecord | None = None
    pull_request: PullRequestRecord | None = None
    ci_record: CIRunRecord | None = None
    ci_history: list[CIRunRecord] = Field(default_factory=list)
    ci_remediation_mode: Literal["user_triggered", "automatic"] = "automatic"
    ci_remediation: CIRemediationState = Field(default_factory=CIRemediationState)
    review_history: list[PRReviewRecord] = Field(default_factory=list)
    latest_review: PRReviewRecord | None = None
    correction_history: list[CorrectionAttemptRecord] = Field(default_factory=list)
    human_approval: HumanApprovalRecord | None = None
    human_approval_history: list[HumanApprovalRecord] = Field(default_factory=list)
    dev_validation: DevValidationRecord | None = None
    metrics: ExecutionMetricsSnapshot = Field(default_factory=ExecutionMetricsSnapshot)
    manual_effort_estimate: ManualEffortEstimateRecord | None = None
    events: list[ExecutionEventRecord] = Field(default_factory=list)
    recovery_notes: list[str] = Field(default_factory=list)
    superseded_by_run_id: str | None = None
    restarted_from_run_id: str | None = None
    configuration_audit: list[dict[str, Any]] = Field(default_factory=list)


class ExecutionCancelAndRestartResponse(BaseModel):
    """Result of atomically cancelling an execution and starting a fresh run."""

    cancelled_run_id: str
    cancelled_run: ExecutionRunRecord
    new_run_id: str
    new_run: ExecutionRunRecord
    branch_released: bool = True
    message: str = ""
