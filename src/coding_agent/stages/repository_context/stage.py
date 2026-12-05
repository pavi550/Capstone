from coding_agent.config import settings
from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.knowledge.knowledge_base import create_or_load_knowledge_base
from coding_agent.schemas.workflow import RepositoryContextInput, RepositoryContextOutput


class RepositoryContextStage(BaseSDLCStage[RepositoryContextInput, RepositoryContextOutput]):
    """Real repository context stage reusing the cached Repository Knowledge Base."""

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
        override_cfg = settings.model_copy(
            update={"target_repo_path": validated_input.target_repository_path}
        )
        kb = create_or_load_knowledge_base(
            override_cfg,
            force_refresh=validated_input.force_refresh,
        )
        metadata = kb["repository_metadata"]
        source_files = [
            item["path"]
            for item in kb["source_inventory"]["files"]
            if not item.get("is_test", False)
        ]
        test_files = [
            item["path"]
            for item in kb["test_inventory"].get("test_files", [])
        ]
        keywords = {
            token.lower()
            for token in (
                validated_input.requirement.title + " " + validated_input.requirement.description
            ).split()
            if len(token) >= 4
        }
        matched_sources = [
            path for path in source_files if any(kw in path.lower() for kw in keywords)
        ][:15] or source_files[:10]
        matched_tests = [
            path for path in test_files if any(kw in path.lower() for kw in keywords)
        ][:10] or test_files[:5]

        stack = metadata.get("technology_stack", {})
        output = RepositoryContextOutput(
            target_repository=metadata.get("local_path", validated_input.target_repository_path),
            baseline_commit=metadata.get("current_commit_sha") or context.repository_baseline_commit,
            working_tree_fingerprint=metadata.get("working_tree_fingerprint", "unknown"),
            languages=list(stack.get("languages", [])),
            frameworks=list(stack.get("frameworks", [])),
            build_systems=list(stack.get("build_systems", [])),
            relevant_source_files=matched_sources,
            relevant_test_files=matched_tests,
            coding_standards=[
                item["path"]
                for item in kb["architecture"].get("repository_guidance", [])
                if isinstance(item, dict) and item.get("path")
            ],
            knowledge_base_cache_path=kb.get("cache_path"),
            summary=(
                f"Indexed {kb['metrics'].get('source_files_indexed', 0)} source files and "
                f"{kb['metrics'].get('test_files_indexed', 0)} test files."
            ),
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
            files_processed=int(kb["metrics"].get("source_files_indexed", 0)),
            stage_success_rate=1.0,
            stage_specific={"cache_hit": bool(kb["metrics"].get("cache_hit", False))},
        )
        provider = ProviderInfo(provider="static_kb", model="repository_knowledge_base", is_mock=False)
        return output, metrics, provider, [], [ref]
