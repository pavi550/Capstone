# Modular Agentic AI SDLC Framework Architecture

## 1. Existing Architecture Assessment & Migration Plan

### Reusable Existing Components (Preserved Without Breaking Changes)

| Existing Module | Status | Reuse Strategy |
|---|---|---|
| `src/coding_agent/agents/` & `graph/planning_workflow.py` | Operational (HIL + testing-aware) | Wrapped by `stages/planning/stage.py`; existing `/planning/*` APIs preserved intact. |
| `src/coding_agent/integrations/jira_client.py` | Operational | Reused directly by `planning_routes.py` for Jira read/create. |
| `src/coding_agent/knowledge/` & `integrations/repository_discovery.py` | Operational (cached PetClinic KB) | Wrapped by `stages/repository_context/stage.py`. |
| `src/coding_agent/integrations/github_mcp_client.py` & `knowledge/github_context.py` | Operational (read-only MCP + sidecar) | Reused for remote repository synchronization context; write tools remain strictly blocked in read-only client. |
| `src/coding_agent/llm/provider.py` | Operational (multi-LLM + fallback) | Kept as single LLM abstraction (no duplicate `providers/` package created). |
| `ui/app.py` | Operational (Planning + HIL UI) | Preserved separately from the new Stage Development Workbench (`ui/workbench.py`). |
| `mcp/` | Operational | Preserved untouched as standalone MCP server infrastructure. |

### Non-Disruptive Migration Strategy

1. Add `src/coding_agent/core/` contracts, context, artifact manager, metrics, and registry alongside existing modules.
2. Add versioned stage schemas (`implementation.py`, `testing.py`, `quality.py`, `review.py`, `scoring.py`, `workflow.py`) without altering existing `planning.py`, `repository.py`, or `github.py`.
3. Add independent stage packages under `src/coding_agent/stages/` with zero cross-stage internal imports.
4. Register `/stages/*` and `/workflows/*` FastAPI routers in `main.py` alongside existing `/planning/*` and `/tasks/*` routers.
5. Teams incrementally replace `Mock*Stage` factories in `StageRegistry` with real implementations without changing orchestrator code.

---

## 2. Layered Modular Architecture

```mermaid
flowchart TB
    subgraph UI["User & Developer Interfaces"]
        APP["ui/app.py\n(Existing SDLC Planning & HIL UI)"]
        WB["ui/workbench.py\n(Stage Development Workbench)"]
        CLI["coding_agent.cli\n(run-stage / run-workflow)"]
    end

    subgraph API["FastAPI Layer (src/coding_agent/api)"]
        PR["planning_routes.py\n(Backward-Compatible)"]
        SR["stage_routes.py\n(/stages/*)"]
        WR["workflow_routes.py\n(/workflows/*)"]
    end

    subgraph CORE["Shared Core & Governance (src/coding_agent/core)"]
        REG["StageRegistry\n(Dependency Injection)"]
        CTX["ExecutionContext & WorkspaceRef\n(No Raw Credentials)"]
        ART["ArtifactManager\n(Immutable Checksummed JSON/Diff)"]
        MET["SharedStageMetrics & Provenance"]
    end

    subgraph ORCH["LangGraph Orchestration (src/coding_agent/graph)"]
        PW["planning_workflow.py"]
        SW["sdlc_workflow.py\n(Parallel Fan-Out / Fan-In)"]
    end

    subgraph STAGES["Independent Team Stages (src/coding_agent/stages)"]
        S1["planning"]
        S2["repository_context"]
        S3["plan_validation"]
        S4["implementation"]
        S5["testing"]
        S6["quality"]
        S7["code_review"]
        S8["scoring"]
        S9["final_approval"]
        S10["delivery"]
    end

    APP --> PR
    WB --> REG
    WB --> SW
    CLI --> REG
    CLI --> SW
    SR --> REG
    WR --> SW
    SW --> REG
    REG --> STAGES
    STAGES --> CTX
    STAGES --> ART
    STAGES --> MET
```

---

## 3. End-to-End LangGraph SDLC Skeleton (Fan-Out / Fan-In)

```mermaid
flowchart TD
    START([START]) --> P[planning]
    P --> RC[repository_context]
    RC --> PV[plan_validation]
    PV --> IMPL[implementation]
    IMPL --> T[testing]
    IMPL --> Q[quality]
    IMPL --> IR[initial_code_review]
    T --> CR[consolidated_code_review]
    Q --> CR
    IR --> CR
    CR --> SC[scoring]
    SC --> FA[final_approval]
    FA --> DEL[delivery]
    DEL --> DOD[definition_of_done]
    DOD --> END([END])
```

- **Parallel safety:** `testing`, `quality`, and `initial_code_review` write to distinct state keys and append-only artifact/warning reducers while consuming the same immutable implementation artifact.
- **Governance invariant:** Mock execution always sets `is_mock=True`, `production_gate_eligible=False`, `quality_gate_outcome=blocked_mock`, and `definition_of_done_satisfied=False`.
