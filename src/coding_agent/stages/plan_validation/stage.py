from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.workflow import PlanValidationInput, PlanValidationOutput


def validate_plan_against_context(validated_input: PlanValidationInput, *, is_mock: bool) -> PlanValidationOutput:
    plan_approved = validated_input.approval.status == "approved"
    has_sources = bool(validated_input.repository_context.relevant_source_files)
    has_steps = bool(validated_input.plan.implementation_steps)
    missing: list[str] = []
    if not plan_approved:
        missing.append("Human plan approval is not in 'approved' state.")
    if not has_sources:
        missing.append("No relevant target repository source files identified.")
    if not has_steps:
        missing.append("Implementation plan contains no ordered implementation steps.")

    guardrails = {
        "human_plan_approved": plan_approved,
        "repository_context_present": has_sources,
        "implementation_steps_present": has_steps,
        "testing_strategy_present": bool(validated_input.plan.testing_strategy),
    }
    valid = all(guardrails.values())
    authorized = valid and not is_mock
    return PlanValidationOutput(
        valid=valid,
        plan_approved=plan_approved,
        implementation_authorized=authorized,
        validated_target_files=list(validated_input.repository_context.relevant_source_files),
        missing_context_items=missing,
        guardrail_checks=guardrails,
        summary=(
            "Plan validated against repository context."
            if valid
            else "Plan validation identified missing prerequisites."
        ),
        is_mock=is_mock,
    )


class PlanValidationStage(BaseSDLCStage[PlanValidationInput, PlanValidationOutput]):
    """Deterministic repository-aware plan validation & implementation authorization."""

    stage_id = StageId.PLAN_VALIDATION
    version = "1.0.0"
    input_model = PlanValidationInput
    output_model = PlanValidationOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(
        self,
        validated_input: PlanValidationInput,
        context: ExecutionContext,
    ) -> tuple[
        PlanValidationOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        output = validate_plan_against_context(validated_input, is_mock=False)
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="plan_validation",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=context.execution_mode,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MEASURED,
            artifact_size_bytes=ref.size_bytes,
            files_processed=len(output.validated_target_files),
            stage_success_rate=1.0 if output.valid else 0.0,
        )
        provider = ProviderInfo(provider="deterministic", model="plan_validator_v1", is_mock=False)
        return output, metrics, provider, [], [ref]


class MockPlanValidationStage(BaseSDLCStage[PlanValidationInput, PlanValidationOutput]):
    """Mock plan validation stage (never authorizes real repository modification)."""

    stage_id = StageId.PLAN_VALIDATION
    version = "1.0.0"
    input_model = PlanValidationInput
    output_model = PlanValidationOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

    def _run(
        self,
        validated_input: PlanValidationInput,
        context: ExecutionContext,
    ) -> tuple[
        PlanValidationOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        output = validate_plan_against_context(validated_input, is_mock=True)
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="plan_validation",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=ExecutionMode.MOCK,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MOCK,
            artifact_size_bytes=ref.size_bytes,
            files_processed=len(output.validated_target_files),
            stage_success_rate=1.0 if output.valid else 0.0,
        )
        provider = ProviderInfo(provider="mock", model="deterministic-validator", is_mock=True)
        return output, metrics, provider, [], [ref]
