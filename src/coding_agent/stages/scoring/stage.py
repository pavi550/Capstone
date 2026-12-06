from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.scoring import ScoringInput, ScoringOutput
from coding_agent.stages.scoring.service import evaluate_scoring


class ScoringStage(BaseSDLCStage[ScoringInput, ScoringOutput]):
    """Deterministic configurable scoring & quality gate stage."""

    stage_id = StageId.SCORING
    version = "1.0.0"
    input_model = ScoringInput
    output_model = ScoringOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(
        self,
        validated_input: ScoringInput,
        context: ExecutionContext,
    ) -> tuple[
        ScoringOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        output = evaluate_scoring(validated_input, is_mock=False)
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="scoring_result",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=context.execution_mode,
            upstream_artifact_ids=output.evidence_references,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MEASURED,
            artifact_size_bytes=ref.size_bytes,
            stage_success_rate=1.0,
            stage_specific={
                "overall_weighted_score": output.overall_weighted_score,
                "quality_gate_outcome": output.quality_gate_outcome.value,
            },
        )
        provider = ProviderInfo(provider="deterministic", model="scoring_engine_v1", is_mock=False)
        return output, metrics, provider, [], [ref]


class MockScoringStage(BaseSDLCStage[ScoringInput, ScoringOutput]):
    """Mock scoring stage using the same deterministic scoring rules with mock provenance."""

    stage_id = StageId.SCORING
    version = "1.0.0"
    input_model = ScoringInput
    output_model = ScoringOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

    def _run(
        self,
        validated_input: ScoringInput,
        context: ExecutionContext,
    ) -> tuple[
        ScoringOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        output = evaluate_scoring(
            validated_input.model_copy(update={"upstream_contains_mock": True}),
            is_mock=True,
        )
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="scoring_result",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=ExecutionMode.MOCK,
            upstream_artifact_ids=output.evidence_references,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MOCK,
            artifact_size_bytes=ref.size_bytes,
            stage_success_rate=1.0,
            stage_specific={
                "overall_weighted_score": output.overall_weighted_score,
                "quality_gate_outcome": output.quality_gate_outcome.value,
            },
        )
        provider = ProviderInfo(provider="mock", model="deterministic-scoring", is_mock=True)
        return output, metrics, provider, [], [ref]
