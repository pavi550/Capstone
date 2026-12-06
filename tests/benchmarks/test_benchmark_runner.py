import json

from coding_agent.config import REPO_ROOT
from coding_agent.core.enums import DataProvenance, ExecutionMode, StageId
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.stages.registry import build_default_registry


def test_repeatable_review_variant_benchmark_comparison(tmp_path):
    """Benchmark single-LLM vs ensemble vs weighted consensus on identical CP-3 fixture."""
    registry = build_default_registry()
    review_input = json.loads((REPO_ROOT / "fixtures/review/input.json").read_text(encoding="utf-8"))

    variants = ("review_single_llm", "review_ensemble", "review_weighted_consensus")
    records: dict[str, dict] = {}
    for variant in variants:
        ctx = ExecutionContext(
            jira_issue_key="CP-3",
            artifact_root=str(tmp_path / "artifacts"),
            execution_mode=ExecutionMode.MOCK,
        )
        res = registry.get_stage(
            StageId.CODE_REVIEW,
            mode=ExecutionMode.MOCK,
            variant=variant,
        ).execute(review_input, ctx)
        assert res.is_mock is True
        assert res.metrics.provenance == DataProvenance.MOCK
        records[variant] = {
            "reviewers": res.metrics.stage_specific["reviewer_count"],
            "agreement": res.output.agreement.agreement_ratio,
            "strategy": res.output.agreement.aggregation_strategy,
            "findings": len(res.output.consolidated_findings),
        }

    assert records["review_single_llm"]["reviewers"] == 1
    assert records["review_ensemble"]["reviewers"] == 3
    assert records["review_weighted_consensus"]["strategy"] == "weighted_vote"
