from pydantic import BaseModel, Field

from coding_agent.core.enums import DataProvenance


class ProviderInfo(BaseModel):
    provider: str = "none"
    model: str = "none"
    is_mock: bool = False
    fallback_used: bool = False


class SharedStageMetrics(BaseModel):
    provenance: DataProvenance = DataProvenance.MEASURED
    automated_execution_seconds: float = Field(default=0.0, ge=0.0)
    human_waiting_seconds: float = Field(default=0.0, ge=0.0)
    human_active_effort_seconds: float = Field(default=0.0, ge=0.0)
    llm_request_count: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    llm_cost_usd: float | None = Field(default=None, ge=0.0)
    llm_cost_provenance: DataProvenance = DataProvenance.UNAVAILABLE
    retry_count: int = Field(default=0, ge=0)
    failure_count: int = Field(default=0, ge=0)
    artifact_size_bytes: int = Field(default=0, ge=0)
    files_processed: int = Field(default=0, ge=0)
    stage_success_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    stage_specific: dict[str, float | int | str | bool | None] = Field(default_factory=dict)


class ImplementationMetrics(BaseModel):
    files_changed: int = Field(default=0, ge=0)
    lines_added: int = Field(default=0, ge=0)
    lines_deleted: int = Field(default=0, ge=0)
    implementation_duration_seconds: float = Field(default=0.0, ge=0.0)
    requirement_coverage_ratio: float | None = Field(default=None, ge=0.0, le=1.0)


class TestingMetrics(BaseModel):
    tests_total: int = Field(default=0, ge=0)
    tests_passed: int = Field(default=0, ge=0)
    tests_failed: int = Field(default=0, ge=0)
    tests_skipped: int = Field(default=0, ge=0)
    test_pass_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    line_coverage_percent: float | None = Field(default=None, ge=0.0, le=100.0)
    test_generation_seconds: float = Field(default=0.0, ge=0.0)
    defects_detected: int = Field(default=0, ge=0)


class QualityMetrics(BaseModel):
    new_violations: int = Field(default=0, ge=0)
    baseline_violations: int = Field(default=0, ge=0)
    security_findings: int = Field(default=0, ge=0)
    critical_security_findings: int = Field(default=0, ge=0)
    cyclomatic_complexity_avg: float | None = Field(default=None, ge=0.0)
    duplication_percent: float | None = Field(default=None, ge=0.0, le=100.0)


class ReviewMetrics(BaseModel):
    findings_per_reviewer: dict[str, int] = Field(default_factory=dict)
    reviewer_agreement_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    verified_true_positives: int | None = Field(default=None, ge=0)
    verified_false_positives: int | None = Field(default=None, ge=0)
    review_duration_seconds: float = Field(default=0.0, ge=0.0)


class ScoringMetrics(BaseModel):
    overall_score: float | None = Field(default=None, ge=0.0, le=100.0)
    dimension_scores: dict[str, float | None] = Field(default_factory=dict)
    quality_gate_status: str = "incomplete"
    time_savings_ratio: float | None = None
