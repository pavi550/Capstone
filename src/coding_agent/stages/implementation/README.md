# Code Implementation Stage (`stages/implementation`)

- **Purpose:** Generates code modifications inside an isolated Git worktree/workspace and emits a standardized unified diff and traceability artifact.
- **Input Contract:** `ImplementationInput` (`src/coding_agent/schemas/implementation.py`)
- **Output Contract:** `ImplementationOutput` (`src/coding_agent/schemas/implementation.py`)
- **Dependencies:** `plan_validation`
- **Registered Benchmark Variants:** `default`, `implementation_single_llm`, `implementation_multi_llm`
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage implementation --input fixtures/implementation/input.json --mode mock
  ```
- **Mock Fixtures:** `fixtures/implementation/input.json`, `fixtures/implementation/cp3_changes.diff`, `fixtures/implementation/cp3_result.json`
- **Unit & Integration Tests:** `pytest tests/contracts/test_stage_contracts.py tests/integration/test_stage_interactions.py`
- **Expected Artifacts:** `artifacts/<run_id>/implementation/changes.v1.diff`, `implementation_result.v1.json`
- **Metrics:** `files_changed`, `lines_added`, `lines_deleted`, `requirement_coverage_ratio`
- **Team Ownership:** `implementation-team` (`feature/code-implementation`)
- **Definition of Done:** Enforces `WorkspaceRef.assert_writable_isolated()`, never modifies protected branches (`main`/`master`), passes contract and integration tests.
