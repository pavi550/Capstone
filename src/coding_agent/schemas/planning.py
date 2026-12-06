from typing import Literal

from pydantic import BaseModel, Field


class JiraTicketRef(BaseModel):
    key: str
    url: str
    created: bool = False


class RequirementInput(BaseModel):
    title: str
    description: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    testing_criteria: list[str] = Field(default_factory=list)
    create_jira_ticket: bool | None = None
    jira_project_key: str | None = None
    jira_issue_type: str | None = None


class RequirementAnalysis(BaseModel):
    summary: str
    functional_requirements: list[str]
    non_functional_requirements: list[str]
    ambiguities: list[str]
    assumptions: list[str]
    clarification_questions: list[str]
    testing_requirements: list[str] = Field(default_factory=list)
    testing_gaps: list[str] = Field(default_factory=list)


class DevelopmentTask(BaseModel):
    task_id: str
    title: str
    description: str
    dependencies: list[str] = Field(default_factory=list)


class TaskBreakdown(BaseModel):
    tasks: list[DevelopmentTask]


class ApprovalRequest(BaseModel):
    decision: Literal["approve", "reject", "revise"]
    feedback: str = ""
    reviewer: str | None = None


class ApprovalState(BaseModel):
    status: Literal[
        "not_requested",
        "pending",
        "approved",
        "rejected",
        "revision_requested",
    ] = "not_requested"

    feedback: str = ""
    reviewer: str | None = None
    requested_at: str | None = None
    decided_at: str | None = None
    revision_count: int = Field(default=0, ge=0)

class ImplementationPlan(BaseModel):
    technical_approach: str
    architecture_changes: list[str]
    implementation_steps: list[str]
    testing_strategy: list[str]
    security_considerations: list[str]
    risks: list[str]


class ExecutionMetrics(BaseModel):
    total_execution_seconds: float
    requirement_analysis_seconds: float
    repository_context_seconds: float = 0.0
    task_breakdown_seconds: float
    implementation_planning_seconds: float


class PlanningResult(BaseModel):
    requirement: RequirementInput
    jira_ticket: JiraTicketRef | None = None
    repository_context: dict | None = None
    analysis: RequirementAnalysis
    breakdown: TaskBreakdown
    plan: ImplementationPlan
    execution_metrics: ExecutionMetrics
    thread_id: str | None = None
    approval: ApprovalState = Field(default_factory=ApprovalState)
