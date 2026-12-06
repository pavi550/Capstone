from coding_agent.agents.validation_executor import run_validation_agent
from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import (
    DataProvenance,
    ExecutionMode,
    QualityGateOutcome,
    Severity,
    StageId,
)
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, QualityMetrics, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.execution import IntegrationResult, TestingEvidenceRecord
from coding_agent.schemas.planning import RequirementInput
from coding_agent.schemas.quality import NormalizedFinding, QualityInput, QualityOutput


class QualityStage(BaseSDLCStage[QualityInput, QualityOutput]):
    """Public stage entrypoint for real Quality, Security & Guardrail Validation."""

    stage_id = StageId.QUALITY
    version = "1.0.0"
    input_model = QualityInput
    output_model = QualityOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(self, validated_input: QualityInput, context: ExecutionContext):
        val = run_validation_agent(
            workspace_path=validated_input.workspace.workspace_path,
            requirement=RequirementInput(title="Quality Validation", description=validated_input.repository_context_summary),
            integration=IntegrationResult(
                succeeded=True,
                integrated_files=[],
                unified_diff=validated_input.unified_diff,
            ),
            testing_evidence=TestingEvidenceRecord(
                build_succeeded=True,
                evidence_verified=bool(validated_input.testing_artifact_id),
            ),
        )
        sec_findings = [
            NormalizedFinding(
                finding_id=f"SEC-{idx:03d}",
                tool="validation_guardrails",
                rule_id=str(f.get("rule_id", "SEC")),
                category="security",
                severity=Severity(str(f.get("severity", "high"))),
                introduced_in_change=True,
                verified=True,
                file_path=str(f.get("file_path", "diff")),
                line_number=f.get("line_number"),
                message=str(f.get("message", "")),
            )
            for idx, f in enumerate(val.security_findings + val.secret_findings, start=1)
        ]
        static_findings = [
            NormalizedFinding(
                finding_id=f"ST-{idx:03d}",
                tool="validation_static",
                rule_id=str(f.get("rule_id", "STYLE")),
                category="maintainability",
                severity=Severity(str(f.get("severity", "low"))),
                introduced_in_change=True,
                verified=True,
                file_path=str(f.get("file_path", "diff")),
                line_number=f.get("line_number"),
                message=str(f.get("message", "")),
            )
            for idx, f in enumerate(val.static_findings, start=1)
        ]
        crit = sum(1 for f in sec_findings if f.severity == Severity.CRITICAL)
        high = sum(1 for f in sec_findings if f.severity == Severity.HIGH)
        gate_status = (
            QualityGateOutcome.FAILED
            if (crit > 0 or val.secret_findings or val.protected_file_violations)
            else QualityGateOutcome.PASSED
        )
        output = QualityOutput(
            static_analysis_findings=static_findings,
            security_findings=sec_findings,
            maintainability_findings=static_findings,
            quality_gate_status=gate_status,
            metrics=QualityMetrics(
                total_findings=len(sec_findings) + len(static_findings),
                new_findings=len(sec_findings) + len(static_findings),
                critical_findings=crit,
                high_findings=high,
                security_findings=len(sec_findings),
                maintainability_findings=len(static_findings),
            ),
            is_mock=False,
        )
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage_id=self.stage_id,
            artifact_type="quality_output",
            filename="quality_output.json",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=context.execution_mode,
            upstream_artifact_ids=[validated_input.implementation_artifact_id],
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MEASURED,
            artifact_size_bytes=ref.size_bytes,
            stage_success_rate=1.0 if gate_status == QualityGateOutcome.PASSED else 0.0,
        )
        provider = ProviderInfo(provider="validation_executor", model="guardrails_v1", is_mock=False)
        return output, metrics, provider, val.blocking_reasons, [ref]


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
