## Summary

- **Assigned Stage / Module:** (e.g., `stages/implementation`, `stages/testing`, `core/contracts`)
- **Jira Ticket / Benchmark Reference:** (e.g., `CP-3`)
- **Execution Modes Tested:** [ ] Mock  [ ] Real  [ ] Benchmark

## Changes Made

-

## Shared Contract Impact

- [ ] No shared schema or `core/` contract changes
- [ ] Shared schema updated — schema version bumped and `tests/contracts/` updated

## Verification Checklist

- [ ] `ruff check src tests ui mcp` passes
- [ ] Stage unit tests pass (`pytest tests/unit/...`)
- [ ] Contract tests pass (`pytest tests/contracts/test_stage_contracts.py`)
- [ ] Mock E2E workflow passes (`pytest tests/e2e/test_sdlc_workflow_mock.py`)
- [ ] Existing regression suite passes (`pytest tests`)
- [ ] No direct cross-stage internal imports introduced
- [ ] No raw credentials stored in `ExecutionContext`, checkpoints, or fixtures
- [ ] No unauthorized changes to `repos/spring-petclinic/` or live GitHub/Jira
