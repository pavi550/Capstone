from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import (
    DataProvenance,
    ExecutionMode,
    QualityGateOutcome,
    Severity,
    StageId,
)
from coding_agent.core.errors import StageExecutionError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, QualityMetrics, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.quality import NormalizedFinding, QualityInput, QualityOutput


class QualityStage(BaseSDLCStage[QualityInput, QualityOutput]):
    """Public stage entrypoint for real Quality & Security Analysis (owned by Quality Team)."""

    stage_id = StageId.QUALITY
    version = "1.0.0"
    input_model = QualityInput
    output_model = QualityOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(self, validated_input: QualityInput, context: ExecutionContext):
        raise StageExecutionError(
            "Real Quality/Security adapters (SonarQube, Checkstyle, PMD, SpotBugs, OWASP) "
            "are not yet connected. Use --mode mock during parallel development."
        )


class MockQualityStage(BaseSDLCStage[QualityInput, QualityOutput]):
    """Deterministic CP-3 mock quality & security analysis stage."""

    stage_id = StageId.QUALITY
    version = "1.0.0"
    input_model = QualityInput
    output_model = QualityOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

    def _run(
        self,
        validated_input: QualityInput,
        context: ExecutionContext,
    ) -> tuple[
        QualityOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        baseline_finding = NormalizedFinding(
            finding_id="Q-BASE-001",
            tool="pmd",
            rule_id="TooManyMethods",
            category="maintainability",
            severity=Severity.LOW,
            introduced_in_change=False,
            verified=False,
            file_path="src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java",
            line_number=42,
            message="[MOCK BASELINE] Pre-existing controller method count advisory.",
        )
        new_style_finding = NormalizedFinding(
            finding_id="Q-NEW-001",
            tool="checkstyle",
            rule_id="MagicNumber",
            category="coding_standard",
            severity=Severity.INFO,
            introduced_in_change=True,
            verified=False,
            file_path="src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java",
            line_number=82,
            message="[MOCK NEW] Consider extracting default page size constant.",
        )

        q_metrics = QualityMetrics(
            new_violations=1,
            baseline_violations=1,
            security_findings=0,
            critical_security_findings=0,
            cyclomatic_complexity_avg=2.4,
            duplication_percent=0.0,
        )
        output = QualityOutput(
            static_analysis_findings=[baseline_finding],
            security_findings=[],
            code_smells=[],
            maintainability_findings=[baseline_finding],
            coding_standard_violations=[new_style_finding],
            dependency_vulnerabilities=[],
            complexity_metrics={"cyclomatic_complexity_avg": 2.4},
            duplication_metrics={"duplication_percent": 0.0},
            quality_gate_status=QualityGateOutcome.BLOCKED_MOCK,
            evidence_references=["mock://checkstyle/report.xml", "mock://pmd/report.xml"],
            metrics=q_metrics,
            is_mock=True,
        )
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="quality_result",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=ExecutionMode.MOCK,
            upstream_artifact_ids=[validated_input.implementation_artifact_id],
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MOCK,
            artifact_size_bytes=ref.size_bytes,
            files_processed=2,
            stage_success_rate=1.0,
            stage_specific={
                "new_violations": q_metrics.new_violations,
                "baseline_violations": q_metrics.baseline_violations,
                "security_findings": q_metrics.security_findings,
            },
        )
        provider = ProviderInfo(provider="mock", model="deterministic-quality-adapters", is_mock=True)
        return output, metrics, provider, [], [ref]
