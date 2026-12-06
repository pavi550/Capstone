from collections import Counter

from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.contracts import ArtifactReference
from coding_agent.core.enums import (
    DataProvenance,
    ExecutionMode,
    ReviewVerdict,
    Severity,
    StageId,
)
from coding_agent.core.errors import StageExecutionError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.metrics import ProviderInfo, ReviewMetrics, SharedStageMetrics
from coding_agent.core.stage_interface import BaseSDLCStage
from coding_agent.schemas.review import (
    CodeReviewInput,
    CodeReviewOutput,
    IndividualReview,
    ReviewerFinding,
)
from coding_agent.stages.code_review.service import consolidate_reviews


class CodeReviewStage(BaseSDLCStage[CodeReviewInput, CodeReviewOutput]):
    """Public stage entrypoint for real Multi-LLM Ensemble Review (owned by Review Team)."""

    stage_id = StageId.CODE_REVIEW
    version = "1.0.0"
    input_model = CodeReviewInput
    output_model = CodeReviewOutput
    supported_modes = (ExecutionMode.REAL, ExecutionMode.BENCHMARK)

    def _run(self, validated_input: CodeReviewInput, context: ExecutionContext):
        raise StageExecutionError(
            "Real Multi-LLM Ensemble Review (GPT/Claude/Gemini) is not yet connected. "
            "Use --mode mock or register a team reviewer variant."
        )


class MockCodeReviewStage(BaseSDLCStage[CodeReviewInput, CodeReviewOutput]):
    """Deterministic CP-3 mock ensemble review stage (never modifies code)."""

    stage_id = StageId.CODE_REVIEW
    version = "1.0.0"
    variant = "default"
    input_model = CodeReviewInput
    output_model = CodeReviewOutput
    supported_modes = (ExecutionMode.MOCK,)
    is_mock_implementation = True

    def __init__(self, *, variant: str = "default", strategy: str = "majority_vote") -> None:
        self.variant = variant
        self.strategy = strategy

    def _run(
        self,
        validated_input: CodeReviewInput,
        context: ExecutionContext,
    ) -> tuple[
        CodeReviewOutput,
        SharedStageMetrics,
        ProviderInfo,
        list[str],
        list[ArtifactReference],
    ]:
        shared_finding_gpt = ReviewerFinding(
            finding_id="GPT-001",
            reviewer_id="gpt",
            category="correctness",
            severity=Severity.LOW,
            file_path="src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java",
            line_number=81,
            title="Clamp upper bound when requested page exceeds totalPages",
            description="[MOCK] Page < 1 is clamped; also verify behavior when page > totalPages.",
            recommended_change="Redirect or clamp page > totalPages to the last valid page.",
            evidence_ref=validated_input.implementation_artifact_id,
        )
        shared_finding_claude = ReviewerFinding(
            finding_id="CLAUDE-001",
            reviewer_id="claude",
            category="correctness",
            severity=Severity.LOW,
            file_path="src/main/java/org/springframework/samples/petclinic/owner/OwnerController.java",
            line_number=81,
            title="Guard out-of-range upper page numbers",
            description="[MOCK] Add upper-bound check alongside page < 1 clamp.",
            recommended_change="Handle page > totalPages gracefully in processFindForm.",
            evidence_ref=validated_input.implementation_artifact_id,
        )
        minor_finding_gemini = ReviewerFinding(
            finding_id="GEMINI-001",
            reviewer_id="gemini",
            category="style",
            severity=Severity.INFO,
            file_path="src/main/resources/templates/owners/ownersList.html",
            line_number=38,
            title="Use message bundle key for pagination summary label",
            description="[MOCK] Prefer messages.properties key over hardcoded 'Page X of Y'.",
            recommended_change="Externalize label to messages.properties for i18n consistency.",
            evidence_ref=validated_input.implementation_artifact_id,
        )

        gpt_review = IndividualReview(
            reviewer_id="gpt",
            model_name="mock-gpt",
            verdict=ReviewVerdict.COMMENT,
            summary="[MOCK GPT] Clean CP-3 pagination change; minor upper-bound suggestion.",
            findings=[shared_finding_gpt],
            duration_seconds=0.03,
            is_mock=True,
        )
        claude_review = IndividualReview(
            reviewer_id="claude",
            model_name="mock-claude",
            verdict=ReviewVerdict.COMMENT,
            summary="[MOCK Claude] Agrees with pagination clamp; suggests upper-bound check.",
            findings=[shared_finding_claude],
            duration_seconds=0.03,
            is_mock=True,
        )
        gemini_review = IndividualReview(
            reviewer_id="gemini",
            model_name="mock-gemini",
            verdict=ReviewVerdict.APPROVE,
            summary="[MOCK Gemini] Looks solid; minor i18n suggestion for ownersList.html.",
            findings=[minor_finding_gemini],
            duration_seconds=0.02,
            is_mock=True,
        )

        active_reviews = [gpt_review] if self.variant == "review_single_llm" else [
            gpt_review,
            claude_review,
            gemini_review,
        ]
        normalized, consolidated, consensus, conflicting, agreement, verdict = consolidate_reviews(
            active_reviews,
            strategy=self.strategy,
            verified_critical_security_ids=validated_input.verified_critical_security_findings,
        )
        severity_counts = dict(Counter(f.severity.value for f in consolidated))
        r_metrics = ReviewMetrics(
            findings_per_reviewer={r.reviewer_id: len(r.findings) for r in active_reviews},
            reviewer_agreement_ratio=agreement.agreement_ratio,
            verified_true_positives=None,  # Never fabricated without labeled ground truth
            verified_false_positives=None,
            review_duration_seconds=round(sum(r.duration_seconds for r in active_reviews), 4),
        )
        output = CodeReviewOutput(
            phase=validated_input.phase,
            gpt_review=gpt_review,
            claude_review=None if self.variant == "review_single_llm" else claude_review,
            gemini_review=None if self.variant == "review_single_llm" else gemini_review,
            normalized_findings=normalized,
            consolidated_findings=consolidated,
            consensus_findings=consensus,
            conflicting_findings=conflicting,
            agreement=agreement,
            severity_counts=severity_counts,
            recommended_changes=[
                f.recommended_change for f in consolidated if f.recommended_change
            ],
            verdict=verdict,
            code_modified=False,
            evidence_references=[
                ref
                for ref in (
                    validated_input.implementation_artifact_id,
                    validated_input.testing_artifact_id,
                    validated_input.quality_artifact_id,
                )
                if ref
            ],
            metrics=r_metrics,
            is_mock=True,
        )
        manager = ArtifactManager(context.artifact_root)
        artifact_name = (
            "initial_code_review_result"
            if validated_input.phase == "initial"
            else "code_review_result"
        )
        ref = manager.save_json(
            run_id=context.run_id,
            stage=self.stage_id.value,
            artifact_name=artifact_name,
            payload=output,
            schema_version=self.output_schema_version,
            baseline_commit=context.repository_baseline_commit,
            execution_mode=ExecutionMode.MOCK,
            upstream_artifact_ids=output.evidence_references,
        )
        metrics = SharedStageMetrics(
            provenance=DataProvenance.MOCK,
            artifact_size_bytes=ref.size_bytes,
            files_processed=2,
            stage_success_rate=1.0,
            stage_specific={
                "reviewer_count": len(active_reviews),
                "agreement_ratio": agreement.agreement_ratio,
                "verdict": verdict.value,
                "variant": self.variant,
            },
        )
        provider = ProviderInfo(
            provider="mock_ensemble",
            model=f"deterministic-{self.variant}",
            is_mock=True,
        )
        return output, metrics, provider, [], [ref]
