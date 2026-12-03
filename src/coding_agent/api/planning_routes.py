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
    create_issue_from_requirement,
    fetch_issue_as_requirement,
    is_jira_configured,
    issue_browse_url,
    list_open_issues,
    validate_issue_key,
)
from coding_agent.schemas.planning import (
    ExecutionMetrics,
    JiraTicketRef,
    PlanningResult,
    RequirementInput,
)

router = APIRouter(prefix="/planning", tags=["Planning"])


def _run_planning(
    requirement: RequirementInput,
    *,
    jira_ticket: JiraTicketRef | None = None,
) -> PlanningResult:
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
        jira_ticket=jira_ticket,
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
    should_create = (
        requirement.create_jira_ticket
        if requirement.create_jira_ticket is not None
        else is_jira_configured()
    )
    jira_ticket: JiraTicketRef | None = None
    effective_requirement = requirement

    if should_create:
        try:
            jira_ticket = create_issue_from_requirement(
                requirement,
                project_key=requirement.jira_project_key,
                issue_type=requirement.jira_issue_type,
            )
        except (ValueError, JiraClientError) as exc:
            raise _handle_jira_error(exc) from exc

        if not requirement.title.strip().upper().startswith(f"{jira_ticket.key}:"):
            effective_requirement = requirement.model_copy(
                update={"title": f"{jira_ticket.key}: {requirement.title.strip()}"}
            )

    return _run_planning(effective_requirement, jira_ticket=jira_ticket)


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
        clean_key = validate_issue_key(issue_key)
        requirement = fetch_issue_as_requirement(clean_key)
    except (ValueError, JiraClientError) as exc:
        raise _handle_jira_error(exc) from exc

    jira_ticket: JiraTicketRef | None = None
    if is_jira_configured():
        jira_ticket = JiraTicketRef(
            key=clean_key,
            url=issue_browse_url(clean_key),
            created=False,
        )

    return _run_planning(requirement, jira_ticket=jira_ticket)
