# Ensemble Code Review Stage (`stages/code_review`)

- **Purpose:** Performs independent parallel multi-LLM code reviews (GPT, Claude, Gemini) and consolidates findings with agreement metrics and critical-security preservation.
- **Input Contract:** `CodeReviewInput` (`src/coding_agent/schemas/review.py`)
- **Output Contract:** `CodeReviewOutput` (`src/coding_agent/schemas/review.py`)
- **Dependencies:** `implementation`, `testing`, `quality` (for `phase="consolidated"`)
- **Registered Benchmark Variants:** `default`, `review_single_llm`, `review_ensemble`, `review_weighted_consensus`
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage code_review --input fixtures/review/input.json --mode mock
  ```
- **Mock Fixtures:** `fixtures/review/input.json`, `fixtures/review/cp3_result.json`
- **Unit & Integration Tests:** `pytest tests/unit/test_core_framework.py tests/contracts/test_stage_contracts.py tests/integration/test_stage_interactions.py`
- **Expected Artifacts:** `artifacts/<run_id>/code_review/code_review_result.v1.json`
- **Metrics:** `findings_per_reviewer`, `reviewer_agreement_ratio`, `review_duration_seconds`
- **Team Ownership:** `ensemble-review-team` (`feature/ensemble-review`)
- **Definition of Done:** Never modifies code (`code_modified=False`); majority vote never dismisses verified critical security findings.
