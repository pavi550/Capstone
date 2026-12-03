# End-to-End SDLC Flow Execution Guide (`sdlc_flow_execute.md`)

A plain-English, step-by-step handbook to set up and run the **Enterprise Coding Agent** and its **Jira / GitHub MCP** workflows from start to finish — no prior deep knowledge of FastAPI, LangGraph, or MCP required.

---

## What This Project Does (Plain-English Overview)

Instead of manually reading a Jira ticket, breaking it into engineering tasks, and drafting a technical plan, this project automates those early Software Development Life Cycle (SDLC) steps using AI agents:

```mermaid
flowchart LR
    A["1. Jira Ticket (e.g. CP-2)\nor Manual Text"] --> B["2. FastAPI Backend\n(Port 8000)"]
    B --> C["3. LangGraph AI Pipeline\nAnalyze -> Breakdown -> Plan"]
    C --> D["4. Streamlit Web Dashboard\n(Port 8501)"]
    D --> E["5. JSON Plan + CSV Metrics\n& Target Repo (repos/spring-petclinic)"]
```

- **FastAPI Backend (`src/coding_agent/`)**: The "engine" that talks to Jira and runs 3 AI agents in sequence (Requirement Analyzer → Task Breakdown → Implementation Planner).
- **Streamlit Dashboard (`ui/app.py`)**: The "web screen" in your browser where you pick a Jira ticket (or type a requirement), view the generated plan, inspect timing charts, and download JSON/CSV reports.
- **MCP Tooling (`mcp/`)**: Standalone command-line AI agents (`mcp/run.sh`) that connect directly to Jira, GitHub, and Confluence using the Model Context Protocol (MCP).
- **Target Repo (`repos/spring-petclinic/`)**: The Java Spring Boot sample application that tickets like `CP-2` and `CP-4` target.

---

## Step 0: Install Prerequisites (One-Time Setup)

Install these tools on your computer before starting:

1. **Git** — [Download Git](https://git-scm.com/downloads) (includes **Git Bash** on Windows).
2. **Python 3.11 or newer** — [Download Python](https://www.python.org/downloads/).
   - *Windows tip:* Check **"Add Python to PATH"** during installation.
3. **Choose an AI Model Provider** (pick at least one):
   - **Option A — Free Local AI (Ollama):** [Download Ollama](https://ollama.com/download) (runs on your own PC, zero API cost).
   - **Option B — Cloud AI API Key:** An API key from **OpenAI**, **Google Gemini**, or **Groq** (much faster than CPU-only local models).
4. **Optional (for live Jira / GitHub integration):**
   - An Atlassian Jira Cloud URL, account email, and [Atlassian API Token](https://id.atlassian.com/manage-profile/security/api-tokens).
   - A GitHub [Personal Access Token](https://github.com/settings/tokens) (only needed for `mcp/run.sh github`).

Verify Git and Python work by opening a terminal (Git Bash, PowerShell, or macOS/Linux Terminal):

```bash
git --version
python --version
```

*(If `python` isn't recognized on macOS/Linux, use `python3`.)*

---

## Step 1: Clone the Repository & Switch Branch

```bash
git clone https://github.com/pavi550/Capstone.git
cd Capstone
git checkout sdlcflow
```

Confirm you are in the **repository root** (you should see `pyproject.toml`, `src/`, `ui/`, `mcp/`, and `repos/`):

```bash
ls
```

> **Important:** Always run backend, UI, and test commands from this root `Capstone/` folder — **not** from inside `Capstone/mcp/`. If you ever enter `mcp/`, run `cd ..` to return to the root.

---

## Step 2: Create & Activate the Python Environment

A virtual environment (`.venv`) keeps all project libraries cleanly isolated from the rest of your computer.

### 2.1 Create `.venv` (First Time Only)

**Windows (Git Bash or PowerShell):**
```bash
python -m venv .venv
```

**macOS / Linux:**
```bash
python3 -m venv .venv
```

### 2.2 Activate `.venv` (Every Time You Open a New Terminal)

- **Windows Git Bash:**
  ```bash
  source .venv/Scripts/activate
  ```
- **Windows PowerShell:**
  ```powershell
  .\.venv\Scripts\Activate.ps1
  ```
- **macOS / Linux:**
  ```bash
  source .venv/bin/activate
  ```

When active, you will see `(.venv)` in your terminal prompt.

### 2.3 Install Dependencies

Install the core Enterprise Coding Agent and developer tools:

```bash
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

Also install the MCP dependencies (for `mcp/run.sh`):

```bash
python -m pip install -r mcp/requirements.txt
```

Verify everything installed cleanly:

```bash
python -m pip check
```

Expected output: `No broken requirements found.`

---

## Step 3: Configure Your `.env` File

`.env` holds your private AI model settings and Jira/GitHub credentials. It is listed in `.gitignore` so it is **never** committed to Git.

Copy the template to create your personal `.env`:

**Git Bash / macOS / Linux:**
```bash
cp .env.example .env
```

**Windows PowerShell:**
```powershell
Copy-Item .env.example .env
```

Open `.env` in any text editor and fill in **one** AI provider setup below, plus your Jira credentials if using live tickets.

### Option A: Local Ollama Only (Free, Works Offline)

1. Start Ollama (if not already running in the system tray):
   ```bash
   ollama serve
   ```
2. Download a model (first time only):
   - Faster on CPU (~2 GB): `ollama pull qwen2.5-coder:3b`
   - Higher quality (~5 GB, slower on CPU): `ollama pull qwen3:8b`
3. Put this in `.env`:
   ```dotenv
   LLM_PROVIDER=ollama
   LLM_MODEL=qwen2.5-coder:3b
   OLLAMA_BASE_URL=http://localhost:11434
   ```

### Option B: Cloud AI with Automatic Local Ollama Fallback (Recommended)

If your primary cloud key hits a rate limit or runs out of credits (`429`), the agent automatically falls back to your local Ollama model:

```dotenv
LLM_PROVIDER=openai
LLM_MODEL=gpt-4o-mini
OPENAI_API_KEY=your_openai_key_here

# Automatic fallback to local Ollama
LLM_FALLBACK_PROVIDERS=openai_compatible
LLM_OPENAI_COMPATIBLE_MODEL=qwen3:8b
LLM_OPENAI_COMPATIBLE_BASE_URL=http://127.0.0.1:11434/v1
LLM_OPENAI_COMPATIBLE_API_KEY=ollama
```

*(You can also use `LLM_PROVIDER=gemini` with `GOOGLE_API_KEY=...` or `LLM_PROVIDER=groq` with `GROQ_API_KEY=...`.)*

### Adding Jira Integration (Optional but Recommended)

Add these lines in `.env` so the backend and Streamlit UI can fetch live tickets like `CP-2` and `CP-4`:

```dotenv
JIRA_BASE_URL=https://your-domain.atlassian.net
JIRA_EMAIL=your-email@example.com
JIRA_API_TOKEN=your_atlassian_api_token
```

> **Security Rule:** Never share `.env`, never paste API tokens into chat or screenshots, and never commit `.env` to Git.

---

## Step 4: Execute the End-to-End SDLC Flow

You will use **two terminals**, both in the repository root (`Capstone/`) with `.venv` activated.

### Terminal 1 — Start the FastAPI Backend

```bash
python -m uvicorn coding_agent.main:app --reload --reload-dir src --port 8000
```

Leave Terminal 1 running. You should see: `Application startup complete.`

- Interactive API docs (Swagger UI): open **http://127.0.0.1:8000/docs** in your browser.

### Quick API Smoke Check (Optional — Run in a Separate Terminal)

1. **Check backend health:**
   ```bash
   curl http://127.0.0.1:8000/health
   ```
   Expected: `{"status":"ok"}`

2. **List open Jira tickets:**
   ```bash
   curl http://127.0.0.1:8000/planning/jira/issues
   ```
   Expected: JSON list of open tickets (e.g., `CP-4`, `CP-3`, `CP-2`, `CP-1`).

3. **Preview a parsed Jira ticket (without calling the LLM):**
   ```bash
   curl http://127.0.0.1:8000/planning/jira/issues/CP-2
   ```
   Expected: JSON containing `title`, `description`, and extracted `acceptance_criteria`.

4. **Generate a full SDLC plan directly from Jira:**
   ```bash
   curl -X POST http://127.0.0.1:8000/planning/from-jira/CP-2
   ```

*(No Jira configured? You can also test manually with `POST /planning/from-text` via Swagger at http://127.0.0.1:8000/docs.)*

---

### Terminal 2 — Start the Streamlit Web Dashboard

In a second terminal at the `Capstone/` root (with `.venv` activated):

```bash
python -m streamlit run ui/app.py
```

Open **http://localhost:8501** in your browser.

### Using the Dashboard Step by Step

1. **Check the left sidebar**: Confirm your configured LLM provider, fallback provider (if any), and `Jira Integration: Configured`.
2. **Choose your Requirement Source**:
   - **From Jira Ticket**:
     1. Click **Load Open Jira Tickets** to fetch live tickets from Jira.
     2. Pick a ticket from the dropdown (e.g. `CP-2` or `CP-4`) or type its key manually.
     3. Click **Preview Jira Ticket** to inspect the description and extracted acceptance criteria.
     4. Click **Fetch from Jira & Generate Plan** to run all 3 AI agents.
   - **Manual Text Input**:
     1. Enter a **Requirement title**, **Requirement description**, and **Acceptance criteria** (one per line).
     2. Click **Analyze Requirement & Generate Plan**.
3. **Review the Output**:
   - **Section 2 — Execution Metrics**: See how many seconds each AI agent took plus an interactive bar chart.
   - **Section 3 — Tabs**:
     - *Requirement Analysis*: Functional/non-functional requirements, ambiguities, assumptions, and clarification questions.
     - *Task Breakdown*: Ordered engineering tasks with IDs and dependencies.
     - *Implementation Plan*: Technical approach, architecture changes, implementation steps, testing strategy, security considerations, and risks.
     - *Raw JSON*: Complete machine-readable response.
   - **Section 4 & 5 — Export & History**: Download the plan as `implementation_plan.json` or export your session's timing benchmark as `agent_execution_metrics.csv`.

---

## Step 5: Run Standalone MCP Workflows (`mcp/`)

The `mcp/` folder provides standalone command-line agents that connect to Jira, Confluence, and GitHub via MCP stdio servers.

From the `Capstone/` root (with `.venv` active):

### 1. Jira AI Project Manager (Read-Only)
Lists and summarizes all open Jira tickets:
```bash
bash mcp/run.sh jira
```
*(Windows CMD alternative: `mcp\run.bat jira`)*

### 2. Confluence Connection Check (Read-Only)
Verifies your Atlassian Confluence credentials (requires `CONFLUENCE_*` in `.env`):
```bash
bash mcp/run.sh confluence
```

### 3. GitHub SDLC Agent (Writes to GitHub!)
> **Caution:** This command modifies the GitHub repository configured in `GITHUB_OWNER`/`GITHUB_REPO` in `.env` — it creates a feature branch, commits `ARCHITECTURE.md`, and opens a real Pull Request. Use a test repository or branch before running it.

```bash
bash mcp/run.sh github
```

You can also override the provider or model per run, e.g.:
```bash
bash mcp/run.sh jira openai_compatible qwen3:8b
```

---

## Step 6: Run Automated Tests & Code Quality Checks

Run these from the `Capstone/` root (with `.venv` active) before committing changes:

```bash
# 1. Code style & lint check
ruff check src tests ui mcp

# 2. Automated unit tests (offline, no live LLM credits used)
pytest tests -v

# 3. Security static analysis
bandit -r src/coding_agent
```

---

## Step 7: Stopping the App

Press **`Ctrl + C`** in Terminal 1 (FastAPI) and Terminal 2 (Streamlit) to stop both servers cleanly.

---

## Troubleshooting Quick Reference

| Error / Symptom | Cause | Fix |
|---|---|---|
| `Path 'src' does not exist` when starting `uvicorn` | Terminal is inside `Capstone/mcp/` instead of root | Run `cd ..` to return to `Capstone/`, then re-run `uvicorn`. |
| `{"detail":"Not Found"}` on `/planning/jira/issues` | Older `uvicorn` process is still running from before code changes | Press `Ctrl+C` in Terminal 1 and restart `uvicorn` from the repo root. |
| `429 - You have no credits remaining` | Cloud API account (e.g., OpenAI) has no billing credits | Top up credits, switch `LLM_PROVIDER` to `ollama`/`gemini`/`groq`, or set `LLM_FALLBACK_PROVIDERS=openai_compatible` with Ollama running. |
| `ModuleNotFoundError` (e.g., `fastapi`, `coding_agent`) | Virtual environment is not activated or package not installed | Activate `.venv` (Step 2.2) and run `python -m pip install -e ".[dev]"`. |
| Planning takes 2–3 minutes on local Ollama | 8B model (`qwen3:8b`) running on CPU (`size_vram: 0`) | Wait up to ~3 min (timeout is 600s), or switch to a smaller model (`ollama pull qwen2.5-coder:3b`) or a cloud API. |
| `Jira authentication failed (HTTP 401/403)` | Wrong `JIRA_EMAIL` or expired `JIRA_API_TOKEN` | Regenerate your token at [Atlassian API Tokens](https://id.atlassian.com/manage-profile/security/api-tokens) and restart FastAPI. |
| `Ollama connection error` | Ollama service isn't started or model isn't pulled | Run `ollama serve` in a separate terminal and check installed models with `ollama list`. |
