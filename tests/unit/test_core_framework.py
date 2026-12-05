import pytest

from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.enums import (
    DataProvenance,
    ExecutionMode,
    QualityGateOutcome,
    ReviewVerdict,
    Severity,
    StageId,
)
from coding_agent.core.errors import ArtifactError, ArtifactPathError, WorkspaceIsolationError
from coding_agent.core.execution_context import ExecutionContext, WorkspaceRef
from coding_agent.schemas.review import IndividualReview, ReviewerFinding
from coding_agent.schemas.scoring import ScoringInput
from coding_agent.stages.code_review.service import consolidate_reviews
from coding_agent.stages.registry import build_default_registry
from coding_agent.stages.scoring.service import evaluate_scoring


def test_execution_context_rejects_raw_credentials():
    with pytest.raises(ValueError, match="Raw credentials must not be stored"):
        ExecutionContext(metadata={"api_key": "secret-value"})

    with pytest.raises(ValueError, match="Raw credentials must not be stored"):
        ExecutionContext(metadata={"note": "ghp_1234567890abcdefghijkl"})


def test_workspace_isolation_blocks_protected_branch_and_unauthorized():
    ws_main = WorkspaceRef(
        target_repository="repos/spring-petclinic",
        baseline_commit="abc1234",
        run_id="run-1",
        workspace_path="workspace/run-1",
        implementation_branch="main",
        ownership="writable_implementation",
        authorized=True,
    )
    with pytest.raises(WorkspaceIsolationError, match="protected branch"):
        ws_main.assert_writable_isolated()

    ws_unauth = ws_main.model_copy(
        update={"implementation_branch": "feature/cp-3", "authorized": False}
    )
    with pytest.raises(WorkspaceIsolationError, match="authorized isolated workspace"):
        ws_unauth.assert_writable_isolated()


def test_artifact_manager_immutability_checksum_and_path_traversal(tmp_path):
    manager = ArtifactManager(tmp_path / "artifacts")
    ref_v1 = manager.save_json(
        run_id="run-100",
        stage="implementation",
        artifact_name="implementation_result",
        payload={"step": 1},
        execution_mode=ExecutionMode.MOCK,
    )
    ref_v2 = manager.save_json(
        run_id="run-100",
        stage="implementation",
        artifact_name="implementation_result",
        payload={"step": 2},
        execution_mode=ExecutionMode.MOCK,
    )
    assert ref_v1.version == 1
    assert ref_v2.version == 2
    assert manager.read_json(ref_v1) == {"step": 1}
    assert manager.read_json(ref_v2) == {"step": 2}

    # Tampering triggers checksum failure
    artifact_file = manager.root_dir / ref_v1.relative_path
    artifact_file.write_text('{"step": 999}\n', encoding="utf-8")
    with pytest.raises(ArtifactError, match="Checksum mismatch"):
        manager.read_json(ref_v1)

    # Path traversal is rejected
    with pytest.raises(ArtifactPathError):
        manager.save_json(
            run_id="../escape",
            stage="implementation",
            artifact_name="bad",
            payload={},
        )


def test_majority_vote_cannot_dismiss_verified_critical_security_finding():
    critical_finding = ReviewerFinding(
        finding_id="SEC-CRIT-1",
        reviewer_id="claude",
        category="security",
        severity=Severity.CRITICAL,
        file_path="src/main/java/OwnerController.java",
        line_number=80,
        title="SQL injection in owner search query",
        description="Unparameterized query concatenation.",
        verified_critical_security=True,
    )
    reviews = [
        IndividualReview(
            reviewer_id="gpt",
            model_name="gpt",
            verdict=ReviewVerdict.APPROVE,
            summary="LGTM",
            findings=[],
        ),
        IndividualReview(
            reviewer_id="claude",
            model_name="claude",
            verdict=ReviewVerdict.BLOCK,
            summary="Verified critical SQLi",
            findings=[critical_finding],
        ),
        IndividualReview(
            reviewer_id="gemini",
            model_name="gemini",
            verdict=ReviewVerdict.APPROVE,
            summary="LGTM",
            findings=[],
        ),
    ]
    _, consolidated, consensus, _, _, verdict = consolidate_reviews(reviews)
    assert verdict == ReviewVerdict.BLOCK
    assert len(consolidated) == 1
    assert consolidated[0].consensus_type == "minority_preserved_security"
    assert len(consensus) == 1


def test_scoring_hard_gates_and_unavailable_metrics():
    # High score cannot override a verified critical security finding or failed test
    high_score_with_crit = ScoringInput(
        requirement_title="CP-3",
        implementation_artifact_id="art-1",
        functional_completeness_ratio=1.0,
        tests_total=10,
        tests_passed=9,
        tests_failed=1,
        line_coverage_percent=95.0,
        new_quality_violations=0,
        verified_critical_security_findings=1,
        maintainability_violations=0,
        reviewer_agreement_ratio=1.0,
        human_plan_approved=True,
        upstream_contains_mock=False,
    )
    out = evaluate_scoring(high_score_with_crit, is_mock=False)
    assert out.quality_gate_outcome == QualityGateOutcome.FAILED
    assert any("critical security" in msg.lower() for msg in out.hard_gate_failures)
    assert any("tests failed" in msg.lower() for msg in out.hard_gate_failures)

    # Missing metrics are marked unavailable rather than passing
    incomplete = ScoringInput(
        requirement_title="CP-3",
        implementation_artifact_id="art-1",
        human_plan_approved=True,
        upstream_contains_mock=False,
    )
    out_incomplete = evaluate_scoring(incomplete, is_mock=False)
    assert out_incomplete.testing.provenance == DataProvenance.UNAVAILABLE
    assert out_incomplete.testing.score is None
    assert out_incomplete.quality_gate_outcome == QualityGateOutcome.INCOMPLETE


def test_registry_supports_benchmark_variants():
    registry = build_default_registry()
    assert "implementation_single_llm" in registry.list_variants(StageId.IMPLEMENTATION)
    assert "implementation_multi_llm" in registry.list_variants(StageId.IMPLEMENTATION)
    assert "review_single_llm" in registry.list_variants(StageId.CODE_REVIEW)
    assert "review_ensemble" in registry.list_variants(StageId.CODE_REVIEW)
    assert "review_weighted_consensus" in registry.list_variants(StageId.CODE_REVIEW)
