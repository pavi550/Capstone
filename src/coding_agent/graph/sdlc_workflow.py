import time
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import QualityGateOutcome, StageId, StageStatus
from coding_agent.core.execution_context import ExecutionContext, WorkspaceRef
from coding_agent.core.stage_registry import StageRegistry
from coding_agent.graph.checkpoint_manager import CheckpointManager, default_checkpoint_manager
from coding_agent.graph.stage_router import downstream_stages_to_invalidate
from coding_agent.schemas.implementation import ImplementationInput, ImplementationOutput
from coding_agent.schemas.planning import RequirementInput
from coding_agent.schemas.quality import QualityInput, QualityOutput
from coding_agent.schemas.review import CodeReviewInput, CodeReviewOutput
from coding_agent.schemas.scoring import ManualBaseline, ScoringInput, ScoringOutput
from coding_agent.schemas.testing import TestingInput, TestingOutput
from coding_agent.schemas.workflow import (
    DeliveryInput,
    DeliveryOutput,
    FinalApprovalInput,
    FinalApprovalOutput,
    PlanningStageInput,
    PlanningStageOutput,
    PlanValidationInput,
    PlanValidationOutput,
    RepositoryContextInput,
    RepositoryContextOutput,
    WorkflowRunRequest,
    WorkflowRunResult,
)
from coding_agent.stages.registry import get_default_registry


def _merge_dict(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(left or {})
    merged.update(right or {})
    return merged


def _append_unique_artifacts(
    left: list[ArtifactReference] | None,
    right: list[ArtifactReference] | None,
) -> list[ArtifactReference]:
    seen = {item.artifact_id for item in (left or [])}
    out = list(left or [])
    for item in right or []:
        if item.artifact_id not in seen:
            seen.add(item.artifact_id)
            out.append(item)
    return out


def _append_strings(left: list[str] | None, right: list[str] | None) -> list[str]:
    out = list(left or [])
    for item in right or []:
        if item not in out:
            out.append(item)
    return out


class SDLCWorkflowState(TypedDict, total=False):
    context: ExecutionContext
    requirement: RequirementInput
    stage_variants: dict[str, str]
    # Stage outputs stored in distinct fields to avoid parallel fan-out conflicts
    planning_output: PlanningStageOutput
    repository_context_output: RepositoryContextOutput
    plan_validation_output: PlanValidationOutput
    implementation_output: ImplementationOutput
    testing_output: TestingOutput
    quality_output: QualityOutput
    initial_review_output: CodeReviewOutput
    consolidated_review_output: CodeReviewOutput
    scoring_output: ScoringOutput
    final_approval_output: FinalApprovalOutput
    delivery_output: DeliveryOutput
    # Shared reduced metadata
    stage_statuses: Annotated[dict[str, str], _merge_dict]
    artifacts: Annotated[list[ArtifactReference], _append_unique_artifacts]
    warnings: Annotated[list[str], _append_strings]
    errors: Annotated[list[str], _append_strings]
    execution_order: Annotated[list[str], _append_strings]
    definition_of_done_satisfied: bool


def create_sdlc_workflow(
    registry: StageRegistry | None = None,
    checkpoint_manager: CheckpointManager | None = None,
):
    """Compile the end-to-end modular SDLC LangGraph skeleton with parallel evaluation fan-out."""
    reg = registry or get_default_registry()
    cp = checkpoint_manager or default_checkpoint_manager

    def _stage_variant(state: SDLCWorkflowState, stage_id: StageId) -> str:
        return state.get("stage_variants", {}).get(stage_id.value, "default")

    def planning_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        stage = reg.get_stage(
            StageId.PLANNING,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.PLANNING),
        )
        res = stage.execute(PlanningStageInput(requirement=state["requirement"]), ctx)
        return {
            "planning_output": res.output,
            "stage_statuses": {StageId.PLANNING.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["planning"],
        }

    def repository_context_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        stage = reg.get_stage(
            StageId.REPOSITORY_CONTEXT,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.REPOSITORY_CONTEXT),
        )
        res = stage.execute(
            RepositoryContextInput(
                requirement=state["requirement"],
                target_repository_path=ctx.target_repository,
                include_github_context=not ctx.is_mock,
            ),
            ctx,
        )
        return {
            "repository_context_output": res.output,
            "stage_statuses": {StageId.REPOSITORY_CONTEXT.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["repository_context"],
        }

    def plan_validation_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        plan_out = state["planning_output"]
        repo_out = state["repository_context_output"]
        stage = reg.get_stage(
            StageId.PLAN_VALIDATION,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.PLAN_VALIDATION),
        )
        res = stage.execute(
            PlanValidationInput(
                requirement=plan_out.requirement,
                plan=plan_out.plan,
                repository_context=repo_out,
                approval=plan_out.approval,
            ),
            ctx,
        )
        return {
            "plan_validation_output": res.output,
            "stage_statuses": {StageId.PLAN_VALIDATION.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["plan_validation"],
        }

    def implementation_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        plan_out = state["planning_output"]
        repo_out = state["repository_context_output"]
        stage = reg.get_stage(
            StageId.IMPLEMENTATION,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.IMPLEMENTATION),
        )
        workspace = ctx.workspace or WorkspaceRef(
            target_repository=ctx.target_repository,
            baseline_commit=repo_out.baseline_commit,
            run_id=ctx.run_id,
            workspace_path=f"workspace/{ctx.run_id}/implementation",
            implementation_branch=f"feature/{(ctx.jira_issue_key or 'sdlc').lower()}-{ctx.run_id[:8]}",
            ownership="writable_implementation",
            authorized=True,
        )
        res = stage.execute(
            ImplementationInput(
                requirement=plan_out.requirement,
                approved_plan=plan_out.plan,
                task_breakdown=plan_out.breakdown,
                repository_context_summary=repo_out.summary,
                relevant_source_files=repo_out.relevant_source_files,
                relevant_test_files=repo_out.relevant_test_files,
                baseline_commit=repo_out.baseline_commit,
                workspace=workspace,
                coding_standards=repo_out.coding_standards,
                strategy="mock" if ctx.is_mock else "context_aware",
            ),
            ctx,
        )
        return {
            "implementation_output": res.output,
            "stage_statuses": {StageId.IMPLEMENTATION.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["implementation"],
        }

    # --- Parallel fan-out nodes (all consume immutable implementation artifact) ---

    def testing_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        impl_out = state["implementation_output"]
        plan_out = state["planning_output"]
        repo_out = state["repository_context_output"]
        stage = reg.get_stage(
            StageId.TESTING,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.TESTING),
        )
        test_ws = impl_out.workspace.model_copy(
            update={
                "workspace_path": f"workspace/{ctx.run_id}/testing",
                "ownership": "isolated_test",
            }
        )
        res = stage.execute(
            TestingInput(
                implementation_artifact_id=impl_out.implementation_artifact_id,
                workspace=test_ws,
                unified_diff=impl_out.unified_diff,
                acceptance_criteria=plan_out.requirement.acceptance_criteria,
                testing_criteria=plan_out.requirement.testing_criteria,
                existing_test_files=repo_out.relevant_test_files,
            ),
            ctx,
        )
        return {
            "testing_output": res.output,
            "stage_statuses": {StageId.TESTING.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["testing"],
        }

    def quality_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        impl_out = state["implementation_output"]
        repo_out = state["repository_context_output"]
        stage = reg.get_stage(
            StageId.QUALITY,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.QUALITY),
        )
        qual_ws = impl_out.workspace.model_copy(
            update={
                "workspace_path": f"workspace/{ctx.run_id}/quality",
                "ownership": "isolated_quality",
            }
        )
        res = stage.execute(
            QualityInput(
                implementation_artifact_id=impl_out.implementation_artifact_id,
                unified_diff=impl_out.unified_diff,
                repository_context_summary=repo_out.summary,
                workspace=qual_ws,
                quality_policy_ref=ctx.quality_policy_ref,
            ),
            ctx,
        )
        return {
            "quality_output": res.output,
            "stage_statuses": {StageId.QUALITY.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["quality"],
        }

    def initial_code_review_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        impl_out = state["implementation_output"]
        plan_out = state["planning_output"]
        repo_out = state["repository_context_output"]
        stage = reg.get_stage(
            StageId.CODE_REVIEW,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.CODE_REVIEW),
        )
        res = stage.execute(
            CodeReviewInput(
                requirement=plan_out.requirement,
                approved_plan=plan_out.plan,
                repository_context_summary=repo_out.summary,
                unified_diff=impl_out.unified_diff,
                implementation_artifact_id=impl_out.implementation_artifact_id,
                phase="initial",
            ),
            ctx,
        )
        return {
            "initial_review_output": res.output,
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["initial_code_review"],
        }

    # --- Fan-in node: waits for testing, quality, and initial_code_review ---

    def consolidated_code_review_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        impl_out = state["implementation_output"]
        plan_out = state["planning_output"]
        repo_out = state["repository_context_output"]
        test_out = state["testing_output"]
        qual_out = state["quality_output"]
        stage = reg.get_stage(
            StageId.CODE_REVIEW,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.CODE_REVIEW),
        )
        critical_sec_ids = [
            f.finding_id
            for f in qual_out.security_findings
            if f.verified and f.severity.value == "critical"
        ]
        res = stage.execute(
            CodeReviewInput(
                requirement=plan_out.requirement,
                approved_plan=plan_out.plan,
                repository_context_summary=repo_out.summary,
                unified_diff=impl_out.unified_diff,
                implementation_artifact_id=impl_out.implementation_artifact_id,
                testing_artifact_id=test_out.logs_artifact_id,
                quality_artifact_id=f"{ctx.run_id}:quality:quality_result:v1",
                testing_passed=(len(test_out.failed_tests) == 0),
                verified_critical_security_findings=critical_sec_ids,
                phase="consolidated",
            ),
            ctx,
        )
        return {
            "consolidated_review_output": res.output,
            "stage_statuses": {StageId.CODE_REVIEW.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["consolidated_code_review"],
        }

    def scoring_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        plan_out = state["planning_output"]
        impl_out = state["implementation_output"]
        test_out = state["testing_output"]
        qual_out = state["quality_output"]
        rev_out = state["consolidated_review_output"]
        stage = reg.get_stage(
            StageId.SCORING,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.SCORING),
        )
        upstream_mock = any(
            getattr(out, "is_mock", False)
            for out in (plan_out, impl_out, test_out, qual_out, rev_out)
        )
        res = stage.execute(
            ScoringInput(
                requirement_title=plan_out.requirement.title,
                implementation_artifact_id=impl_out.implementation_artifact_id,
                testing_artifact_id=test_out.logs_artifact_id,
                quality_artifact_id=f"{ctx.run_id}:quality:quality_result:v1",
                review_artifact_id=f"{ctx.run_id}:code_review:code_review_result:v1",
                functional_completeness_ratio=impl_out.metrics.requirement_coverage_ratio,
                tests_total=test_out.metrics.tests_total,
                tests_passed=test_out.metrics.tests_passed,
                tests_failed=test_out.metrics.tests_failed,
                line_coverage_percent=test_out.coverage.line_coverage_percent,
                new_quality_violations=qual_out.metrics.new_violations,
                verified_critical_security_findings=qual_out.metrics.critical_security_findings,
                high_security_findings=qual_out.metrics.security_findings,
                maintainability_violations=len(qual_out.maintainability_findings),
                reviewer_agreement_ratio=rev_out.agreement.agreement_ratio,
                review_blocking_findings=1 if rev_out.verdict.value == "block" else 0,
                human_plan_approved=(plan_out.approval.status == "approved"),
                scoring_config_ref=ctx.scoring_policy_ref,
                manual_baseline=ManualBaseline(
                    baseline_id="unconfigured",
                    manual_duration_seconds=3600.0 if ctx.is_mock else None,
                ),
                upstream_contains_mock=upstream_mock,
            ),
            ctx,
        )
        return {
            "scoring_output": res.output,
            "stage_statuses": {StageId.SCORING.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["scoring"],
        }

    def final_approval_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        score_out = state["scoring_output"]
        rev_out = state["consolidated_review_output"]
        stage = reg.get_stage(
            StageId.FINAL_APPROVAL,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.FINAL_APPROVAL),
        )
        res = stage.execute(
            FinalApprovalInput(
                requirement_title=state["requirement"].title,
                quality_gate_outcome=score_out.quality_gate_outcome,
                overall_score=score_out.overall_weighted_score,
                hard_gate_failures=score_out.hard_gate_failures,
                review_verdict=rev_out.verdict.value,
                decision="approved" if ctx.is_mock else "pending",
                upstream_contains_mock=score_out.is_mock,
            ),
            ctx,
        )
        return {
            "final_approval_output": res.output,
            "stage_statuses": {StageId.FINAL_APPROVAL.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["final_approval"],
        }

    def delivery_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        impl_out = state["implementation_output"]
        score_out = state["scoring_output"]
        final_out = state["final_approval_output"]
        stage = reg.get_stage(
            StageId.DELIVERY,
            mode=ctx.execution_mode,
            variant=_stage_variant(state, StageId.DELIVERY),
        )
        res = stage.execute(
            DeliveryInput(
                jira_issue_key=ctx.jira_issue_key,
                implementation_artifact_id=impl_out.implementation_artifact_id,
                workspace=impl_out.workspace.model_copy(update={"ownership": "read_only"}),
                final_approval=final_out,
                quality_gate_outcome=score_out.quality_gate_outcome,
                dry_run=True,
            ),
            ctx,
        )
        return {
            "delivery_output": res.output,
            "stage_statuses": {StageId.DELIVERY.value: res.status.value},
            "artifacts": res.artifacts,
            "warnings": res.warnings,
            "execution_order": ["delivery"],
            "definition_of_done_satisfied": res.output.definition_of_done_satisfied,
        }

    def definition_of_done_node(state: SDLCWorkflowState) -> dict[str, Any]:
        ctx = state["context"]
        manager = ArtifactManager(ctx.artifact_root)
        summary_payload = {
            "run_id": ctx.run_id,
            "thread_id": ctx.thread_id,
            "execution_mode": ctx.execution_mode.value,
            "stage_statuses": state.get("stage_statuses", {}),
            "execution_order": state.get("execution_order", []),
            "quality_gate_outcome": state["scoring_output"].quality_gate_outcome.value,
            "definition_of_done_satisfied": bool(state.get("definition_of_done_satisfied", False)),
            "artifact_count": len(state.get("artifacts", [])),
        }
        ref = manager.save_json(
            run_id=ctx.run_id,
            stage="workflow",
            artifact_name="workflow_summary",
            payload=summary_payload,
            baseline_commit=ctx.repository_baseline_commit,
            execution_mode=ctx.execution_mode,
        )
        return {
            "artifacts": [ref],
            "execution_order": ["definition_of_done"],
        }

    builder = StateGraph(SDLCWorkflowState)
    builder.add_node("planning", planning_node)
    builder.add_node("repository_context", repository_context_node)
    builder.add_node("plan_validation", plan_validation_node)
    builder.add_node("implementation", implementation_node)
    builder.add_node("testing", testing_node)
    builder.add_node("quality", quality_node)
    builder.add_node("initial_code_review", initial_code_review_node)
    builder.add_node("consolidated_code_review", consolidated_code_review_node)
    builder.add_node("scoring", scoring_node)
    builder.add_node("final_approval", final_approval_node)
    builder.add_node("delivery", delivery_node)
    builder.add_node("definition_of_done", definition_of_done_node)

    builder.add_edge(START, "planning")
    builder.add_edge("planning", "repository_context")
    builder.add_edge("repository_context", "plan_validation")
    builder.add_edge("plan_validation", "implementation")

    # Parallel fan-out from immutable implementation artifact
    builder.add_edge("implementation", "testing")
    builder.add_edge("implementation", "quality")
    builder.add_edge("implementation", "initial_code_review")

    # Explicit fan-in join: consolidated_code_review waits for all 3 parallel branches
    builder.add_edge(["testing", "quality", "initial_code_review"], "consolidated_code_review")
    builder.add_edge("consolidated_code_review", "scoring")
    builder.add_edge("scoring", "final_approval")
    builder.add_edge("final_approval", "delivery")
    builder.add_edge("delivery", "definition_of_done")
    builder.add_edge("definition_of_done", END)

    return builder.compile(checkpointer=cp.checkpointer)


sdlc_workflow_graph = create_sdlc_workflow()


def run_sdlc_workflow(
    request: WorkflowRunRequest,
    *,
    registry: StageRegistry | None = None,
    checkpoint_manager: CheckpointManager | None = None,
    artifact_root: str = "artifacts",
) -> WorkflowRunResult:
    """Execute the full modular SDLC LangGraph skeleton and return a typed summary."""
    cp = checkpoint_manager or default_checkpoint_manager
    graph = (
        sdlc_workflow_graph
        if registry is None and checkpoint_manager is None
        else create_sdlc_workflow(registry=registry, checkpoint_manager=cp)
    )
    ctx = ExecutionContext(
        jira_issue_key=request.jira_issue_key,
        target_repository=request.target_repository,
        repository_baseline_commit=request.baseline_commit,
        artifact_root=artifact_root,
        execution_mode=request.execution_mode,
    )
    cp.bind_run(ctx.run_id, ctx.thread_id)

    started = time.perf_counter()
    final_state = graph.invoke(
        {
            "context": ctx,
            "requirement": request.requirement,
            "stage_variants": request.stage_variants,
        },
        config=cp.config_for(ctx.thread_id),
    )
    elapsed = round(time.perf_counter() - started, 4)

    stage_statuses = {
        StageId(k): StageStatus(v) for k, v in final_state.get("stage_statuses", {}).items()
    }
    scoring_out = final_state.get("scoring_output")
    gate = scoring_out.quality_gate_outcome if scoring_out else QualityGateOutcome.INCOMPLETE

    return WorkflowRunResult(
        run_id=ctx.run_id,
        thread_id=ctx.thread_id,
        execution_mode=ctx.execution_mode,
        status=StageStatus.COMPLETED,
        stage_statuses=stage_statuses,
        artifacts=list(final_state.get("artifacts", [])),
        quality_gate_outcome=gate,
        definition_of_done_satisfied=bool(final_state.get("definition_of_done_satisfied", False)),
        warnings=list(final_state.get("warnings", [])),
        errors=list(final_state.get("errors", [])),
        total_execution_seconds=elapsed,
    )


def get_workflow_snapshot(
    run_id: str,
    *,
    checkpoint_manager: CheckpointManager | None = None,
    graph=None,
) -> dict[str, Any] | None:
    cp = checkpoint_manager or default_checkpoint_manager
    thread_id = cp.get_thread_id(run_id)
    if not thread_id:
        return None
    active_graph = graph or sdlc_workflow_graph
    snap = active_graph.get_state(cp.config_for(thread_id))
    if not snap.values:
        return None
    values = snap.values
    return {
        "run_id": run_id,
        "thread_id": thread_id,
        "stage_statuses": values.get("stage_statuses", {}),
        "execution_order": values.get("execution_order", []),
        "artifact_count": len(values.get("artifacts", [])),
        "artifacts": [a.model_dump(mode="json") for a in values.get("artifacts", [])],
        "definition_of_done_satisfied": bool(values.get("definition_of_done_satisfied", False)),
        "warnings": values.get("warnings", []),
        "errors": values.get("errors", []),
    }


def invalidate_downstream_for_retry(
    run_id: str,
    stage_id: StageId,
    *,
    checkpoint_manager: CheckpointManager | None = None,
    graph=None,
) -> dict[str, Any]:
    """Preserve upstream artifacts and explicitly mark downstream stages pending for retry."""
    cp = checkpoint_manager or default_checkpoint_manager
    thread_id = cp.get_thread_id(run_id)
    if not thread_id:
        raise ValueError(f"Workflow run '{run_id}' not found.")
    active_graph = graph or sdlc_workflow_graph
    config = cp.config_for(thread_id)
    snap = active_graph.get_state(config)
    if not snap.values:
        raise ValueError(f"Workflow checkpoint for '{run_id}' is empty.")

    to_invalidate = (stage_id, *downstream_stages_to_invalidate(stage_id))
    updated_statuses = {sid.value: StageStatus.PENDING.value for sid in to_invalidate}
    active_graph.update_state(config, {"stage_statuses": updated_statuses})
    return {
        "run_id": run_id,
        "thread_id": thread_id,
        "retried_stage": stage_id.value,
        "invalidated_stages": [sid.value for sid in to_invalidate],
        "preserved_artifacts": len(snap.values.get("artifacts", [])),
    }
