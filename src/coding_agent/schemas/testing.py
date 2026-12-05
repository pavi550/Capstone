from typing import Literal

from pydantic import BaseModel, Field

from coding_agent.core.enums import DataProvenance
from coding_agent.core.execution_context import WorkspaceRef
from coding_agent.core.metrics import TestingMetrics

TESTING_SCHEMA_VERSION = "1.0.0"


class TestCaseResult(BaseModel):
    __test__ = False

    test_id: str
    suite: Literal["unit", "integration", "regression"]
    origin: Literal["existing", "generated"]
    status: Literal["passed", "failed", "skipped", "not_executed"]
    duration_seconds: float = Field(default=0.0, ge=0.0)
    mapped_requirements: list[str] = Field(default_factory=list)
    failure_message: str | None = None


class CoverageSummary(BaseModel):
    line_coverage_percent: float | None = Field(default=None, ge=0.0, le=100.0)
    branch_coverage_percent: float | None = Field(default=None, ge=0.0, le=100.0)
    tool: str = "jacoco"
    provenance: DataProvenance = DataProvenance.UNAVAILABLE


class TestingInput(BaseModel):
    __test__ = False

    schema_version: str = TESTING_SCHEMA_VERSION
    implementation_artifact_id: str
    workspace: WorkspaceRef
    unified_diff: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)
    testing_criteria: list[str] = Field(default_factory=list)
    existing_test_files: list[str] = Field(default_factory=list)
    testing_adapter: Literal[
        "junit_maven_surefire",
        "junit_maven_failsafe",
        "gradle_test",
        "pytest",
        "mock",
    ] = "junit_maven_surefire"
    testing_policy: dict[str, str | int | float | bool] = Field(default_factory=dict)
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class TestingOutput(BaseModel):
    __test__ = False

    schema_version: str = TESTING_SCHEMA_VERSION
    generated_test_files: list[str] = Field(default_factory=list)
    existing_test_files_referenced: list[str] = Field(default_factory=list)
    executed_test_ids: list[str] = Field(default_factory=list)
    passed_tests: list[str] = Field(default_factory=list)
    failed_tests: list[str] = Field(default_factory=list)
    skipped_tests: list[str] = Field(default_factory=list)
    test_cases: list[TestCaseResult] = Field(default_factory=list)
    unit_test_summary: dict[str, int] = Field(default_factory=dict)
    integration_test_summary: dict[str, int] = Field(default_factory=dict)
    regression_test_summary: dict[str, int] = Field(default_factory=dict)
    execution_logs_excerpt: str = ""
    logs_artifact_id: str | None = None
    execution_evidence_verified: bool = False
    coverage: CoverageSummary = Field(default_factory=CoverageSummary)
    requirement_to_test_traceability: dict[str, list[str]] = Field(default_factory=dict)
    metrics: TestingMetrics = Field(default_factory=TestingMetrics)
    is_mock: bool = False
