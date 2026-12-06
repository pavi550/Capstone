# Stage Integration Guide

This guide explains how a team integrates a completed real stage implementation into the central orchestrator with zero changes to other teams' stages.

## 1. Register Your Real Implementation

1. Subclass `BaseSDLCStage[YourInput, YourOutput]` in `src/coding_agent/stages/<your_stage>/stage.py`.
2. Wire `real_factory=YourRealStage` (or add a named benchmark variant such as `implementation_multi_llm` or `review_weighted_consensus`) in `src/coding_agent/stages/registry.py`.
3. Verify your stage returns:
   - A validated `YourOutput` with `is_mock=False`
   - Immutable artifacts persisted via `ArtifactManager`
   - Populated `SharedStageMetrics` (`provenance=DataProvenance.MEASURED`) and `ProviderInfo`

## 2. Integration Checklist

- [ ] `pytest tests/contracts/test_stage_contracts.py` passes (input/output schema + zero cross-stage imports).
- [ ] `pytest tests/integration/test_stage_interactions.py` passes.
- [ ] `pytest tests/e2e/test_sdlc_workflow_mock.py` passes.
- [ ] `pytest tests` (full offline regression) passes.
- [ ] `ruff check src tests ui mcp` passes with zero warnings.
- [ ] `bandit -r src/coding_agent` reports no new security findings.
- [ ] Mock mode still runs cleanly without live credentials for default CI.
