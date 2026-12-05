# Delivery Stage (`stages/delivery`)

- **Purpose:** Guarded GitHub PR & Jira delivery stage; strictly blocks unapproved or mock runs from modifying external repositories or tickets.
- **Input Contract:** `DeliveryInput` (`src/coding_agent/schemas/workflow.py`)
- **Output Contract:** `DeliveryOutput` (`src/coding_agent/schemas/workflow.py`)
- **Dependencies:** `final_approval`
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage delivery --input fixtures/scoring/delivery_input.json --mode mock
  ```
- **Unit & E2E Tests:** `pytest tests/contracts/test_stage_contracts.py tests/e2e/test_sdlc_workflow_mock.py`
- **Expected Artifacts:** `artifacts/<run_id>/delivery/delivery_result.v1.json`
- **Metrics:** `stage_success_rate`, `automated_execution_seconds`
- **Team Ownership:** `platform-team` (`feature/workflow-integration`)
- **Definition of Done:** Zero unauthorized GitHub writes, zero duplicate Jira tickets, mock runs always stay dry-run with `definition_of_done_satisfied=False`.
