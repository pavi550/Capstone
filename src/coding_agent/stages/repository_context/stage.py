from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.knowledge.context_service import build_repository_context_bundle
from coding_agent.schemas.workflow import RepositoryContextInput, RepositoryContextOutput


class RepositoryContextStage(BaseSDLCStage[RepositoryContextInput, RepositoryContextOutput]):
    """Real repository context stage reusing the cached Repository KB and GitHub MCP context."""

    stage_id = StageId.REPOSITORY_CONTEXT
    version = "1.0.0"
    input_model = RepositoryContextInput
    output_model = RepositoryContextOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(
        self,
        validated_input: RepositoryContextInput,
        context: ExecutionContext,
    ) -> tuple[
        RepositoryContextOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        bundle = build_repository_context_bundle(
            validated_input.requirement,
            target_repo_path=validated_input.target_repository_path,
            force_refresh_kb=validated_input.force_refresh,
            refresh_github=validated_input.include_github_context,
        )
        gh = bundle.github_context
        output = RepositoryContextOutput(
            target_repository=bundle.target_repository or validated_input.target_repository_path,
            baseline_commit=bundle.baseline_commit,
            working_tree_fingerprint=bundle.working_tree_fingerprint,
            cache_hit=bundle.cache_hit,
            total_files_indexed=bundle.total_files_indexed,
            source_files_indexed=bundle.source_files_indexed,
            test_files_indexed=bundle.test_files_indexed,
            test_methods_indexed=bundle.test_methods_indexed,
            languages=bundle.languages,
            frameworks=bundle.frameworks,
            build_systems=bundle.build_systems,
            relevant_source_files=bundle.relevant_source_files,
            relevant_test_files=bundle.relevant_test_files,
            coding_standards=bundle.coding_standards,
            knowledge_base_cache_path=bundle.cache_path,
            github_status=gh.status if gh else "unavailable",
            github_sync_status=gh.synchronization_status if gh else "unknown",
            github_context=gh.model_dump(mode="json") if gh else None,
            summary=bundle.summary,
            warnings=bundle.warnings,
            is_mock=False,
        )
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="repository_context",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=output.baseline_commit,
            execution_mode=context.execution_mode,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MEASURED,
            artifact_size_bytes=ref.size_bytes,
            files_processed=bundle.source_files_indexed,
            stage_success_rate=1.0 if bundle.status != "unavailable" else 0.0,
            stage_specific={
                "cache_hit": bundle.cache_hit,
                "source_files_indexed": bundle.source_files_indexed,
                "test_files_indexed": bundle.test_files_indexed,
                "test_methods_indexed": bundle.test_methods_indexed,
                "github_status": output.github_status,
                "github_sync_status": output.github_sync_status,
            },
        )
        provider = ProviderInfo(
            provider="static_kb+github_mcp",
            model="repository_knowledge_base",
            is_mock=False,
        )
        return output, metrics, provider, bundle.warnings, [ref]
