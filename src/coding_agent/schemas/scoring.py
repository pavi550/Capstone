from typing import Literal

from pydantic import BaseModel, Field

from coding_agent.core.enums import DataProvenance, QualityGateOutcome
from coding_agent.core.metrics import ScoringMetrics

SCORING_SCHEMA_VERSION = "1.0.0"


class DimensionScore(BaseModel):
    dimension: str
    weight: float = Field(ge=0.0, le=100.0)
    score: float | None = Field(default=None, ge=0.0, le=100.0)
    weighted_contribution: float | None = Field(default=None, ge=0.0, le=100.0)
    provenance: DataProvenance = DataProvenance.UNAVAILABLE
    explanation: str = ""


class ManualBaseline(BaseModel):
    baseline_id: str = "unconfigured"
    manual_duration_seconds: float | None = Field(default=None, ge=0.0)
    manual_review_seconds: float | None = Field(default=None, ge=0.0)
    manual_defects_found: int | None = Field(default=None, ge=0)
    provenance: DataProvenance = DataProvenance.UNAVAILABLE


class ProductivityComparison(BaseModel):
    comparison_mode: Literal[
        "manual_sdlc",
        "single_llm_sdlc",
        "multi_llm_sdlc",
        "ensemble_sdlc",
        "agentic_ai_sdlc",
    ] = "agentic_ai_sdlc"
    total_automated_seconds: float = Field(default=0.0, ge=0.0)
    total_human_seconds: float = Field(default=0.0, ge=0.0)
    estimated_total_cost_usd: float | None = Field(default=None, ge=0.0)
    time_savings_ratio: float | None = None
    provenance: DataProvenance = DataProvenance.UNAVAILABLE


class ScoringInput(BaseModel):
    schema_version: str = SCORING_SCHEMA_VERSION
    requirement_title: str
    implementation_artifact_id: str
    testing_artifact_id: str | None = None
    quality_artifact_id: str | None = None
    review_artifact_id: str | None = None
    functional_completeness_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    tests_total: int | None = Field(default=None, ge=0)
    tests_passed: int | None = Field(default=None, ge=0)
    tests_failed: int | None = Field(default=None, ge=0)
    line_coverage_percent: float | None = Field(default=None, ge=0.0, le=100.0)
    new_quality_violations: int | None = Field(default=None, ge=0)
    verified_critical_security_findings: int = Field(default=0, ge=0)
    high_security_findings: int = Field(default=0, ge=0)
    maintainability_violations: int | None = Field(default=None, ge=0)
    reviewer_agreement_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    review_blocking_findings: int = Field(default=0, ge=0)
    human_plan_approved: bool = False
    human_final_approved: bool = False
    total_automated_seconds: float = Field(default=0.0, ge=0.0)
    total_human_seconds: float = Field(default=0.0, ge=0.0)
    estimated_cost_usd: float | None = Field(default=None, ge=0.0)
    manual_baseline: ManualBaseline = Field(default_factory=ManualBaseline)
    scoring_config_ref: str = "configs/scoring.yaml"
    qualitative_notes: list[str] = Field(default_factory=list)
    upstream_contains_mock: bool = False
    input_artifact_versions: dict[str, str] = Field(default_factory=dict)


class ScoringOutput(BaseModel):
    schema_version: str = SCORING_SCHEMA_VERSION
    functional_completeness: DimensionScore
    testing: DimensionScore
    code_quality: DimensionScore
    security: DimensionScore
    maintainability: DimensionScore
    code_review: DimensionScore
    overall_weighted_score: float | None = Field(default=None, ge=0.0, le=100.0)
    weights_provisional: bool = True
    hard_gate_failures: list[str] = Field(default_factory=list)
    quality_gate_outcome: QualityGateOutcome = QualityGateOutcome.INCOMPLETE
    productivity: ProductivityComparison = Field(default_factory=ProductivityComparison)
    qualitative_assessments: list[str] = Field(default_factory=list)
    scoring_explanation: str = ""
    evidence_references: list[str] = Field(default_factory=list)
    metrics: ScoringMetrics = Field(default_factory=ScoringMetrics)
    is_mock: bool = False
