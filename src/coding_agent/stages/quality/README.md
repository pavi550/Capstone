# Quality and Security Stage (`stages/quality`)

- **Purpose:** Runs static analysis, coding standards, maintainability, and dependency security checks (SonarQube, Checkstyle, PMD, SpotBugs, OWASP Dependency-Check) and normalizes findings.
- **Input Contract:** `QualityInput` (`src/coding_agent/schemas/quality.py`)
- **Output Contract:** `QualityOutput` (`src/coding_agent/schemas/quality.py`)
- **Dependencies:** `implementation` (optional `testing` artifact reference)
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage quality --input fixtures/quality/input.json --mode mock
  ```
- **Mock Fixtures:** `fixtures/quality/input.json`, `fixtures/quality/cp3_result.json`
- **Unit & Integration Tests:** `pytest tests/contracts/test_stage_contracts.py tests/integration/test_stage_interactions.py`
- **Expected Artifacts:** `artifacts/<run_id>/quality/quality_result.v1.json`
- **Metrics:** `new_violations`, `baseline_violations`, `security_findings`, `cyclomatic_complexity_avg`
- **Team Ownership:** `quality-security-team` (`feature/quality-security`)
- **Definition of Done:** Normalizes tool outputs to `NormalizedFinding`, separates `introduced_in_change=True` from baseline findings.
