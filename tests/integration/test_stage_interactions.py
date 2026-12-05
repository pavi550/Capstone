import json

from fastapi.testclient import TestClient

from coding_agent import cli
from coding_agent.config import REPO_ROOT
from coding_agent.core.enums import ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.main import app
from coding_agent.schemas.quality import QualityInput
from coding_agent.schemas.review import CodeReviewInput
from coding_agent.schemas.scoring import ScoringInput
from coding_agent.schemas.testing import TestingInput
from coding_agent.stages.registry import build_default_registry


def test_cross_stage_artifact_handoff_implementation_to_scoring(tmp_path):
    registry = build_default_registry()
    ctx = ExecutionContext(
        jira_issue_key="CP-3",
        artifact_root=str(tmp_path / "artifacts"),
        execution_mode=ExecutionMode.MOCK,
    )

    impl_fixture = json.loads((REPO_ROOT / "fixtures/implementation/input.json").read_text(encoding="utf-8"))
    impl_res = registry.get_stage(StageId.IMPLEMENTATION, mode=ExecutionMode.MOCK).execute(impl_fixture, ctx)
    impl_out = impl_res.output
    assert impl_out is not None

    test_res = registry.get_stage(StageId.TESTING, mode=ExecutionMode.MOCK).execute(
        TestingInput(
            implementation_artifact_id=impl_out.implementation_artifact_id,
            workspace=impl_out.workspace.model_copy(update={"ownership": "isolated_test"}),
            unified_diff=impl_out.unified_diff,
            acceptance_criteria=impl_fixture["requirement"]["acceptance_criteria"],
        ),
        ctx,
    )
    qual_res = registry.get_stage(StageId.QUALITY, mode=ExecutionMode.MOCK).execute(
        QualityInput(
            implementation_artifact_id=impl_out.implementation_artifact_id,
            unified_diff=impl_out.unified_diff,
            workspace=impl_out.workspace.model_copy(update={"ownership": "isolated_quality"}),
        ),
        ctx,
    )
    rev_res = registry.get_stage(StageId.CODE_REVIEW, mode=ExecutionMode.MOCK).execute(
        CodeReviewInput(
            requirement=impl_fixture["requirement"],
            approved_plan=impl_fixture["approved_plan"],
            unified_diff=impl_out.unified_diff,
            implementation_artifact_id=impl_out.implementation_artifact_id,
            testing_artifact_id=test_res.artifacts[-1].artifact_id,
            quality_artifact_id=qual_res.artifacts[-1].artifact_id,
            testing_passed=len(test_res.output.failed_tests) == 0,
            phase="consolidated",
        ),
        ctx,
    )
    score_res = registry.get_stage(StageId.SCORING, mode=ExecutionMode.MOCK).execute(
        ScoringInput(
            requirement_title=impl_fixture["requirement"]["title"],
            implementation_artifact_id=impl_out.implementation_artifact_id,
            testing_artifact_id=test_res.artifacts[-1].artifact_id,
            quality_artifact_id=qual_res.artifacts[-1].artifact_id,
            review_artifact_id=rev_res.artifacts[-1].artifact_id,
            functional_completeness_ratio=impl_out.metrics.requirement_coverage_ratio,
            tests_total=test_res.output.metrics.tests_total,
            tests_passed=test_res.output.metrics.tests_passed,
            tests_failed=test_res.output.metrics.tests_failed,
            line_coverage_percent=test_res.output.coverage.line_coverage_percent,
            new_quality_violations=qual_res.output.metrics.new_violations,
            maintainability_violations=len(qual_res.output.maintainability_findings),
            reviewer_agreement_ratio=rev_res.output.agreement.agreement_ratio,
            human_plan_approved=True,
            upstream_contains_mock=True,
        ),
        ctx,
    )
    assert score_res.output is not None
    assert score_res.output.overall_weighted_score is not None
    assert score_res.output.quality_gate_outcome.value == "blocked_mock"


def test_fastapi_stage_routes_and_cli_execution(tmp_path):
    client = TestClient(app)
    assert client.get("/stages").status_code == 200
    assert client.get("/stages/implementation/schema").status_code == 200

    impl_input = json.loads((REPO_ROOT / "fixtures/implementation/input.json").read_text(encoding="utf-8"))
    exec_resp = client.post(
        "/stages/implementation/execute",
        json={
            "stage_input": impl_input,
            "execution_mode": "mock",
            "variant": "implementation_single_llm",
            "jira_issue_key": "CP-3",
        },
    )
    assert exec_resp.status_code == 200
    body = exec_resp.json()
    assert body["is_mock"] is True
    assert body["variant"] == "implementation_single_llm"

    # CLI standalone execution
    out_file = tmp_path / "cli_out.json"
    exit_code = cli.main(
        [
            "run-stage",
            "--stage",
            "scoring",
            "--input",
            str(REPO_ROOT / "fixtures/scoring/input.json"),
            "--mode",
            "mock",
            "--artifact-root",
            str(tmp_path / "artifacts"),
            "--output",
            str(out_file),
        ]
    )
    assert exit_code == 0
    cli_data = json.loads(out_file.read_text(encoding="utf-8"))
    assert cli_data["stage_id"] == "scoring"
    assert cli_data["is_mock"] is True
