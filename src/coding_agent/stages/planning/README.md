# Planning Stage (`stages/planning`)

- **Purpose:** Requirement analysis, development task breakdown, and testing-aware implementation planning.
- **Input Contract:** `PlanningStageInput` (`src/coding_agent/schemas/workflow.py`)
- **Output Contract:** `PlanningStageOutput` (`src/coding_agent/schemas/workflow.py`)
- **Dependencies:** None (entry stage; consumes Jira or manual requirement input).
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage planning --input fixtures/planning/input.json --mode mock
  ```
- **Mock Fixtures:** `fixtures/planning/input.json`, `fixtures/planning/cp3_approved_plan.json`
- **Unit & Contract Tests:** `pytest tests/test_jira_planning.py tests/contracts/test_stage_contracts.py`
- **Expected Artifacts:** `artifacts/<run_id>/planning/implementation_plan.v1.json`
- **Metrics:** `tasks_count`, `llm_request_count`, `automated_execution_seconds`
- **Team Ownership:** `planning-team` (`feature/framework-contracts`)
- **Definition of Done:** Preserves existing `/planning/*` APIs, passes contract tests in mock & real modes, documents prompt/schema changes.
