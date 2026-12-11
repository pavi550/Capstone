from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from coding_agent.agents.effort_estimator import estimate_manual_effort_with_llm
from coding_agent.core.errors import GovernanceViolationError, WorkspaceIsolationError
from coding_agent.core.execution_journal import get_execution_journal
from coding_agent.graph.execution_orchestrator import get_execution_orchestrator
from coding_agent.integrations.jira_client import (
    JiraClientError,
    is_jira_configured,
    issue_browse_url,
    list_open_issues,
)
from coding_agent.schemas.execution import (
    CIRemediationRequest,
    ExecutionAuthorizeRequest,
    ExecutionCancelAndRestartRequest,
    ExecutionCancelAndRestartResponse,
    ExecutionCancelRequest,
    ExecutionEventRecord,
    ExecutionRecoverySummary,
    ExecutionResumeRequest,
    ExecutionRunRecord,
    ExecutionRunStatus,
    ExecutionStartRequest,
    HumanPRReviewRequest,
    JiraOverviewResponse,
    JiraOverviewRow,
    ManualEffortEstimateRequest,
    RunFullRegressionRequest,
)

router = APIRouter(prefix="/executions", tags=["Enterprise SDLC Execution"])


class ExecutionStartResponse(BaseModel):
    run_id: str
    created_new: bool
    run: ExecutionRunRecord


def _elapsed_seconds(started_at: str | None, completed_at: str | None) -> float | None:
    if not started_at:
        return None
    try:
        start_dt = datetime.fromisoformat(started_at)
        end_dt = (
            datetime.fromisoformat(completed_at)
            if completed_at
            else datetime.now(UTC)
        )
        return round(max((end_dt - start_dt).total_seconds(), 0.0), 2)
    except ValueError:
        return None


@router.post("/start", response_model=ExecutionStartResponse)
def start_enterprise_execution(request: ExecutionStartRequest):
    """GO button trigger: validates approved plan, deduplicates clicks, and starts automated SDLC execution."""
    orchestrator = get_execution_orchestrator()
    try:
        run, created_new = orchestrator.start_execution(request)
        return ExecutionStartResponse(run_id=run.run_id, created_new=created_new, run=run)
    except (GovernanceViolationError, WorkspaceIsolationError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to start execution: {exc}") from exc


@router.get("/jira-overview", response_model=JiraOverviewResponse)
def get_jira_overview(include_live_jira: bool = False, jql: str | None = None, limit: int = 100):
    """Aggregate retrieved Jira issues with their persisted SQLite SDLC execution status.

    Preserves Jira's actual issue status separately from the internal SDLC execution status
    and never mutates Jira.
    """
    journal = get_execution_journal()
    runs = journal.list_runs(limit=limit)

    runs_by_jira: dict[str, list[ExecutionRunRecord]] = {}
    for run in runs:
        key = run.jira_issue_key.strip().upper()
        runs_by_jira.setdefault(key, []).append(run)

    jira_issues_by_key: dict[str, dict[str, str | None]] = {}
    jira_connected = False
    jira_warning: str | None = None

    if include_live_jira and is_jira_configured():
        try:
            for item in list_open_issues(jql=jql):
                key = item.key.strip().upper()
                jira_issues_by_key[key] = {
                    "summary": item.summary,
                    "status": item.status or "Unknown",
                    "url": issue_browse_url(key),
                }
            jira_connected = True
        except (ValueError, JiraClientError) as exc:
            jira_warning = f"Live Jira fetch unavailable ({exc}); showing persisted SQLite executions."
    elif include_live_jira:
        jira_warning = "Jira credentials not configured; showing persisted SQLite executions."

    all_keys = sorted(set(jira_issues_by_key.keys()) | set(runs_by_jira.keys()))
    rows: list[JiraOverviewRow] = []

    running_count = completed_count = failed_count = blocked_count = approval_pending_count = 0

    for key in all_keys:
        jira_info = jira_issues_by_key.get(key)
        jira_runs = runs_by_jira.get(key, [])
        latest = jira_runs[0] if jira_runs else None

        if latest is not None:
            st = latest.status
            if st in {ExecutionRunStatus.QUEUED, ExecutionRunStatus.RUNNING, ExecutionRunStatus.RETRYING}:
                running_count += 1
            elif st == ExecutionRunStatus.COMPLETED:
                completed_count += 1
            elif st in {ExecutionRunStatus.FAILED, ExecutionRunStatus.REJECTED}:
                failed_count += 1
            elif st in {ExecutionRunStatus.BLOCKED, ExecutionRunStatus.INTERRUPTED}:
                blocked_count += 1
            elif st in {
                ExecutionRunStatus.AWAITING_HUMAN_APPROVAL,
                ExecutionRunStatus.AWAITING_AUTHORIZATION,
            }:
                approval_pending_count += 1

            phase_label = next(
                (s.label for s in latest.stages if s.stage == latest.current_stage),
                latest.current_stage.value,
            )
            failure_reason = latest.failure_reason or (
                "; ".join(latest.blocking_reasons) if latest.blocking_reasons else ""
            )
            rows.append(
                JiraOverviewRow(
                    jira_issue_key=key,
                    jira_summary=(
                        (jira_info["summary"] if jira_info and jira_info.get("summary") else None)
                        or latest.requirement.title
                    ),
                    jira_status=(
                        (jira_info["status"] if jira_info and jira_info.get("status") else None)
                        or latest.jira_actual_status
                        or "Unknown"
                    ),
                    jira_url=(
                        (jira_info["url"] if jira_info and jira_info.get("url") else None)
                        or latest.jira_issue_url
                    ),
                    sdlc_status=latest.status.value,
                    current_phase=phase_label,
                    run_id=latest.run_id,
                    historical_run_count=len(jira_runs),
                    progress_percent=latest.progress.progress_percent,
                    target_repository=latest.target_repo.local_path,
                    feature_branch=(
                        latest.branch_workspace.feature_branch if latest.branch_workspace else "-"
                    ),
                    pr_number=latest.pull_request.pr_number if latest.pull_request else None,
                    pr_url=latest.pull_request.pr_url if latest.pull_request else None,
                    ci_status=latest.ci_record.status if latest.ci_record else "not_started",
                    started_at=latest.created_at,
                    updated_at=latest.updated_at,
                    elapsed_seconds=_elapsed_seconds(latest.created_at, latest.completed_at),
                    failure_or_blocking_reason=failure_reason,
                )
            )
        elif jira_info is not None:
            rows.append(
                JiraOverviewRow(
                    jira_issue_key=key,
                    jira_summary=str(jira_info.get("summary") or key),
                    jira_status=str(jira_info.get("status") or "Unknown"),
                    jira_url=jira_info.get("url"),
                    sdlc_status="not_started",
                    current_phase="Not Started",
                    run_id=None,
                    historical_run_count=0,
                    progress_percent=0.0,
                )
            )

    return JiraOverviewResponse(
        total_issues=len(rows),
        total_executions=len(runs),
        running_count=running_count,
        completed_count=completed_count,
        failed_count=failed_count,
        blocked_count=blocked_count,
        approval_pending_count=approval_pending_count,
        jira_connected=jira_connected,
        jira_warning=jira_warning,
        rows=rows,
    )


@router.get("/by-jira/{jira_issue_key}", response_model=list[ExecutionRunRecord])
def list_executions_by_jira(jira_issue_key: str, limit: int = 25):
    return get_execution_journal().list_runs_by_jira(jira_issue_key, limit=limit)


@router.get("", response_model=list[ExecutionRunRecord])
def list_executions(limit: int = 25):
    return get_execution_journal().list_runs(limit=limit)


@router.get("/{run_id}", response_model=ExecutionRunRecord)
def get_execution(run_id: str):
    run = get_execution_journal().get_run(run_id, include_events=True)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Execution run '{run_id}' not found.")
    return run


@router.get("/{run_id}/events", response_model=list[ExecutionEventRecord])
def get_execution_events(run_id: str):
    journal = get_execution_journal()
    if journal.get_run(run_id, include_events=False) is None:
        raise HTTPException(status_code=404, detail=f"Execution run '{run_id}' not found.")
    return journal.get_events(run_id)


@router.post("/{run_id}/refresh-ci", response_model=ExecutionRunRecord)
def refresh_execution_ci(run_id: str):
    try:
        return get_execution_orchestrator().refresh_ci_status(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{run_id}/ci-remediation", response_model=ExecutionRunRecord)
def run_ci_remediation_action(run_id: str, request: CIRemediationRequest):
    """Interactive CI remediation endpoint supporting analyse, fix, retry_ci, and cancel."""
    orchestrator = get_execution_orchestrator()
    try:
        return orchestrator.trigger_ci_remediation(run_id, request)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GovernanceViolationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{run_id}/authorize-publish", response_model=ExecutionRunRecord)
def authorize_publication(run_id: str, request: ExecutionAuthorizeRequest):
    orchestrator = get_execution_orchestrator()
    try:
        return orchestrator.authorize_and_resume_publication(run_id, request, async_execution=True)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GovernanceViolationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{run_id}/human-review", response_model=ExecutionRunRecord)
def submit_human_review(run_id: str, request: HumanPRReviewRequest):
    orchestrator = get_execution_orchestrator()
    try:
        return orchestrator.submit_human_pr_review(run_id, request, async_execution=False)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GovernanceViolationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/{run_id}/recovery-summary", response_model=ExecutionRecoverySummary)
def get_execution_recovery_summary(run_id: str):
    """Return persisted phase status, testing configuration, and branch ownership summary for recovery UI."""
    try:
        return get_execution_orchestrator().get_recovery_summary(run_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{run_id}/resume", response_model=ExecutionRunRecord)
def resume_execution(run_id: str, request: ExecutionResumeRequest | None = None):
    """Resume an existing execution using the same execution ID from its earliest incomplete mandatory phase."""
    orchestrator = get_execution_orchestrator()
    try:
        return orchestrator.resume_execution(run_id, request or ExecutionResumeRequest())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GovernanceViolationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{run_id}/cancel-and-start-fresh", response_model=ExecutionCancelAndRestartResponse)
def cancel_and_start_fresh_execution(
    run_id: str,
    request: ExecutionCancelAndRestartRequest | None = None,
):
    """Cancel an existing execution, release branch ownership safely, and automatically start a fresh execution."""
    orchestrator = get_execution_orchestrator()
    try:
        return orchestrator.cancel_and_start_fresh(run_id, request or ExecutionCancelAndRestartRequest())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GovernanceViolationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorkspaceIsolationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{run_id}/run-full-regression", response_model=ExecutionRunRecord)
def run_full_regression_for_execution(
    run_id: str,
    request: RunFullRegressionRequest | None = None,
):
    """Optional on-demand FULL regression run using the existing Testing Agent and execution workspace."""
    orchestrator = get_execution_orchestrator()
    try:
        return orchestrator.run_full_regression(run_id, request or RunFullRegressionRequest())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (GovernanceViolationError, WorkspaceIsolationError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{run_id}/cancel", response_model=ExecutionRunRecord)
def cancel_execution(run_id: str, request: ExecutionCancelRequest | None = None):
    """Cancel an execution, stop active workers, persist CANCELLED, and release branch ownership."""
    req = request or ExecutionCancelRequest()
    try:
        record, _ = get_execution_orchestrator().cancel_execution(
            run_id,
            reason=req.reason,
            operator=req.operator,
            wait_timeout_seconds=req.wait_timeout_seconds,
        )
        return record
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GovernanceViolationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{run_id}/estimate-manual-effort", response_model=ExecutionRunRecord)
def estimate_manual_effort_for_execution(
    run_id: str,
    request: ManualEffortEstimateRequest | None = None,
):
    """Use the configured LLM to estimate manual human SDLC effort for a persisted execution run."""
    req = request or ManualEffortEstimateRequest()
    journal = get_execution_journal()
    run = journal.get_run(run_id, include_events=True)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Execution run '{run_id}' not found.")

    if run.manual_effort_estimate is not None and not req.force:
        return run

    try:
        estimate = estimate_manual_effort_with_llm(run)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"LLM manual effort estimation failed for '{run_id}': {exc}",
        ) from exc

    run.manual_effort_estimate = estimate
    journal.save_run(run)
    return run


@router.post("/recover")
def recover_abandoned_executions():
    recovered = get_execution_journal().recover_abandoned_runs()
    return {"recovered_count": len(recovered), "recovered": recovered}
