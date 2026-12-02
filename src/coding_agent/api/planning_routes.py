import time

from fastapi import APIRouter, HTTPException, Query

from coding_agent.graph.planning_workflow import (
    planning_graph,
)
from coding_agent.integrations.jira_client import (
    JiraClientError,
    JiraConfigurationError,
    JiraIssueSummary,
    JiraNotFoundError,
    fetch_issue_as_requirement,
    list_open_issues,
)
from coding_agent.schemas.planning import (
    ExecutionMetrics,
    PlanningResult,
    RequirementInput,
)

router = APIRouter(prefix="/planning", tags=["Planning"])


def _run_planning(requirement: RequirementInput) -> PlanningResult:
    start = time.perf_counter()
    try:
        result = planning_graph.invoke({"requirement": requirement})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        status = 429 if "429" in str(exc) or "rate limit" in str(exc).lower() else 502
        raise HTTPException(
            status_code=status,
            detail=f"LLM planning failed ({type(exc).__name__}): {exc}",
        ) from exc
    total_duration = time.perf_counter() - start
    node_metrics = result.get("execution_metrics", {})

    metrics = ExecutionMetrics(
        total_execution_seconds=round(total_duration, 3),
        requirement_analysis_seconds=node_metrics.get("requirement_analysis_seconds", 0.0),
        task_breakdown_seconds=node_metrics.get("task_breakdown_seconds", 0.0),
        implementation_planning_seconds=node_metrics.get("implementation_planning_seconds", 0.0),
    )

    return PlanningResult(
        requirement=result["requirement"],
        analysis=result["analysis"],
        breakdown=result["breakdown"],
        plan=result["plan"],
        execution_metrics=metrics,
    )


def _handle_jira_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, JiraConfigurationError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, JiraNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=502, detail=str(exc))


@router.post("/from-text", response_model=PlanningResult)
def generate_plan(requirement: RequirementInput):
    return _run_planning(requirement)


@router.get("/jira/issues", response_model=list[JiraIssueSummary])
def get_jira_issues(
    jql: str | None = Query(default=None, description="Optional JQL override"),
):
    try:
        return list_open_issues(jql=jql)
    except (ValueError, JiraClientError) as exc:
        raise _handle_jira_error(exc) from exc


@router.get("/jira/issues/{issue_key}", response_model=RequirementInput)
def get_jira_issue_requirement(issue_key: str):
    try:
        return fetch_issue_as_requirement(issue_key)
    except (ValueError, JiraClientError) as exc:
        raise _handle_jira_error(exc) from exc


@router.post("/from-jira/{issue_key}", response_model=PlanningResult)
def generate_plan_from_jira(issue_key: str):
    try:
        requirement = fetch_issue_as_requirement(issue_key)
    except (ValueError, JiraClientError) as exc:
        raise _handle_jira_error(exc) from exc
    return _run_planning(requirement)
