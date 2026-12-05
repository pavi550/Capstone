from typing import Literal

from pydantic import BaseModel, Field

from coding_agent.core.execution_context import WorkspaceRef
from coding_agent.core.metrics import ImplementationMetrics
from coding_agent.schemas.planning import ImplementationPlan, RequirementInput, TaskBreakdown

IMPLEMENTATION_SCHEMA_VERSION = "1.0.0"


class FileChange(BaseModel):
    path: str
    change_type: Literal["modified", "created", "deleted"]
    lines_added: int = Field(default=0, ge=0)
    lines_deleted: int = Field(default=0, ge=0)
    summary: str = ""
    mapped_requirements: list[str] = Field(default_factory=list)


class ImplementationInput(BaseModel):
    schema_version: str = IMPLEMENTATION_SCHEMA_VERSION
    requirement: RequirementInput
    approved_plan: ImplementationPlan
    task_breakdown: TaskBreakdown | None = None
    repository_context_summary: str = ""
    relevant_source_files: list[str] = Field(default_factory=list)
    relevant_test_files: list[str] = Field(default_factory=list)
    baseline_commit: str = "unknown"
    workspace: WorkspaceRef
    coding_standards: list[str] = Field(default_factory=list)
    strategy: Literal[
        "single_llm",
        "multi_llm",
        "agentic_edit",
        "context_aware",
        "incremental",
        "code_repair",
        "mock",
    ] = "mock"
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class ImplementationOutput(BaseModel):
    schema_version: str = IMPLEMENTATION_SCHEMA_VERSION
    implementation_artifact_id: str
    modified_files: list[FileChange] = Field(default_factory=list)
    created_files: list[FileChange] = Field(default_factory=list)
    deleted_files: list[FileChange] = Field(default_factory=list)
    unified_diff: str = ""
    diff_artifact_id: str | None = None
    code_change_summary: str
    requirement_to_change_mapping: dict[str, list[str]] = Field(default_factory=dict)
    workspace: WorkspaceRef
    warnings: list[str] = Field(default_factory=list)
    metrics: ImplementationMetrics = Field(default_factory=ImplementationMetrics)
    is_mock: bool = False
