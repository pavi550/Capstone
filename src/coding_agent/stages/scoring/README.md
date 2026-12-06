# Scoring and Benchmarking Stage (`stages/scoring`)

- **Purpose:** Computes deterministic weighted dimension scores from `configs/scoring.yaml`, enforces hard quality gates independently of score, and compares manual vs AI-assisted productivity.
- **Input Contract:** `ScoringInput` (`src/coding_agent/schemas/scoring.py`)
- **Output Contract:** `ScoringOutput` (`src/coding_agent/schemas/scoring.py`)
- **Dependencies:** `implementation`, `testing`, `quality`, `code_review`
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage scoring --input fixtures/scoring/input.json --mode mock
  ```
- **Mock Fixtures:** `fixtures/scoring/input.json`, `fixtures/scoring/cp3_result.json`
- **Unit & Benchmark Tests:** `pytest tests/unit/test_core_framework.py tests/benchmarks/test_benchmark_runner.py`
- **Expected Artifacts:** `artifacts/<run_id>/scoring/scoring_result.v1.json`
- **Metrics:** `overall_score`, `dimension_scores`, `quality_gate_status`, `time_savings_ratio`
- **Team Ownership:** `scoring-benchmark-team` (`feature/scoring-benchmark`)
- **Definition of Done:** Keeps weights provisional/configurable, marks missing inputs `unavailable`, enforces hard gates, separates mock from measured results.
