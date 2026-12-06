from pathlib import Path

from coding_agent.agents.coding_executor import run_coding_agent
from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.errors import StageExecutionError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.execution_journal import get_execution_journal
from coding_agent.core.metrics import ImplementationMetrics, ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.integrations.target_git_service import TargetGitService
from coding_agent.schemas.implementation import (
    FileChange,
    ImplementationInput,
    ImplementationOutput,
)


class ImplementationStage(BaseSDLCStage[ImplementationInput, ImplementationOutput]):
    """Real isolated-workspace Coding Agent stage."""

    stage_id = StageId.IMPLEMENTATION
    version = "1.0.0"
    variant = "default"
    input_model = ImplementationInput
    output_model = ImplementationOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(
        self,
        validated_input: ImplementationInput,
        context: ExecutionContext,
    ) -> tuple[
        ImplementationOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        validated_input.workspace.assert_writable_isolated()
        ws_path = Path(validated_input.workspace.workspace_path)
        if not ws_path.is_dir():
            raise StageExecutionError(
                f"Isolated implementation workspace does not exist: {ws_path}"
            )

        git_service = TargetGitService(journal=get_execution_journal())
        work = run_coding_agent(
            run_id=context.run_id,
            jira_issue_key=context.jira_issue_key or "SDLC-0",
            requirement=validated_input.requirement,
            approved_plan=validated_input.approved_plan,
            task_breakdown=validated_input.task_breakdown,
            repository_context_summary=validated_input.repository_context_summary,
            relevant_source_files=validated_input.relevant_source_files,
            coding_standards=validated_input.coding_standards,
            security_policies=validated_input.approved_plan.security_considerations,
            workspace_path=ws_path,
            base_commit_sha=validated_input.baseline_commit,
            git_service=git_service,
        )
        if work.status != "completed":
            raise StageExecutionError(work.error or "Coding Agent failed.")

        manager = ArtifactManager(context.artifact_root)
        diff_ref = manager.save_text(
            run_id=context.run_id,
            stage_id=self.stage_id,
            artifact_type="unified_diff",
            filename="implementation.diff",
            content=work.unified_diff,
            schema_version=self.output_schema_version,
            baseline_commit=validated_input.baseline_commit,
            execution_mode=context.execution_mode,
        )
        output = ImplementationOutput(
            implementation_artifact_id=f"impl-{context.run_id[:8]}",
            modified_files=[
                FileChange(path=p, change_type="modified", summary="Modified by Coding Agent")
                for p in work.modified_files
            ],
            created_files=[
                FileChange(path=p, change_type="created", summary="Created by Coding Agent")
                for p in work.created_files
            ],
            deleted_files=[
                FileChange(path=p, change_type="deleted", summary="Deleted by Coding Agent")
                for p in work.deleted_files
            ],
            unified_diff=work.unified_diff,
            diff_artifact_id=diff_ref.artifact_id,
            code_change_summary="; ".join(work.decisions) or "Code implementation completed.",
            requirement_to_change_mapping=work.requirement_mapping,
            workspace=validated_input.workspace,
            metrics=ImplementationMetrics(
                files_modified=len(work.modified_files),
                files_created=len(work.created_files),
                files_deleted=len(work.deleted_files),
            ),
            is_mock=False,
        )
        json_ref = manager.save_json(
            run_id=context.run_id,
            stage_id=self.stage_id,
            artifact_type="implementation_output",
            filename="implementation_output.json",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=validated_input.baseline_commit,
            execution_mode=context.execution_mode,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MEASURED,
            artifact_size_bytes=diff_ref.size_bytes + json_ref.size_bytes,
            files_processed=len(work.modified_files) + len(work.created_files),
            stage_success_rate=1.0,
            prompt_tokens=work.prompt_tokens,
            completion_tokens=work.completion_tokens,
            estimated_cost_usd=work.estimated_cost_usd,
        )
        provider = ProviderInfo(
            provider=work.provider or "configured",
            model=work.model or "configured",
            is_mock=False,
        )
        return output, metrics, provider, [], [diff_ref, json_ref]
