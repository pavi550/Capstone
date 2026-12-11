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
│   └── app.py                  # Streamlit 8-stage SDLC dashboard + Centralized Log Viewer
├── scripts/                    # Cross-platform service lifecycle scripts (.ps1 & .sh)
│   ├── start.ps1 / start.sh    # Start FastAPI backend + Streamlit frontend with health checks
│   ├── stop.ps1 / stop.sh      # Gracefully stop owned services (protects active runs)
│   ├── restart.ps1 / restart.sh
│   ├── status.ps1 / status.sh  # Inspect PIDs, ports, health, and log paths
│   └── logs.ps1 / logs.sh      # Filter and follow centralized & per-Jira logs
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

The recommended setup is automatic. From the repository root, run the start launcher for your shell. The launcher copies `.env.example` to `.env` when `.env` does not exist, dynamically resolves Python, creates `.venv` when missing or stale, upgrades `pip`, and installs the project with development dependencies using `pip install -e ".[dev]"` before starting the backend and UI.

**Windows CMD**
```bat
scripts\start.bat
```

**Windows PowerShell**
```powershell
.\scripts\start.ps1
```

**Linux/macOS Bash**
```bash
./scripts/start.sh
```

Optional setup flags:

```text
Skip package installation: --skip-install (CMD/Bash) or -SkipInstall (PowerShell)
Recreate the virtual environment: --recreate-venv (CMD/Bash) or -RecreateVenv (PowerShell)
Override Python: CAPSTONE_PYTHON (CMD/Bash) or -Python <path> (PowerShell)
```

PowerShell example:

```powershell
$env:CAPSTONE_PYTHON = "C:\Path\To\Python\python.exe"
.\scripts\start.ps1
```

The equivalent manual setup is:

**Windows PowerShell**
```powershell
py -3.11 -m venv .venv
# or select an available Python dynamically: py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

**Linux/macOS Bash**
```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

Create your local `.env` from the template and configure your chosen LLM provider:

```powershell
Copy-Item .env.example .env
```

> Never commit `.env` or API keys to Git.

---

## 2. Quick Start — Service Lifecycle Management

Use the lifecycle scripts under `scripts/` to start, stop, restart, inspect, and view logs for the FastAPI backend and Streamlit dashboard in one command (GitHub and Jira MCP servers are stdio processes spawned on demand).

### Windows (CMD or PowerShell — no ExecutionPolicy changes required)
```powershell
# Recommended on any Windows machine (works out of the box in CMD & PowerShell)
.\scripts\start.bat
.\scripts\start.bat --debug
.\scripts\status.bat
.\scripts\logs.bat --service application --lines 100
.\scripts\logs.bat --service errors --level ERROR
.\scripts\logs.bat --service execution --jira CP-2 --run-id exec-1234567890ab --follow
.\scripts\stop.bat
.\scripts\stop.bat --force
.\scripts\restart.bat
```

### Windows (PowerShell native `.ps1` alternative)
```powershell
# If PowerShell blocks .ps1 scripts on a fresh machine, run once:
#   Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
# Or pass: powershell -ExecutionPolicy Bypass -File .\scripts\start.ps1
.\scripts\start.ps1
.\scripts\start.ps1 -DebugMode
.\scripts\status.ps1
.\scripts\logs.ps1 -Service application -Lines 100
.\scripts\logs.ps1 -Service errors -Level ERROR
.\scripts\logs.ps1 -Service execution -Jira CP-2 -RunId exec-1234567890ab -Follow
.\scripts\stop.ps1
.\scripts\stop.ps1 -Force
.\scripts\restart.ps1
```

### Linux / macOS (Bash)
```bash
# Start services (add --debug for DEBUG logs, --reload for uvicorn auto-reload)
./scripts/start.sh
./scripts/start.sh --debug

# Check service status
./scripts/status.sh

# View / filter / follow centralized logs
./scripts/logs.sh --service application --lines 100
./scripts/logs.sh --service errors --level ERROR
./scripts/logs.sh --service execution --jira CP-2 --run-id exec-1234567890ab --follow

# Gracefully stop / restart services
./scripts/stop.sh
./scripts/stop.sh --force
./scripts/restart.sh
```

**Manual Two-Terminal Startup (Alternative)**

- **Backend:** `python -m uvicorn coding_agent.main:app --reload --port 8000` (`GET http://127.0.0.1:8000/health`, Swagger UI at `/docs`, Log APIs at `/logs/*`)
- **Frontend:** `python -m streamlit run ui/app.py` (`http://127.0.0.1:8501`)

Flow: `Streamlit UI → FastAPI → LangGraph / Execution Orchestrator → Parallel Agents & MCP → Configured LLM Provider`.

---

## 2.1. Centralized Logging Architecture

All logs are written under `logs/` (git-ignored) in both human-readable UTC text (`.log`) and structured JSON lines (`.jsonl`):

```text
logs/
├── application.log / .jsonl    # Unified application stream
├── backend.log / .jsonl        # FastAPI HTTP requests, APIs, lifecycle
├── frontend.log / .jsonl       # Streamlit UI events
├── orchestrator.log / .jsonl   # SDLC pipeline & parallel worker orchestration
├── errors.log / .jsonl         # Centralized ERROR and CRITICAL events + stack traces
├── audit.log / .jsonl          # Persistent HITL 1 & HITL 2 approval & governance trail
├── services/                   # Per-integration streams (jira, github, confluence, mcp, llm, ci)
└── executions/
    └── <JIRA_KEY>/
        └── <EXECUTION_ID>/
            ├── execution.log / .jsonl  # Full isolated Jira execution log
            └── <phase>.log / .jsonl    # Per-phase logs (coding_agent, testing_agent, etc.)
```

- **Log Levels:** `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. Override globally with `LOG_LEVEL=DEBUG` (or `start.ps1 -DebugMode` / `start.sh --debug`) or per-service via `LOG_SERVICE_LEVELS=backend=DEBUG,ci=DEBUG`.
- **Rotation & Retention:** Rotating files default to 10 MB (`LOG_MAX_BYTES=10485760`), 5 backups (`LOG_BACKUP_COUNT=5`), and 30-day operational retention (`LOG_RETENTION_DAYS=30`). Audit logs (`audit.log`) and active execution logs are protected from operational pruning.
- **Secret Redaction:** API keys, tokens (`ghp_`, `github_pat_`, `sk-`, `AIza`, `ATATT`, `Bearer`), credentials in URLs, and configured `.env` secrets are automatically masked as `[REDACTED]` before writing to console, disk, APIs, or downloads.
- **Streamlit Centralized Log Viewer:** Switch the sidebar **Dashboard mode** to **Centralized Log Viewer** to inspect any log stream or Jira execution log, filter by level/service/agent/search, expand stack traces, toggle live refresh, and download sanitized `.log` / `.jsonl` exports without modifying the 8-stage SDLC layout.
- **Troubleshooting & Restart Recovery:**
  - If startup reports a **port conflict**, stop the conflicting process or change `BACKEND_PORT` / `FRONTEND_PORT` in `.env`.
  - If `stop` warns about **active executions**, wait for completion or re-run with `-Force` / `--force`. After restarting, open the dashboard and click **Recover Abandoned Runs** (or `POST /executions/recover`) — persisted SQLite runs, approvals, and Jira logs remain intact across restarts.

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

---

## Automatic Service Setup & Launch

The start launchers perform setup automatically: they resolve an available Python interpreter, create `.venv` when missing, upgrade `pip`, and install `-e .[dev]` before starting the backend and frontend.

Windows PowerShell options:
```powershell
.\scripts\start.ps1                         # Automatic setup and start
.\scripts\start.ps1 -SkipInstall           # Skip package installation
.\scripts\start.ps1 -RecreateVenv          # Recreate .venv, then start
.\scripts\start.ps1 -Python "C:\Path\Python\python.exe"
```

CMD/Bash launcher-only options:
```bat
scripts\start.bat --skip-install
scripts\start.bat --recreate-venv
```
```bash
./scripts/start.sh --skip-install
./scripts/start.sh --recreate-venv
```
