# Benchmarking & Evaluation Guide

## 1. Common Benchmark Scenario (Jira CP-3)

All teams share the **Spring PetClinic CP-3** (*Implement Pagination for the Owners List*) fixtures under `fixtures/` so alternative algorithms, prompts, and LLM providers are evaluated on identical baselines.

## 2. Comparing Variants

Register alternative implementations in `StageRegistry` (for example `implementation_single_llm`, `implementation_multi_llm`, `review_single_llm`, `review_ensemble`, `review_weighted_consensus`) and run them with identical inputs:

```bash
python -m coding_agent.cli run-stage \
  --stage code_review \
  --variant review_ensemble \
  --input fixtures/review/input.json \
  --mode mock
```

## 3. Data Integrity & Provenance Rules

- Every metric carries explicit `DataProvenance` (`measured`, `estimated`, `mock`, `unavailable`).
- **Never** treat mock outputs as production or empirical benchmark evidence.
- **Never** calculate precision, recall, or false-positive rates without human-validated ground-truth labels (`verified_true_positives` / `verified_false_positives` remain `None` until labeled).
- Keep scoring weights in `configs/scoring.yaml` clearly labeled as provisional and configurable.
- Hard quality gates (`block_on_verified_critical_security_findings`, `block_on_required_test_failure`, `require_human_approval`) cannot be overridden by a high weighted score.
