from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ImplementationMetrics, ProviderInfo, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.implementation import (
    FileChange,
    ImplementationInput,
    ImplementationOutput,
)

_MOCK_CP3_DIFF = """diff --git a/src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java b/src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java
--- a/src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java
+++ b/src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java
@@ -78,6 +78,9 @@ class OwnerController {
 \t@GetMapping("/owners")
 \tpublic String processFindForm(@RequestParam(defaultValue = "1") int page, Owner owner, BindingResult result,
 \t\t\tModel model) {
+\t\tif (page < 1) {
+\t\t\tpage = 1;
+\t\t}
 \t\tif (owner.getLastName() == null) {
 \t\t\towner.setLastName("");
 \t\t}
diff --git a/src/main/resources/templates/owners/ownersList.html b/src/main/resources/templates/owners/ownersList.html
--- a/src/main/resources/templates/owners/ownersList.html
+++ b/src/main/resources/templates/owners/ownersList.html
@@ -35,6 +35,9 @@
     <div th:if="${totalPages > 1}">
       <span>Pages:</span>
+      <span class="pagination-summary"
+            th:text="'Page ' + ${currentPage} + ' of ' + ${totalPages}">Page 1 of 1</span>
     </div>
"""


class MockImplementationStage(BaseSDLCStage[ImplementationInput, ImplementationOutput]):
    """Deterministic CP-3 mock code implementation stage (never modifies target repos)."""

    stage_id = StageId.IMPLEMENTATION
    version = "1.0.0"
    variant = "default"
    input_model = ImplementationInput
    output_model = ImplementationOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

    def __init__(self, *, variant: str = "default") -> None:
        self.variant = variant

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
        # Enforce protected-branch safety even on mock inputs.
        validated_input.workspace.assert_writable_isolated()

        manager = ArtifactManager(context.artifact_root)
        diff_ref = manager.save_text(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="changes",
            extension="diff",
            content=_MOCK_CP3_DIFF,
            schema_version=self.output_schema_version,
            baseline_commit=validated_input.baseline_commit,
            execution_mode=ExecutionMode.MOCK,
        )

        modified = [
            FileChange(
                path="src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java",
                change_type="modified",
                lines_added=3,
                lines_deleted=0,
                summary="[MOCK] Clamp page parameter < 1 to page 1 for owner list pagination.",
                mapped_requirements=["AC1", "AC2"],
            ),
            FileChange(
                path="src/main/resources/templates/owners/ownersList.html",
                change_type="modified",
                lines_added=2,
                lines_deleted=0,
                summary="[MOCK] Render accessible pagination summary in ownersList.html.",
                mapped_requirements=["AC1", "AC3"],
            ),
        ]
        impl_metrics = ImplementationMetrics(
            files_changed=len(modified),
            lines_added=5,
            lines_deleted=0,
            implementation_duration_seconds=0.05,
            requirement_coverage_ratio=1.0,
        )
        impl_artifact_id = f"{context.run_id}:implementation:implementation_result:v1"
        output = ImplementationOutput(
            implementation_artifact_id=impl_artifact_id,
            modified_files=modified,
            created_files=[],
            deleted_files=[],
            unified_diff=_MOCK_CP3_DIFF,
            diff_artifact_id=diff_ref.artifact_id,
            code_change_summary=(
                f"[MOCK:{self.variant}] Applied synthetic CP-3 owner pagination diff "
                "without modifying repos/spring-petclinic."
            ),
            requirement_to_change_mapping={
                "AC1": [modified[0].path, modified[1].path],
                "AC2": [modified[0].path],
                "AC3": [modified[1].path],
            },
            workspace=validated_input.workspace,
            warnings=["Synthetic CP-3 mock diff; target repository was not modified."],
            metrics=impl_metrics,
            is_mock=True,
        )
        result_ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name="implementation_result",
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=validated_input.baseline_commit,
            execution_mode=ExecutionMode.MOCK,
            upstream_artifact_ids=[diff_ref.artifact_id],
        )
        output = output.model_copy(update={"implementation_artifact_id": result_ref.artifact_id})

        metrics = SharedStageMetrics(
            provenance=DataProvenance.MOCK,
            artifact_size_bytes=result_ref.size_bytes + diff_ref.size_bytes,
            files_processed=len(modified),
            stage_success_rate=1.0,
            stage_specific={
                "files_changed": impl_metrics.files_changed,
                "lines_added": impl_metrics.lines_added,
                "lines_deleted": impl_metrics.lines_deleted,
                "variant": self.variant,
            },
        )
        provider = ProviderInfo(provider="mock", model=f"deterministic-{self.variant}", is_mock=True)
        return output, metrics, provider, [], [diff_ref, result_ref]
