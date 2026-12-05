from datetime import UTC, datetime

from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.planning import (
    ApprovalState,
    DevelopmentTask,
    ImplementationPlan,
    RequirementAnalysis,
    TaskBreakdown,
)
from coding_agent.schemas.workflow import PlanningStageInput, PlanningStageOutput


class MockPlanningStage(BaseSDLCStage[PlanningStageInput, PlanningStageOutput]):
    """Deterministic mock planning stage for independent downstream development."""

    stage_id = StageId.PLANNING
    version = "1.0.0"
    variant = "default"
    input_model = PlanningStageInput
    output_model = PlanningStageOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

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
        req = validated_input.requirement
        now = datetime.now(UTC).isoformat()
        analysis = RequirementAnalysis(
            summary=f"[MOCK] Structured analysis for {req.title}",
            functional_requirements=req.acceptance_criteria or [f"Implement {req.title}"],
            non_functional_requirements=[
                "Preserve Spring PetClinic backward compatibility and existing URLs.",
                "Maintain pagination response latency under 200ms for typical clinic datasets.",
            ],
            ambiguities=[],
            assumptions=["Default page size is 5 owners per page unless configured otherwise."],
            clarification_questions=[],
            testing_requirements=req.testing_criteria
            or ["OwnerControllerTests pagination unit and MockMvc tests"],
            testing_gaps=[],
        )
        breakdown = TaskBreakdown(
            tasks=[
                DevelopmentTask(
                    task_id="T1",
                    title="Verify pageable query in OwnerRepository",
                    description="Ensure findByLastNameStartingWith supports Pageable cleanly.",
                    dependencies=[],
                ),
                DevelopmentTask(
                    task_id="T2",
                    title="Update OwnerController pagination handling and bounds",
                    description="Validate page parameter (>=1), clamp out-of-range pages, expose pagination model attributes.",
                    dependencies=["T1"],
                ),
                DevelopmentTask(
                    task_id="T3",
                    title="Update ownersList.html navigation controls",
                    description="Display page numbers, previous/next controls, and preserve lastName filter.",
                    dependencies=["T2"],
                ),
                DevelopmentTask(
                    task_id="T4",
                    title="Add pagination unit and MockMvc tests",
                    description="Add boundary, empty result, and multi-page tests in OwnerControllerTests.",
                    dependencies=["T2", "T3"],
                ),
            ]
        )
        plan = ImplementationPlan(
            technical_approach=(
                "[MOCK] Use Spring Data Pageable in OwnerRepository and OwnerController with "
                "Thymeleaf pagination controls in ownersList.html."
            ),
            architecture_changes=[
                "OwnerController: guard invalid page indices and expose totalPages/currentPage",
                "ownersList.html: render pagination links preserving search query",
            ],
            implementation_steps=[
                "T1: Confirm OwnerRepository.findByLastNameStartingWith(String, Pageable)",
                "T2: Guard page < 1 and empty page bounds in OwnerController.processFindForm",
                "T3: Update ownersList.html pagination footer",
                "T4: Add MockMvc boundary and multi-page assertions in OwnerControllerTests",
            ],
            testing_strategy=[
                "Unit and MockMvc tests covering page=1, page=2, page<=0, and empty lastName search",
                "Regression run of existing OwnerControllerTests and OwnerTests",
            ],
            security_considerations=[
                "Validate page parameter to prevent negative offsets or DoS via huge page sizes",
            ],
            risks=[
                "Existing tests asserting exact model attribute names must remain compatible",
            ],
        )
        traceability = {
            f"AC{idx}": ["T2", "T3", "T4"]
            for idx, _ in enumerate(req.acceptance_criteria or ["AC1"], start=1)
        }
        output = PlanningStageOutput(
            requirement=req,
            jira_ticket=validated_input.jira_ticket,
            analysis=analysis,
            breakdown=breakdown,
            plan=plan,
            approval=ApprovalState(
                status="approved",
                feedback="[MOCK] Auto-approved for mock workflow execution.",
                reviewer="mock-reviewer",
                requested_at=now,
                decided_at=now,
            ),
            requirement_traceability=traceability,
            is_mock=True,
        )
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="implementation_plan",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=ExecutionMode.MOCK,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MOCK,
            llm_request_count=0,
            artifact_size_bytes=ref.size_bytes,
            stage_success_rate=1.0,
            stage_specific={"tasks_count": len(breakdown.tasks)},
        )
        provider = ProviderInfo(provider="mock", model="deterministic-cp3", is_mock=True)
        return output, metrics, provider, [], [ref]
