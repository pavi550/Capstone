import ast
import json

import pytest

from coding_agent.config import REPO_ROOT
from coding_agent.core.enums import ExecutionMode, StageId, StageStatus
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.stages.registry import build_default_registry

STAGE_FIXTURE_MAP: list[tuple[StageId, str]] = [
    (StageId.PLANNING, "fixtures/planning/input.json"),
    (StageId.REPOSITORY_CONTEXT, "fixtures/repository_context/input.json"),
    (StageId.PLAN_VALIDATION, "fixtures/planning/plan_validation_input.json"),
    (StageId.IMPLEMENTATION, "fixtures/implementation/input.json"),
    (StageId.TESTING, "fixtures/testing/input.json"),
    (StageId.QUALITY, "fixtures/quality/input.json"),
    (StageId.CODE_REVIEW, "fixtures/review/input.json"),
    (StageId.SCORING, "fixtures/scoring/input.json"),
    (StageId.FINAL_APPROVAL, "fixtures/scoring/final_approval_input.json"),
    (StageId.DELIVERY, "fixtures/scoring/delivery_input.json"),
]


@pytest.mark.parametrize(("stage_id", "fixture_rel"), STAGE_FIXTURE_MAP)
def test_every_stage_satisfies_input_and_output_contract_in_mock_mode(
    tmp_path, stage_id: StageId, fixture_rel: str
):
    registry = build_default_registry()
    reg = registry.get_registration(stage_id)
    stage = reg.resolve(ExecutionMode.MOCK)

    fixture_path = REPO_ROOT / fixture_rel
    raw_input = json.loads(fixture_path.read_text(encoding="utf-8"))

    context = ExecutionContext(
        jira_issue_key="CP-3",
        artifact_root=str(tmp_path / "artifacts"),
        execution_mode=ExecutionMode.MOCK,
    )
    result = stage.execute(raw_input, context)

    assert result.stage_id == stage_id
    assert result.status == StageStatus.COMPLETED
    assert result.is_mock is True
    assert result.production_gate_eligible is False
    assert isinstance(result.output, reg.output_model)
    assert result.output_schema_version == reg.output_schema_version
    assert result.artifacts, f"Stage {stage_id} should persist at least one artifact."


def test_stages_do_not_directly_import_other_stage_internals():
    """Architecture invariant: individual stage modules communicate only via contracts/artifacts."""
    stages_root = REPO_ROOT / "src" / "coding_agent" / "stages"
    stage_dirs = [p.name for p in stages_root.iterdir() if p.is_dir() and p.name != "__pycache__"]

    violations: list[str] = []
    for stage_name in stage_dirs:
        stage_dir = stages_root / stage_name
        for py_file in stage_dir.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.startswith("coding_agent.stages."):
                        imported_stage = node.module.split(".")[2]
                        if imported_stage != stage_name:
                            violations.append(
                                f"{py_file.relative_to(REPO_ROOT)} imports {node.module}"
                            )
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("coding_agent.stages."):
                            imported_stage = alias.name.split(".")[2]
                            if imported_stage != stage_name:
                                violations.append(
                                    f"{py_file.relative_to(REPO_ROOT)} imports {alias.name}"
                                )
    assert not violations, f"Cross-stage internal imports detected: {violations}"
