# Final Approval Stage (`stages/final_approval`)

- **Purpose:** Final human governance approval gate before delivery; blocks mock or failed-quality-gate runs from authorizing production delivery.
- **Input Contract:** `FinalApprovalInput` (`src/coding_agent/schemas/workflow.py`)
- **Output Contract:** `FinalApprovalOutput` (`src/coding_agent/schemas/workflow.py`)
- **Dependencies:** `scoring`
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage final_approval --input fixtures/scoring/final_approval_input.json --mode mock
  ```
- **Unit & E2E Tests:** `pytest tests/contracts/test_stage_contracts.py tests/e2e/test_sdlc_workflow_mock.py`
- **Expected Artifacts:** `artifacts/<run_id>/final_approval/final_approval.v1.json`
- **Metrics:** `stage_success_rate`, `human_waiting_seconds`
- **Team Ownership:** `platform-team` (`feature/workflow-integration`)
- **Definition of Done:** Guarantees mock runs always return `production_delivery_authorized=False`.
