from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, QualityGateOutcome, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.workflow import FinalApprovalInput, FinalApprovalOutput


def _evaluate_final_approval(
    validated_input: FinalApprovalInput,
    *,
    is_mock: bool,
) -> FinalApprovalOutput:
    blocking: list[str] = list(validated_input.hard_gate_failures)
    if is_mock or validated_input.upstream_contains_mock or validated_input.quality_gate_outcome == QualityGateOutcome.BLOCKED_MOCK:
        blocking.append("Mock execution cannot satisfy production final approval.")
        return FinalApprovalOutput(
            decision="blocked_mock",
            production_delivery_authorized=False,
            reviewer=validated_input.reviewer or "mock-governance-gate",
            feedback=validated_input.feedback or "Blocked from production delivery because run contains mock data.",
            blocking_reasons=blocking,
            is_mock=True,
        )

    if validated_input.quality_gate_outcome != QualityGateOutcome.PASSED:
        blocking.append(f"Quality gate outcome is '{validated_input.quality_gate_outcome.value}'.")

    authorized = validated_input.decision == "approved" and not blocking
    return FinalApprovalOutput(
        decision=validated_input.decision,
        production_delivery_authorized=authorized,
        reviewer=validated_input.reviewer,
        feedback=validated_input.feedback,
        blocking_reasons=blocking,
        is_mock=False,
    )


class FinalApprovalStage(BaseSDLCStage[FinalApprovalInput, FinalApprovalOutput]):
    """Final human-in-the-loop governance gate before delivery."""

    stage_id = StageId.FINAL_APPROVAL
    version = "1.0.0"
    input_model = FinalApprovalInput
    output_model = FinalApprovalOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(
        self,
        validated_input: FinalApprovalInput,
        context: ExecutionContext,
    ) -> tuple[
        FinalApprovalOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        output = _evaluate_final_approval(validated_input, is_mock=False)
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="final_approval",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=context.execution_mode,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MEASURED,
            artifact_size_bytes=ref.size_bytes,
            stage_success_rate=1.0 if output.production_delivery_authorized else 0.0,
        )
        provider = ProviderInfo(provider="human_gate", model="final_approval_v1", is_mock=False)
        return output, metrics, provider, [], [ref]


class MockFinalApprovalStage(BaseSDLCStage[FinalApprovalInput, FinalApprovalOutput]):
    """Mock final approval stage (strictly blocks production delivery authorization)."""

    stage_id = StageId.FINAL_APPROVAL
    version = "1.0.0"
    input_model = FinalApprovalInput
    output_model = FinalApprovalOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

    def _run(
        self,
        validated_input: FinalApprovalInput,
        context: ExecutionContext,
    ) -> tuple[
        FinalApprovalOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        output = _evaluate_final_approval(validated_input, is_mock=True)
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="final_approval",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=ExecutionMode.MOCK,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MOCK,
            artifact_size_bytes=ref.size_bytes,
            stage_success_rate=1.0,
        )
        provider = ProviderInfo(provider="mock", model="deterministic-approval", is_mock=True)
        return output, metrics, provider, [], [ref]
