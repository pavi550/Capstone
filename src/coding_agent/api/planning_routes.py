import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from langgraph.types import Command
from pydantic import BaseModel

from coding_agent.core.logging_config import log_audit_event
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
from coding_agent.knowledge.context_service import (
    RepositoryContextBundle,
    build_repository_context_bundle,
)
from coding_agent.schemas.planning import (
    ApprovalRequest,
    ExecutionMetrics,
    JiraTicketRef,
    PlanningResult,
    RequirementInput,
)

router = APIRouter(prefix="/planning", tags=["Planning"])


def _serialize_repo_context(raw) -> dict | None:
    if raw is None:
        return None
    if isinstance(raw, BaseModel):
        return raw.model_dump(mode="json")
    if isinstance(raw, dict):
        return raw
    return None


def _run_planning(
    requirement: RequirementInput,
    *,
    jira_ticket: JiraTicketRef | None = None,
    refresh_github: bool = False,
) -> PlanningResult:
    start = time.perf_counter()
    thread_id = str(uuid4())
    config = {"configurable": {"thread_id": thread_id}}
    try:
        result = planning_graph.invoke(
            {
                "requirement": requirement,
                "jira_ticket": jira_ticket,
                "refresh_github": refresh_github,
            },
            config=config,
        )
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
        repository_context_seconds=node_metrics.get("repository_context_seconds", 0.0),
        task_breakdown_seconds=node_metrics.get("task_breakdown_seconds", 0.0),
        implementation_planning_seconds=node_metrics.get("implementation_planning_seconds", 0.0),
    )

    return PlanningResult(
        requirement=result["requirement"],
        jira_ticket=jira_ticket,
        repository_context=_serialize_repo_context(result.get("repository_context")),
        analysis=result["analysis"],
        breakdown=result["breakdown"],
        plan=result["plan"],
        execution_metrics=metrics,
        thread_id=thread_id,
        approval=result["approval"],
    )


def _handle_jira_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, JiraConfigurationError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, JiraNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=502, detail=str(exc))


@router.get("/repository-context", response_model=RepositoryContextBundle)
def get_repository_context(
    refresh_kb: bool = False,
    refresh_github: bool = False,
    target_repo_path: str | None = None,
):
    return build_repository_context_bundle(
        target_repo_path=target_repo_path,
        force_refresh_kb=refresh_kb,
        refresh_github=refresh_github,
    )


@router.post("/from-text", response_model=PlanningResult)
def generate_plan(
    requirement: RequirementInput,
    refresh_github: bool = False,
):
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

    return _run_planning(
        effective_requirement,
        jira_ticket=jira_ticket,
        refresh_github=refresh_github,
    )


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
def generate_plan_from_jira(
    issue_key: str,
    refresh_github: bool = False,
):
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

    return _run_planning(
        requirement,
        jira_ticket=jira_ticket,
        refresh_github=refresh_github,
    )


@router.post(
    "/{thread_id}/approval",
    response_model=PlanningResult,
)
def submit_plan_approval(
    thread_id: str,
    approval: ApprovalRequest,
):
    config = {
        "configurable": {
            "thread_id": thread_id,
        }
    }

    # Retrieve existing checkpoint
    snapshot = planning_graph.get_state(config)

    if not snapshot.values:
        raise HTTPException(
            status_code=404,
            detail="Planning workflow not found.",
        )

    current_approval = snapshot.values.get("approval")

    # Validate current workflow status
    if (
        current_approval is None
        or current_approval.status != "pending"
        or "human_approval" not in snapshot.next
    ):
        raise HTTPException(
            status_code=409,
            detail="Workflow is not awaiting human approval.",
        )

    # Resume the interrupted workflow
    try:
        result = planning_graph.invoke(
            Command(resume=approval.model_dump(mode="json")),
            config=config,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail="Failed to resume planning workflow.",
        ) from exc

    # Retrieve existing execution metrics
    jira_ref = result.get("jira_ticket")
    jira_key = jira_ref.key if hasattr(jira_ref, "key") else (jira_ref.get("key") if isinstance(jira_ref, dict) else None)
    decided_approval = result.get("approval")
    log_audit_event(
        f"plan_approval_{approval.decision}",
        f"HITL 1 Plan Approval decision='{approval.decision}' by '{approval.reviewer or 'anonymous'}' (thread={thread_id}).",
        jira_issue_key=jira_key,
        thread_id=thread_id,
        details={
            "gate": "HITL_1_PLAN_APPROVAL",
            "decision": approval.decision,
            "reviewer": approval.reviewer or "self_reported",
            "status": getattr(decided_approval, "status", None),
            "comments": approval.feedback,
        },
    )
    node_metrics = result.get("execution_metrics", {})
    analysis_seconds = node_metrics.get("requirement_analysis_seconds", 0.0)
    repo_seconds = node_metrics.get("repository_context_seconds", 0.0)
    breakdown_seconds = node_metrics.get("task_breakdown_seconds", 0.0)
    planning_seconds = node_metrics.get("implementation_planning_seconds", 0.0)

    metrics = ExecutionMetrics(
        total_execution_seconds=node_metrics.get(
            "total_execution_seconds",
            round(analysis_seconds + repo_seconds + breakdown_seconds + planning_seconds, 3),
        ),
        requirement_analysis_seconds=analysis_seconds,
        repository_context_seconds=repo_seconds,
        task_breakdown_seconds=breakdown_seconds,
        implementation_planning_seconds=planning_seconds,
    )

    return PlanningResult(
        requirement=result["requirement"],
        jira_ticket=result.get("jira_ticket"),
        repository_context=_serialize_repo_context(result.get("repository_context")),
        analysis=result["analysis"],
        breakdown=result["breakdown"],
        plan=result["plan"],
        execution_metrics=metrics,
        thread_id=thread_id,
        approval=result["approval"],
    )
