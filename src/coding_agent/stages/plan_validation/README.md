# Plan Validation Stage (`stages/plan_validation`)

- **Purpose:** Repository-aware validation of the approved implementation plan and implementation authorization gate.
- **Input Contract:** `PlanValidationInput` (`src/coding_agent/schemas/workflow.py`)
- **Output Contract:** `PlanValidationOutput` (`src/coding_agent/schemas/workflow.py`)
- **Dependencies:** `planning`, `repository_context`
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage plan_validation --input fixtures/planning/plan_validation_input.json --mode mock
  ```
- **Mock Fixtures:** `fixtures/planning/plan_validation_input.json`
- **Unit & Contract Tests:** `pytest tests/contracts/test_stage_contracts.py`
- **Expected Artifacts:** `artifacts/<run_id>/plan_validation/plan_validation.v1.json`
- **Metrics:** `files_processed`, `stage_success_rate`, `automated_execution_seconds`
- **Team Ownership:** `platform-team` (`feature/framework-contracts`)
- **Definition of Done:** Enforces human plan approval and repository context presence; never authorizes real implementation in mock mode.
