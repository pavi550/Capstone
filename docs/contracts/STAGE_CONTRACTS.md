# SDLC Stage Contracts Reference

## 1. Common Execution Envelope (`StageResult[TOutput]`)

Every stage implements `SDLCStage` (`src/coding_agent/core/stage_interface.py`) and returns a typed `StageResult[TOutput]` (`src/coding_agent/core/contracts.py`) containing:

- `stage_id`, `stage_version`, `variant`
- `run_id`, `thread_id`, `jira_issue_key`
- `execution_mode` (`mock` | `real` | `benchmark`), `is_mock`, `production_gate_eligible`
- `status` (`pending` | `running` | `completed` | `awaiting_approval` | `failed` | `blocked` | `skipped`)
- `output` (typed Pydantic model — never an unstructured dict)
- `artifacts` (`list[ArtifactReference]` with SHA-256 checksum & version)
- `started_at`, `ended_at`, `duration_seconds`
- `warnings`, `errors`, `metrics` (`SharedStageMetrics`), `provider` (`ProviderInfo`)
- `input_artifact_versions`, `output_schema_version`

## 2. Stage Input / Output Contract Matrix

| Stage ID | Input Schema | Output Schema | Schema Version | Primary Artifacts |
|---|---|---|---|---|
| `planning` | `PlanningStageInput` | `PlanningStageOutput` | `1.0.0` | `planning/implementation_plan.vN.json` |
| `repository_context` | `RepositoryContextInput` | `RepositoryContextOutput` | `1.0.0` | `repository_context/repository_context.vN.json` |
| `plan_validation` | `PlanValidationInput` | `PlanValidationOutput` | `1.0.0` | `plan_validation/plan_validation.vN.json` |
| `implementation` | `ImplementationInput` | `ImplementationOutput` | `1.0.0` | `implementation/changes.vN.diff`, `implementation_result.vN.json` |
| `testing` | `TestingInput` | `TestingOutput` | `1.0.0` | `testing/test_execution.vN.log`, `test_result.vN.json` |
| `quality` | `QualityInput` | `QualityOutput` | `1.0.0` | `quality/quality_result.vN.json` |
| `code_review` | `CodeReviewInput` | `CodeReviewOutput` | `1.0.0` | `code_review/code_review_result.vN.json` |
| `scoring` | `ScoringInput` | `ScoringOutput` | `1.0.0` | `scoring/scoring_result.vN.json` |
| `final_approval` | `FinalApprovalInput` | `FinalApprovalOutput` | `1.0.0` | `final_approval/final_approval.vN.json` |
| `delivery` | `DeliveryInput` | `DeliveryOutput` | `1.0.0` | `delivery/delivery_result.vN.json` |

## 3. Shared Contract Change Procedure

1. Open a PR on `feature/framework-contracts` targeting `sdlcflow`.
2. Bump the relevant `*_SCHEMA_VERSION` constant (`major.minor.patch`).
3. Update both real and mock stage implementations + corresponding `fixtures/<stage>/input.json`.
4. Ensure `pytest tests/contracts/test_stage_contracts.py` and `pytest tests/e2e/test_sdlc_workflow_mock.py` pass before merge.
5. Obtain CODEOWNERS approval from platform/architecture owners.
