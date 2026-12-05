import json
from pathlib import Path

from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from coding_agent.config import REPO_ROOT
from coding_agent.core.enums import ExecutionMode, QualityGateOutcome, StageId, StageStatus
from coding_agent.graph.checkpoint_manager import CheckpointManager
from coding_agent.graph.sdlc_workflow import (
    create_sdlc_workflow,
    get_workflow_snapshot,
    invalidate_downstream_for_retry,
    run_sdlc_workflow,
)
from coding_agent.main import app
from coding_agent.schemas.planning import RequirementInput
from coding_agent.schemas.workflow import WorkflowRunRequest


def test_complete_mock_sdlc_workflow_ordering_parallelism_and_governance(tmp_path):
    cp = CheckpointManager()
    graph = create_sdlc_workflow(checkpoint_manager=cp)
    req_data = json.loads(
        (REPO_ROOT / "fixtures/requirements/cp3_requirement.json").read_text(encoding="utf-8")
    )
    request = WorkflowRunRequest(
        requirement=RequirementInput.model_validate(req_data),
        jira_issue_key="CP-3",
        execution_mode=ExecutionMode.MOCK,
        stage_variants={"code_review": "review_ensemble"},
    )

    result = run_sdlc_workflow(
        request,
        checkpoint_manager=cp,
        artifact_root=str(tmp_path / "artifacts"),
    )
    assert result.status == StageStatus.COMPLETED
    assert result.execution_mode == ExecutionMode.MOCK
    # Governance: mock runs MUST NOT satisfy production quality gate or DoD
    assert result.quality_gate_outcome == QualityGateOutcome.BLOCKED_MOCK
    assert result.definition_of_done_satisfied is False
    assert len(result.artifacts) >= 10

    snapshot = get_workflow_snapshot(result.run_id, checkpoint_manager=cp, graph=graph)
    assert snapshot is not None
    order = snapshot["execution_order"]

    # Verify ordering and parallel fan-out / fan-in join
    assert order.index("planning") < order.index("repository_context")
    assert order.index("repository_context") < order.index("plan_validation")
    assert order.index("plan_validation") < order.index("implementation")
    for parallel_node in ("testing", "quality", "initial_code_review"):
        assert order.index("implementation") < order.index(parallel_node)
        assert order.index(parallel_node) < order.index("consolidated_code_review")
    assert order.index("consolidated_code_review") < order.index("scoring")
    assert order.index("scoring") < order.index("final_approval")
    assert order.index("final_approval") < order.index("delivery")
    assert order.index("delivery") < order.index("definition_of_done")

    # Verify retry invalidates downstream while preserving upstream artifacts
    retry_info = invalidate_downstream_for_retry(
        result.run_id,
        StageId.TESTING,
        checkpoint_manager=cp,
        graph=graph,
    )
    assert "testing" in retry_info["invalidated_stages"]
    assert "scoring" in retry_info["invalidated_stages"]
    assert "planning" not in retry_info["invalidated_stages"]
    assert retry_info["preserved_artifacts"] == len(result.artifacts)


def test_workflow_fastapi_routes():
    client = TestClient(app)
    req_data = json.loads(
        (REPO_ROOT / "fixtures/requirements/cp3_requirement.json").read_text(encoding="utf-8")
    )
    resp = client.post(
        "/workflows/run",
        json={
            "requirement": req_data,
            "jira_issue_key": "CP-3",
            "execution_mode": "mock",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    run_id = body["run_id"]
    assert body["quality_gate_outcome"] == "blocked_mock"
    assert body["definition_of_done_satisfied"] is False

    snap_resp = client.get(f"/workflows/{run_id}")
    assert snap_resp.status_code == 200
    assert snap_resp.json()["run_id"] == run_id

    retry_resp = client.post(f"/workflows/{run_id}/retry/quality")
    assert retry_resp.status_code == 200
    assert "scoring" in retry_resp.json()["invalidated_stages"]


def test_streamlit_workbench_renders_cleanly():
    workbench_path = Path(REPO_ROOT / "ui" / "workbench.py")
    at = AppTest.from_file(workbench_path).run(timeout=30)
    assert not at.exception
