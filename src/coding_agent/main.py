from fastapi import FastAPI

from coding_agent.api.planning_routes import router as planning_router
from coding_agent.api.routes import router as existing_router
from coding_agent.api.stage_routes import router as stage_router
from coding_agent.api.workflow_routes import router as workflow_router

app = FastAPI(title="Enterprise Coding Agent", version="0.1.0")

# Existing API routes (backward-compatible)
app.include_router(existing_router)
app.include_router(planning_router)

# Modular SDLC stage and end-to-end workflow APIs
app.include_router(stage_router)
app.include_router(workflow_router)


@app.get("/health")
def health():
    return {"status": "ok"}
