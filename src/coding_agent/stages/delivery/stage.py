from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, QualityGateOutcome, StageId
from coding_agent.core.errors import GovernanceViolationError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.workflow import DeliveryInput, DeliveryOutput


class DeliveryStage(BaseSDLCStage[DeliveryInput, DeliveryOutput]):
    """Guarded GitHub & Jira delivery stage (blocks unapproved or mock delivery)."""

    stage_id = StageId.DELIVERY
    version = "1.0.0"
    input_model = DeliveryInput
    output_model = DeliveryOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(
        self,
        validated_input: DeliveryInput,
        context: ExecutionContext,
    ) -> tuple[
        DeliveryOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        if context.execution_mode == ExecutionMode.MOCK or validated_input.final_approval.is_mock:
            raise GovernanceViolationError(
                "Mock runs cannot execute real GitHub or Jira delivery."
            )
        blocking: list[str] = []
        if validated_input.quality_gate_outcome != QualityGateOutcome.PASSED:
            blocking.append(f"Quality gate did not pass ({validated_input.quality_gate_outcome.value}).")
        if not validated_input.final_approval.production_delivery_authorized:
            blocking.append("Final human approval has not authorized production delivery.")

        output = DeliveryOutput(
            delivered=False,
            dry_run=True,
            branch_name=validated_input.workspace.implementation_branch,
            pull_request_url=None,
            jira_updated=False,
            definition_of_done_satisfied=False,
            blocking_reasons=blocking or ["Live GitHub PR delivery requires explicit operator activation."],
            summary="Dry-run delivery check completed without modifying GitHub or Jira.",
            is_mock=False,
        )
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="delivery_result",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=context.execution_mode,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MEASURED,
            artifact_size_bytes=ref.size_bytes,
            stage_success_rate=1.0 if not blocking else 0.0,
        )
        provider = ProviderInfo(provider="delivery_guard", model="dry_run_v1", is_mock=False)
        return output, metrics, provider, [], [ref]


class MockDeliveryStage(BaseSDLCStage[DeliveryInput, DeliveryOutput]):
    """Mock delivery stage that strictly performs a no-op dry run (no GitHub/Jira writes)."""

    stage_id = StageId.DELIVERY
    version = "1.0.0"
    input_model = DeliveryInput
    output_model = DeliveryOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

    def _run(
        self,
        validated_input: DeliveryInput,
        context: ExecutionContext,
    ) -> tuple[
        DeliveryOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        output = DeliveryOutput(
            delivered=False,
            dry_run=True,
            branch_name=validated_input.workspace.implementation_branch,
            pull_request_url=None,
            jira_updated=False,
            definition_of_done_satisfied=False,
            blocking_reasons=["Mock execution cannot trigger real delivery or satisfy Definition of Done."],
            summary="[MOCK] Simulated dry-run delivery; no GitHub branches, PRs, or Jira tickets were modified.",
            is_mock=True,
        )
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="delivery_result",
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
        provider = ProviderInfo(provider="mock", model="dry-run-delivery", is_mock=True)
        return output, metrics, provider, [], [ref]
