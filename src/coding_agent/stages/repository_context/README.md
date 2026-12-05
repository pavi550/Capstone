# Repository Context Stage (`stages/repository_context`)

- **Purpose:** Discovers target repository metadata, loads/refreshes the cached Repository Knowledge Base, and optionally attaches GitHub MCP sync context.
- **Input Contract:** `RepositoryContextInput` (`src/coding_agent/schemas/workflow.py`)
- **Output Contract:** `RepositoryContextOutput` (`src/coding_agent/schemas/workflow.py`)
- **Dependencies:** `planning`
- **Standalone Execution:**
  ```bash
  python -m coding_agent.cli run-stage --stage repository_context --input fixtures/repository_context/input.json --mode mock
  ```
- **Mock Fixtures:** `fixtures/repository_context/input.json`, `fixtures/repository_context/cp3_context.json`
- **Unit & Integration Tests:** `pytest tests/test_repository_discovery.py tests/test_repository_knowledge.py tests/test_github_mcp_integration.py`
- **Expected Artifacts:** `artifacts/<run_id>/repository_context/repository_context.v1.json`
- **Metrics:** `files_processed`, `cache_hit`, `automated_execution_seconds`
- **Team Ownership:** `repository-context-team` (`feature/repository-context`)
- **Definition of Done:** Never modifies target repository, keeps cache outside target repo, distinguishes framework vs target GitHub identities.
