# Enterprise Coding Agent

Capstone: **Coding Agents in Enterprise SDLC: Guardrails, Review Load and Real Productivity on Private Repositories**.

MVP 1: Requirement analysis, task breakdown, implementation planning and execution metrics using FastAPI, LangGraph, LangChain and Streamlit.

## 1. Prerequisites

- [Git](https://git-scm.com/downloads)
- Python 3.11 — standalone Python, Anaconda or Miniconda
- [Ollama](https://ollama.com/download) (only for local LLMs)
- API key and internet access (only for cloud LLMs)

Commands below use Windows PowerShell.

## 2. Clone the repository

```powershell
git clone <REPOSITORY_URL>
cd enterprise-coding-agent
```

Replace `<REPOSITORY_URL>` with the shared Git repository URL. Ensure you have repository access.

## 3. Set up Python environment

Choose **one** option.

### Option A: Anaconda / Miniconda

```powershell
conda create -n coding-agent python=3.11 -y
conda activate coding-agent
```

### Option B: Python without Conda

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Install dependencies (common to both options):

```powershell
python -m pip install -e ".[dev]"
python -m pip check
```

## 4. Configure the LLM

Create a local configuration file from the shared template (first-time setup):

```powershell
Copy-Item .env.example .env
```

Edit `.env` to select a provider and model.

### Ollama (default)

```dotenv
LLM_PROVIDER=ollama
LLM_MODEL=qwen2.5-coder:7b
OLLAMA_BASE_URL=http://localhost:11434
```

### OpenAI

```dotenv
LLM_PROVIDER=openai
LLM_MODEL=gpt-4.1-mini
OPENAI_API_KEY=your_api_key
```

### Google Gemini

```dotenv
LLM_PROVIDER=gemini
LLM_MODEL=gemini-2.5-flash
GOOGLE_API_KEY=your_api_key
```

### Groq

```dotenv
LLM_PROVIDER=groq
LLM_MODEL=your_groq_model
GROQ_API_KEY=your_api_key
```

Use a model available to your provider/account. Cloud API usage may incur charges. Never commit `.env` or API keys; commit only `.env.example`. Send only approved data to cloud providers.

## 5. Run Ollama (local LLM only)

Check whether the Ollama server is running:

```powershell
Invoke-RestMethod http://localhost:11434/api/tags
```

If the server is not running, start Ollama using `ollama serve` in a separate terminal and keep it running. Then, in another terminal, download the configured model (first time only):

```powershell
ollama pull qwen2.5-coder:7b
ollama list
ollama ps
```

If you selected another local model, pull that model instead. The backend loads the model automatically; `ollama run` is not required. `ollama ps` can be empty when idle. Skip this section for OpenAI, Gemini or Groq.

## 6. Run the application

Open two terminals from the cloned project root. In each, activate your chosen Python environment from step 3.

### Terminal 1 — FastAPI backend

```powershell
python -m uvicorn coding_agent.main:app --reload --port 8000
```

Swagger: http://localhost:8000/docs

Endpoint: `POST /planning/from-text`

### Terminal 2 — Streamlit UI

```powershell
python -m streamlit run ui/app.py
```

Application: http://localhost:8501

Enter a requirement title, description and acceptance criteria, then submit to view analysis, tasks, implementation plan and execution metrics. Keep both terminals running.

Restart FastAPI and Streamlit after changing `.env`.

## 7. Project structure

```text
enterprise-coding-agent/
├── src/coding_agent/
│   ├── agents/
│   ├── api/
│   ├── graph/
│   ├── integrations/
│   ├── llm/provider.py
│   ├── schemas/
│   ├── config.py
│   └── main.py
├── tests/
├── ui/app.py
├── workspace/
├── .env.example
├── .gitignore
├── pyproject.toml
└── README.md
```

Flow: Streamlit → FastAPI → LangGraph agents → LangChain LLM provider → configured model.

## 8. Troubleshooting

Verify dependencies and LLM connectivity from the activated project environment:

```powershell
python -c "import pandas, fastapi, langgraph.graph, streamlit; print('Dependencies OK')"
python -c "from coding_agent.llm.provider import get_llm; print(get_llm().invoke('Say hello').content)"
```

- **Module not found:** Activate the correct environment and reinstall with `python -m pip install -e ".[dev]"`.
- **Ollama connection error:** Check the server and configured model using `ollama list`.
- **Windows DLL blocked:** Check Windows Application Control and use an approved development environment; consult your administrator if managed.
- **Stop the application:** Press `Ctrl+C` in the backend and UI terminals.

For benchmarking, use the same model, model settings and tested dependency versions across team members.
