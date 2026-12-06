# Enterprise Coding Agent — Capstone

**Coding Agents in the Enterprise SDLC: Guardrails, Review Load, and Real Productivity on Private Repositories.**

This repository houses the core **Enterprise Coding Agent** (FastAPI + LangGraph + LangChain + Streamlit), standalone **MCP Jira/GitHub orchestrators**, target benchmark repositories under `repos/`, and supporting research documentation under `docs/`.

---

## Repository Structure

```text
Capstone/
├── src/
│   └── coding_agent/           # Core Enterprise Coding Agent package
│       ├── agents/             # Requirement analyzer & implementation planner agents
│       ├── api/                # FastAPI routes (/planning/from-text, /tasks, /approve)
│       ├── graph/              # LangGraph workflows & state definitions
│       ├── integrations/       # External service clients (Jira)
│       ├── llm/                # Multi-LLM provider factory (Ollama, OpenAI, Gemini, Groq)
│       ├── schemas/            # Pydantic input/output & metrics schemas
│       ├── config.py           # Environment configuration (pydantic-settings)
│       └── main.py             # FastAPI application entrypoint
├── ui/
│   └── app.py                  # Streamlit dashboard frontend
├── tests/                      # Unit tests (pytest)
├── mcp/                        # MCP stdio servers & orchestrators (Jira, GitHub, Confluence)
│   ├── run.sh                  # Bash launcher for MCP workflows
│   ├── run.bat                 # Windows CMD launcher for MCP workflows
│   ├── launch.py               # Python CLI dispatcher
│   ├── jira_mcp_server.py      # Jira REST API v3 MCP server
│   ├── github_mcp_server.py    # GitHub REST API MCP server
│   └── requirements.txt        # MCP-specific Python dependencies
├── repos/
│   └── spring-petclinic/       # Target benchmark repository (Java / Spring Boot)
├── docs/                       # Architecture guides, diagrams, and research literature
├── workspace/                  # Runtime agent workspace (ignored except .gitkeep)
├── .github/workflows/ci.yml    # CI pipeline (Ruff, Pytest, Bandit)
├── .env.example                # Environment variable template (never commit .env)
└── pyproject.toml              # Project metadata, dependencies, and tool configuration
```

---

## Prerequisites

- [Git](https://git-scm.com/downloads)
- Python 3.11+
- [Ollama](https://ollama.com/download) (only if using local LLMs)
- API keys for cloud providers (only if using OpenAI, Google Gemini, Groq, or Anthropic)

---

## 1. Setup Environment

Create and activate a virtual environment from the repository root:

**Windows PowerShell**
```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

**macOS / Linux / Git Bash**
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Create your local `.env` from the template and configure your chosen LLM provider:

```powershell
Copy-Item .env.example .env
```

> Never commit `.env` or API keys to Git.

---

## 2. Run the Enterprise Coding Agent

Open two terminals from the repository root with `.venv` activated:

**Terminal 1 — FastAPI Backend**
```powershell
python -m uvicorn coding_agent.main:app --reload --port 8000
```
- Health check: `GET http://localhost:8000/health`
- Swagger UI: `http://localhost:8000/docs`
- Planning endpoint: `POST http://localhost:8000/planning/from-text`

**Terminal 2 — Streamlit UI**
```powershell
python -m streamlit run ui/app.py
```
- Dashboard: `http://localhost:8501`

Flow: `Streamlit UI → FastAPI → LangGraph agents → LangChain LLM provider → configured model`.

---

## 3.1. Discover the Target Repository

Set `TARGET_REPO_PATH` in `.env` to the target repository path. Relative paths
are resolved from the Capstone root; absolute paths may point outside this
checkout. Optionally set `TARGET_REPO_OWNER` and `TARGET_REPO_NAME` as the
expected GitHub identity when the target has a separate remote. A mismatch with
the target checkout's Git `origin` is reported instead of being silently
overridden. Do not copy the framework's `GITHUB_OWNER`/`GITHUB_REPO` values into
target settings for a nested snapshot. The older `CAPSTONE_TARGET_REPO` remains a
fallback when `TARGET_REPO_PATH` is blank.

Run the read-only discovery from the Capstone root:

```bash
PYTHONPATH=src python -m coding_agent.integrations.repository_discovery
```

The JSON output includes Git metadata, working-tree counts, detected languages,
frameworks, build files, and source/test directories. It does not fetch from
remotes or execute target-repository code. For a nested snapshot such as
`repos/spring-petclinic`, the target directory is inventoried independently,
while Git metadata identifies the enclosing Capstone checkout.

Build, load, or refresh the structured repository knowledge base:

```bash
PYTHONPATH=src python -m coding_agent.knowledge.knowledge_base build
PYTHONPATH=src python -m coding_agent.knowledge.knowledge_base load
PYTHONPATH=src python -m coding_agent.knowledge.knowledge_base build --refresh
```

The cache is written outside the target repository under `.agentic_sdlc/knowledge`.
It inventories source, tests, build metadata, and repository guidance such as
README, `.editorconfig`, and Checkstyle files using static analysis. It records
heuristic classifications as such and does not execute the PetClinic application
or tests.

Refresh read-only GitHub MCP metadata separately from the source inventory:

```bash
PYTHONPATH=src .venv/bin/python -m coding_agent.knowledge.github_context
```

GitHub context is stored in a sidecar beside the local knowledge-base cache, so
remote refreshes do not rebuild or invalidate source and test inventories. The
integration validates repository identity and uses GitHub commit-comparison
ancestry for synchronization status; it never fetches or modifies the target.
For a local-only nested snapshot, target GitHub identity and synchronization
remain unavailable instead of inheriting the Capstone remote.

---

## 4. Run MCP Integrations (`mcp/`)

Install the MCP dependencies into your activated environment:

```bash
python -m pip install -r mcp/requirements.txt
```

Configure the Jira, GitHub, or Confluence variables in the root `.env`, then run via `mcp/run.sh` (Bash) or `mcp/run.bat` (Windows CMD):

```bash
bash mcp/run.sh jira
bash mcp/run.sh github
bash mcp/run.sh confluence
```

See [mcp/README.md](mcp/README.md) for provider overrides, automatic fallback chains, and troubleshooting.

---

## 5. Quality & Verification Checks

Run linting, unit tests, and security scanning from the repository root:

```bash
ruff check src tests ui
pytest tests
bandit -r src/coding_agent
```
