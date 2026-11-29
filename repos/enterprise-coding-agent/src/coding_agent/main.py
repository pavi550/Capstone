from fastapi import FastAPI

from coding_agent.api.planning_routes import router as planning_router
from coding_agent.api.routes import router as existing_router

app = FastAPI(
    title="Enterprise Coding Agent",
    version="0.1.0"
)

# Existing API routes
app.include_router(existing_router)

# New requirement planning API
app.include_router(planning_router)


@app.get("/health")
def health():
    return {"status": "ok"}