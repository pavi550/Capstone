# Testing Stage (`stages/testing`)

- **Purpose:** Generates and executes automated unit, integration, and regression tests (JUnit, Maven Surefire/Failsafe, JaCoCo, Gradle) against an isolated workspace.
- **Input Contract:** `TestingInput` (`src/coding_agent/schemas/testing.py`)
- **Output Contract:** `TestingOutput` (`src/coding_agent/schemas/testing.py`)
- **Dependencies:** `implementation`
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage testing --input fixtures/testing/input.json --mode mock
  ```
- **Mock Fixtures:** `fixtures/testing/input.json`, `fixtures/testing/cp3_result.json`
- **Unit & Integration Tests:** `pytest tests/contracts/test_stage_contracts.py tests/integration/test_stage_interactions.py`
- **Expected Artifacts:** `artifacts/<run_id>/testing/test_execution.v1.log`, `test_result.v1.json`
- **Metrics:** `tests_total`, `tests_passed`, `tests_failed`, `line_coverage_percent`, `test_generation_seconds`
- **Team Ownership:** `testing-team` (`feature/testing-agent`)
- **Definition of Done:** Distinguishes `existing` vs `generated` vs `executed` tests; sets `execution_evidence_verified=True` only on real executed logs.
