from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.errors import StageExecutionError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics, TestingMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.testing import (
    CoverageSummary,
    TestCaseResult,
    TestingInput,
    TestingOutput,
)


class TestingStage(BaseSDLCStage[TestingInput, TestingOutput]):
    """Public stage entrypoint for real Testing Agent (owned by Testing Team)."""

    stage_id = StageId.TESTING
    version = "1.0.0"
    input_model = TestingInput
    output_model = TestingOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(self, validated_input: TestingInput, context: ExecutionContext):
        raise StageExecutionError(
            "Real Testing stage adapter (Maven Surefire/Failsafe/JaCoCo) is not yet connected. "
            "Use --mode mock during parallel development."
        )


class MockTestingStage(BaseSDLCStage[TestingInput, TestingOutput]):
    """Deterministic CP-3 mock testing stage (explicitly marks evidence as unverified mock)."""

    stage_id = StageId.TESTING
    version = "1.0.0"
    input_model = TestingInput
    output_model = TestingOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

    def _run(
        self,
        validated_input: TestingInput,
        context: ExecutionContext,
    ) -> tuple[
        TestingOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        cases = [
            TestCaseResult(
                test_id="OwnerControllerTests#testProcessFindFormByLastName",
                suite="regression",
                origin="existing",
                status="passed",
                duration_seconds=0.14,
                mapped_requirements=["AC1"],
            ),
            TestCaseResult(
                test_id="OwnerControllerTests#testProcessFindFormPaginationDefaultAndSecondPage",
                suite="integration",
                origin="generated",
                status="passed",
                duration_seconds=0.19,
                mapped_requirements=["AC1", "AC3"],
            ),
            TestCaseResult(
                test_id="OwnerControllerTests#testProcessFindFormClampsInvalidPageNumber",
                suite="unit",
                origin="generated",
                status="passed",
                duration_seconds=0.08,
                mapped_requirements=["AC2"],
            ),
        ]
        executed = [c.test_id for c in cases]
        passed = [c.test_id for c in cases if c.status == "passed"]
        failed = [c.test_id for c in cases if c.status == "failed"]
        skipped = [c.test_id for c in cases if c.status == "skipped"]

        mock_log = (
            "[MOCK SUREFIRE LOG - NOT REAL TEST EXECUTION]\n"
            "Tests run: 3, Failures: 0, Errors: 0, Skipped: 0\n"
        )
        manager = ArtifactManager(context.artifact_root)
        log_ref = manager.save_text(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="test_execution",
            extension="log",
            content=mock_log,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=ExecutionMode.MOCK,
            upstream_artifact_ids=[validated_input.implementation_artifact_id],
        )

        t_metrics = TestingMetrics(
            tests_total=len(cases),
            tests_passed=len(passed),
            tests_failed=len(failed),
            tests_skipped=len(skipped),
            test_pass_rate=1.0,
            line_coverage_percent=86.5,
            test_generation_seconds=0.04,
            defects_detected=0,
        )
        output = TestingOutput(
            generated_test_files=[
                "src/test/java/org/springframework/samples/petclinic/owner/OwnerControllerPaginationTests.java"
            ],
            existing_test_files_referenced=validated_input.existing_test_files
            or ["src/test/java/org/springframework/samples/petclinic/owner/OwnerControllerTests.java"],
            executed_test_ids=executed,
            passed_tests=passed,
            failed_tests=failed,
            skipped_tests=skipped,
            test_cases=cases,
            unit_test_summary={"total": 1, "passed": 1, "failed": 0},
            integration_test_summary={"total": 1, "passed": 1, "failed": 0},
            regression_test_summary={"total": 1, "passed": 1, "failed": 0},
            execution_logs_excerpt=mock_log,
            logs_artifact_id=log_ref.artifact_id,
            # Governance rule: mock runs never claim verified real test execution.
            execution_evidence_verified=False,
            coverage=CoverageSummary(
                line_coverage_percent=86.5,
                branch_coverage_percent=78.0,
                tool="jacoco",
                provenance=DataProvenance.MOCK,
            ),
            requirement_to_test_traceability={
                "AC1": [cases[0].test_id, cases[1].test_id],
                "AC2": [cases[2].test_id],
                "AC3": [cases[1].test_id],
            },
            metrics=t_metrics,
            is_mock=True,
        )
        result_ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="test_result",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=ExecutionMode.MOCK,
            upstream_artifact_ids=[validated_input.implementation_artifact_id, log_ref.artifact_id],
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MOCK,
            artifact_size_bytes=result_ref.size_bytes + log_ref.size_bytes,
            files_processed=len(output.generated_test_files) + len(output.existing_test_files_referenced),
            stage_success_rate=1.0,
            stage_specific={
                "tests_total": t_metrics.tests_total,
                "tests_passed": t_metrics.tests_passed,
                "line_coverage_percent": t_metrics.line_coverage_percent,
            },
        )
        provider = ProviderInfo(provider="mock", model="deterministic-surefire", is_mock=True)
        return output, metrics, provider, [], [log_ref, result_ref]
