from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.workflow import RepositoryContextInput, RepositoryContextOutput


class MockRepositoryContextStage(BaseSDLCStage[RepositoryContextInput, RepositoryContextOutput]):
    """Deterministic CP-3 mock repository context for Spring PetClinic."""

    stage_id = StageId.REPOSITORY_CONTEXT
    version = "1.0.0"
    input_model = RepositoryContextInput
    output_model = RepositoryContextOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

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
        output = RepositoryContextOutput(
            target_repository=validated_input.target_repository_path,
            baseline_commit=context.repository_baseline_commit,
            working_tree_fingerprint="mock-fingerprint-petclinic-cp3",
            cache_hit=True,
            total_files_indexed=115,
            source_files_indexed=50,
            test_files_indexed=20,
            test_methods_indexed=86,
            languages=["Java", "HTML", "SQL"],
            frameworks=["Spring Boot", "Spring MVC", "Spring Data JPA", "Thymeleaf"],
            build_systems=["Maven", "Gradle"],
            relevant_source_files=[
                "src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java",
                "src/main/java/org/springframework/samples/petclinic/owner/OwnerRepository.java",
                "src/main/resources/templates/owners/ownersList.html",
            ],
            relevant_test_files=[
                "src/test/java/org/springframework/samples/petclinic/owner/OwnerControllerTests.java",
                "src/test/java/org/springframework/samples/petclinic/owner/OwnerTests.java",
            ],
            coding_standards=[
                ".editorconfig",
                "src/checkstyle/nohttp-checkstyle.xml",
            ],
            knowledge_base_cache_path=".agentic_sdlc/knowledge/mock-spring-petclinic.json",
            github_status="connected",
            github_sync_status="synchronized",
            github_context={
                "status": "connected",
                "mcp_connection_status": "connected",
                "default_branch": "main",
                "local_branch": "sdlcflow",
                "synchronization_status": "synchronized",
                "available_mcp_tools": [
                    "get_repository",
                    "list_branches",
                    "list_commits",
                    "list_pull_requests",
                    "list_issues",
                    "compare_commits",
                ],
                "warnings": ["[MOCK] Synthetic GitHub MCP context."],
            },
            summary="[MOCK] Spring PetClinic context focused on Owner pagination (CP-3).",
            is_mock=True,
        )
        manager = ArtifactManager(context.artifact_root)
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="repository_context",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=ExecutionMode.MOCK,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MOCK,
            artifact_size_bytes=ref.size_bytes,
            files_processed=5,
            stage_success_rate=1.0,
        )
        provider = ProviderInfo(provider="mock", model="deterministic-cp3", is_mock=True)
        return output, metrics, provider, [], [ref]
