from coding_agent.agents.implementation_planner import (
    break_down_requirement,
    generate_implementation_plan,
)
from coding_agent.agents.requirement_analyzer import analyze_requirement
from coding_agent.config import settings
from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.planning import ApprovalState
from coding_agent.schemas.workflow import PlanningStageInput, PlanningStageOutput


class PlanningStage(BaseSDLCStage[PlanningStageInput, PlanningStageOutput]):
    """Real planning stage wrapping the existing 3-agent requirement & planning pipeline."""

    stage_id = StageId.PLANNING
    version = "1.0.0"
    input_model = PlanningStageInput
    output_model = PlanningStageOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(
        self,
        validated_input: PlanningStageInput,
        context: ExecutionContext,
    ) -> tuple[
        PlanningStageOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        analysis = analyze_requirement(validated_input.requirement)
        breakdown = break_down_requirement(analysis)
        plan = generate_implementation_plan(analysis, breakdown)
        traceability = {
            f"AC{idx}": [task.task_id for task in breakdown.tasks]
            for idx, _ in enumerate(validated_input.requirement.acceptance_criteria, start=1)
        }
        output = PlanningStageOutput(
            requirement=validated_input.requirement,
            jira_ticket=validated_input.jira_ticket,
            analysis=analysis,
            breakdown=breakdown,
            plan=plan,
            approval=ApprovalState(status="pending"),
            requirement_traceability=traceability,
            is_mock=False,
        )
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="implementation_plan",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=context.execution_mode,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MEASURED,
            llm_request_count=3,
            artifact_size_bytes=ref.size_bytes,
            stage_success_rate=1.0,
            stage_specific={"tasks_count": len(breakdown.tasks)},
        )
        provider = ProviderInfo(
            provider=settings.llm_provider,
            model=settings.llm_model,
            is_mock=False,
        )
        return output, metrics, provider, [], [ref]
