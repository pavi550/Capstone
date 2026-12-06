from fastapi import APIRouter, HTTPException

from coding_agent.core.enums import StageId
from coding_agent.core.errors import (
    GovernanceViolationError,
    SDLCFrameworkError,
    StageNotFoundError,
    StageValidationError,
    WorkspaceIsolationError,
)
from coding_agent.graph.sdlc_workflow import (
    get_workflow_snapshot,
    invalidate_downstream_for_retry,
    run_sdlc_workflow,
)
from coding_agent.schemas.workflow import WorkflowRunRequest, WorkflowRunResult

router = APIRouter(prefix="/workflows", tags=["SDLC Workflows"])


@router.post("/run", response_model=WorkflowRunResult)
def start_sdlc_workflow(request: WorkflowRunRequest):
    try:
        return run_sdlc_workflow(request)
    except StageNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (StageValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (WorkspaceIsolationError, GovernanceViolationError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SDLCFrameworkError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/{run_id}")
def inspect_workflow_run(run_id: str):
    snapshot = get_workflow_snapshot(run_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"Workflow run '{run_id}' not found.")
    return snapshot


@router.post("/{run_id}/retry/{stage_id}")
def retry_workflow_stage(run_id: str, stage_id: StageId):
    try:
        return invalidate_downstream_for_retry(run_id, stage_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
