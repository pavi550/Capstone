# Independent Stage Development Guide

Every team can develop, test, and benchmark its assigned SDLC stage without waiting for upstream or downstream teams.

## 1. Run Your Stage Standalone via CLI

```bash
python -m coding_agent.cli list-stages

python -m coding_agent.cli run-stage --stage implementation --input fixtures/implementation/input.json --mode mock
python -m coding_agent.cli run-stage --stage testing --input fixtures/testing/input.json --mode mock
python -m coding_agent.cli run-stage --stage quality --input fixtures/quality/input.json --mode mock
python -m coding_agent.cli run-stage --stage code_review --input fixtures/review/input.json --mode mock
python -m coding_agent.cli run-stage --stage scoring --input fixtures/scoring/input.json --mode mock
```

## 2. Run Your Stage via Streamlit Workbench

```bash
python -m streamlit run ui/workbench.py
```

Select your stage, pick a CP-3 fixture, inspect the Pydantic schema, click **Execute Stage**, and inspect metrics, outputs, and generated artifacts under `artifacts/<run_id>/<stage>/`.

## 3. Run Your Stage via FastAPI

```bash
python -m uvicorn coding_agent.main:app --reload --reload-dir src --port 8000
```

- `GET /stages` — list stages & variants
- `GET /stages/{stage_id}/schema` — inspect Pydantic JSON schemas
- `POST /stages/{stage_id}/execute` — execute a stage in `mock` or `real` mode
- `GET /stages/artifacts/{run_id}` — inspect run artifacts

## 4. Rules for Team Stage Code

- Place internal code inside `src/coding_agent/stages/<your_stage>/` (`stage.py`, `agent.py`, `workflow.py`, `prompts.py`, `service.py`, `validators.py`, `metrics.py`, `mock.py`).
- **Never** import another stage's internal package (`coding_agent.stages.<other>`).
- **Never** store tokens/keys in `ExecutionContext` or checkpoint state.
- **Never** modify `repos/spring-petclinic` on protected branches (`main`/`master`); use isolated Git worktrees (`WorkspaceRef.assert_writable_isolated()`).
