import logging
import os
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request

from coding_agent.api.execution_routes import router as execution_router
from coding_agent.api.log_routes import router as logs_router
from coding_agent.api.planning_routes import router as planning_router
from coding_agent.api.routes import router as existing_router
from coding_agent.api.stage_routes import router as stage_router
from coding_agent.api.workflow_routes import router as workflow_router
from coding_agent.core.execution_journal import get_execution_journal
from coding_agent.core.logging_config import (
    configure_logging,
    flush_all_logs,
    get_logger,
    log_context,
    log_event,
)
from coding_agent.schemas.execution import ExecutionRunStatus

logger = get_logger("backend.main")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    configure_logging(service_name="backend")
    log_event(
        logger,
        logging.INFO,
        "FastAPI backend started.",
        event="backend_started",
        service="backend",
        component="fastapi",
    )
    try:
        yield
    finally:
        log_event(
            logger,
            logging.INFO,
            "FastAPI backend shutting down gracefully; flushing logs.",
            event="backend_shutdown",
            service="backend",
            component="fastapi",
        )
        flush_all_logs()


app = FastAPI(title="Enterprise Coding Agent", version="0.1.0", lifespan=_lifespan)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    corr_id = request.headers.get("X-Correlation-ID") or f"req-{uuid4().hex[:10]}"
    t0 = time.perf_counter()
    with log_context(service="backend", component="http", correlation_id=corr_id):
        try:
            response = await call_next(request)
        except Exception:
            duration = round(time.perf_counter() - t0, 4)
            log_event(
                logger,
                logging.ERROR,
                f"Unhandled exception on {request.method} {request.url.path}",
                event="http_error",
                duration_seconds=duration,
                exc_info=True,
            )
            raise
        duration = round(time.perf_counter() - t0, 4)
        lvl = logging.WARNING if response.status_code >= 400 else logging.DEBUG
        if request.url.path != "/health":
            log_event(
                logger,
                lvl,
                f"{request.method} {request.url.path} -> {response.status_code}",
                event="http_request",
                duration_seconds=duration,
                details={"status_code": response.status_code},
            )
        response.headers["X-Correlation-ID"] = corr_id
        return response


# Existing API routes (backward-compatible)
app.include_router(existing_router)
app.include_router(planning_router)

# Modular SDLC stage, workflow, execution, and centralized log APIs
app.include_router(stage_router)
app.include_router(workflow_router)
app.include_router(execution_router)
app.include_router(logs_router)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/details")
def health_details():
    active_count = 0
    try:
        runs = get_execution_journal().list_runs(limit=50)
        active_count = sum(
            1
            for r in runs
            if r.status in {ExecutionRunStatus.QUEUED, ExecutionRunStatus.RUNNING, ExecutionRunStatus.RETRYING}
        )
    except Exception:  # noqa: BLE001
        active_count = 0
    return {
        "status": "ok",
        "service": "backend",
        "pid": os.getpid(),
        "active_executions": active_count,
    }
