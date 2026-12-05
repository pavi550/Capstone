# Team Ownership & Git Collaboration Guide

## 1. Team Ownership Matrix

| Team | Owned Modules | Suggested Feature Branch | Primary Benchmark Focus |
|---|---|---|---|
| Platform / Contracts | `core/`, `schemas/`, `graph/`, `api/`, `configs/` | `feature/framework-contracts` | Orchestration, checkpointing, artifact integrity |
| Planning Team | `stages/planning/`, `agents/`, `integrations/jira_client.py` | `sdlcflow` / `feature/framework-contracts` | Requirement analysis, testing-aware planning, HIL |
| Repository Context Team | `stages/repository_context/`, `knowledge/`, `integrations/repository_discovery.py`, `integrations/github_mcp_client.py` | `feature/repository-context` | Static KB indexing, cache hit rate, GitHub MCP sync |
| Implementation Team | `stages/implementation/` | `feature/code-implementation` | Single-LLM vs Multi-LLM vs Agentic file editing |
| Testing Team | `stages/testing/` | `feature/testing-agent` | JUnit/Surefire/Failsafe/JaCoCo execution & coverage |
| Quality & Security Team | `stages/quality/` | `feature/quality-security` | SonarQube, Checkstyle, PMD, SpotBugs, OWASP |
| Ensemble Review Team | `stages/code_review/` | `feature/ensemble-review` | GPT + Claude + Gemini voting, consensus, judge |
| Scoring & Benchmark Team | `stages/scoring/`, `tests/benchmarks/` | `feature/scoring-benchmark` | Deterministic scoring, manual vs AI productivity |
| Workflow Integration | `graph/sdlc_workflow.py`, `ui/workbench.py`, `tests/e2e/` | `feature/workflow-integration` | Fan-out/fan-in joins, retry & governance gates |

## 2. Branching Strategy

- **Integration branch:** `sdlcflow` (PRs must pass Ruff, contract tests, mock E2E, full regression, and Bandit).
- **Feature branches:** Teams branch from `sdlcflow` using the branch names above and open PRs back to `sdlcflow`.
- **No direct pushes** to `main` or protected target repository branches (`repos/spring-petclinic`).

## 3. Module Definition of Done (DoD)

1. Stage implements `SDLCStage` / `BaseSDLCStage` with zero cross-stage internal imports.
2. Mock and real implementations satisfy the identical Pydantic input/output contract.
3. Standalone CLI (`python -m coding_agent.cli run-stage ...`) and FastAPI (`POST /stages/{stage_id}/execute`) succeed.
4. Unit tests, contract tests, and stage `README.md` are updated and passing in CI without paid API credentials.
