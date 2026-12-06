from datetime import UTC, datetime
from typing import Generic, TypeVar

from pydantic import BaseModel, Field

from coding_agent.core.enums import ExecutionMode, StageId, StageStatus
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics

TOutput = TypeVar("TOutput", bound=BaseModel)


class ArtifactReference(BaseModel):
    artifact_id: str
    artifact_type: str
    schema_version: str
    producer_stage: str
    run_id: str
    relative_path: str
    sha256: str
    size_bytes: int = Field(ge=0)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    baseline_commit: str = "unknown"
    execution_mode: ExecutionMode = ExecutionMode.MOCK
    version: int = Field(default=1, ge=1)
    upstream_artifact_ids: list[str] = Field(default_factory=list)


class StageReadiness(BaseModel):
    stage_id: StageId
    version: str
    ready: bool = True
    supported_modes: list[ExecutionMode] = Field(default_factory=list)
    details: str = "Stage is ready."
    warnings: list[str] = Field(default_factory=list)


class StageMetadata(BaseModel):
    stage_id: StageId
    variant: str = "default"
    version: str = "1.0.0"
    description: str = ""
    owner_team: str = "platform"
    supported_modes: list[ExecutionMode] = Field(default_factory=list)
    dependencies: list[StageId] = Field(default_factory=list)
    input_schema_name: str
    output_schema_name: str
    output_schema_version: str = "1.0.0"


class StageResult(BaseModel, Generic[TOutput]):
    """Standardized result envelope returned by every SDLC stage."""

    stage_id: StageId
    stage_version: str
    variant: str = "default"
    run_id: str
    thread_id: str
    jira_issue_key: str | None = None
    execution_mode: ExecutionMode
    is_mock: bool = False
    production_gate_eligible: bool = True
    status: StageStatus
    output: TOutput | None = None
    artifacts: list[ArtifactReference] = Field(default_factory=list)
    started_at: str
    ended_at: str
    duration_seconds: float = Field(ge=0.0)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    metrics: SharedStageMetrics = Field(default_factory=SharedStageMetrics)
    provider: ProviderInfo = Field(default_factory=ProviderInfo)
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)
    output_schema_version: str = "1.0.0"
