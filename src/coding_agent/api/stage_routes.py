from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.enums import ExecutionMode, StageId
from coding_agent.core.errors import (
    ArtifactError,
    ArtifactPathError,
    GovernanceViolationError,
    StageExecutionError,
    StageNotFoundError,
    StageValidationError,
    WorkspaceIsolationError,
)
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.stages.registry import get_default_registry

router = APIRouter(prefix="/stages", tags=["SDLC Stages"])


class StageExecuteRequest(BaseModel):
    stage_input: dict[str, Any]
    execution_mode: ExecutionMode = ExecutionMode.MOCK
    variant: str = "default"
    run_id: str | None = None
    jira_issue_key: str | None = None
    target_repository: str = "repos/spring-petclinic"
    baseline_commit: str = "unknown"
    metadata: dict[str, str] = Field(default_factory=dict)


@router.get("")
def list_stages():
    registry = get_default_registry()
    return [meta.model_dump(mode="json") for meta in registry.list_metadata()]


@router.get("/artifacts/{run_id}")
def list_run_artifacts(run_id: str):
    manager = ArtifactManager()
    try:
        return [ref.model_dump(mode="json") for ref in manager.list_artifacts(run_id)]
    except ArtifactPathError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ArtifactError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/artifacts/{run_id}/{artifact_id:path}")
def read_run_artifact(run_id: str, artifact_id: str):
    manager = ArtifactManager()
    try:
        ref = manager.get_artifact_reference(run_id, artifact_id)
        if ref.artifact_type.endswith(".json"):
            content: Any = manager.read_json(ref)
        else:
            content = manager.read_artifact_bytes(ref).decode("utf-8", errors="replace")
        return {"reference": ref.model_dump(mode="json"), "content": content}
    except ArtifactPathError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ArtifactError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{stage_id}")
def get_stage_details(
    stage_id: StageId,
    variant: str = "default",
    mode: ExecutionMode = ExecutionMode.MOCK,
):
    registry = get_default_registry()
    try:
        reg = registry.get_registration(stage_id, variant=variant)
        stage = reg.resolve(mode)
    except StageNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "metadata": reg.metadata().model_dump(mode="json"),
        "variants": registry.list_variants(stage_id),
        "readiness": stage.readiness_check().model_dump(mode="json"),
    }


@router.get("/{stage_id}/schema")
def get_stage_schema(
    stage_id: StageId,
    variant: str = "default",
):
    registry = get_default_registry()
    try:
        reg = registry.get_registration(stage_id, variant=variant)
    except StageNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "stage_id": stage_id.value,
        "variant": variant,
        "output_schema_version": reg.output_schema_version,
        "input_schema": reg.input_model.model_json_schema(),
        "output_schema": reg.output_model.model_json_schema(),
    }


@router.post("/{stage_id}/execute")
def execute_stage(stage_id: StageId, request: StageExecuteRequest):
    registry = get_default_registry()
    try:
        stage = registry.get_stage(
            stage_id,
            mode=request.execution_mode,
            variant=request.variant,
        )
        ctx_kwargs: dict[str, Any] = {
            "jira_issue_key": request.jira_issue_key,
            "target_repository": request.target_repository,
            "repository_baseline_commit": request.baseline_commit,
            "execution_mode": request.execution_mode,
            "metadata": request.metadata,
        }
        if request.run_id:
            ctx_kwargs["run_id"] = request.run_id
        context = ExecutionContext(**ctx_kwargs)
        result = stage.execute(request.stage_input, context)
        return result.model_dump(mode="json")
    except StageNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (StageValidationError, ValueError, ArtifactPathError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (WorkspaceIsolationError, GovernanceViolationError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except StageExecutionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
