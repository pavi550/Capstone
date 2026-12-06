from typing import Literal

from pydantic import BaseModel, Field

from coding_agent.core.enums import QualityGateOutcome, Severity
from coding_agent.core.execution_context import WorkspaceRef
from coding_agent.core.metrics import QualityMetrics

QUALITY_SCHEMA_VERSION = "1.0.0"


class NormalizedFinding(BaseModel):
    finding_id: str
    tool: str
    rule_id: str
    category: Literal[
        "static_analysis",
        "security",
        "code_smell",
        "maintainability",
        "coding_standard",
        "dependency_vulnerability",
    ]
    severity: Severity
    introduced_in_change: bool = True
    verified: bool = False
    file_path: str
    line_number: int | None = Field(default=None, ge=1)
    message: str
    evidence_ref: str | None = None


class QualityInput(BaseModel):
    schema_version: str = QUALITY_SCHEMA_VERSION
    implementation_artifact_id: str
    unified_diff: str = ""
    repository_context_summary: str = ""
    workspace: WorkspaceRef
    quality_policy_ref: str = "configs/quality_gates.yaml"
    enabled_tools: list[str] = Field(
        default_factory=lambda: [
            "checkstyle",
            "pmd",
            "spotbugs",
            "sonarqube",
            "owasp_dependency_check",
        ]
    )
    testing_artifact_id: str | None = None
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class QualityOutput(BaseModel):
    schema_version: str = QUALITY_SCHEMA_VERSION
    static_analysis_findings: list[NormalizedFinding] = Field(default_factory=list)
    security_findings: list[NormalizedFinding] = Field(default_factory=list)
    code_smells: list[NormalizedFinding] = Field(default_factory=list)
    maintainability_findings: list[NormalizedFinding] = Field(default_factory=list)
    coding_standard_violations: list[NormalizedFinding] = Field(default_factory=list)
    dependency_vulnerabilities: list[NormalizedFinding] = Field(default_factory=list)
    complexity_metrics: dict[str, float | None] = Field(default_factory=dict)
    duplication_metrics: dict[str, float | None] = Field(default_factory=dict)
    quality_gate_status: QualityGateOutcome = QualityGateOutcome.INCOMPLETE
    evidence_references: list[str] = Field(default_factory=list)
    metrics: QualityMetrics = Field(default_factory=QualityMetrics)
    is_mock: bool = False
