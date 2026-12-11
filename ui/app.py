import csv
import html
import io
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from typing import Any

import requests
import streamlit as st

from coding_agent.config import REPO_ROOT, settings

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coding_agent.core.artifact_manager import ArtifactManager
from coding_agent.core.dashboard_registry import (
    EIGHT_STAGE_REGISTRY,
    STAGE_BY_ID,
    STAGE_STATUS_META,
    StageStatusLabel,
    compute_eight_stage_statuses,
    compute_overall_dashboard_progress,
    evaluate_dod_checklist,
    resolve_default_active_stage,
)
from coding_agent.core.enums import ExecutionMode, StageId
from coding_agent.core.errors import SDLCFrameworkError
from coding_agent.core.execution_context import ExecutionContext
from coding_agent.core.logging_config import (
    configure_logging,
    get_logger,
    list_log_sources,
    query_log_entries,
    redact_secrets,
)
from coding_agent.core.quality_charts import (
    ILLUSTRATIVE_BULLET_THRESHOLDS,
    ILLUSTRATIVE_DEFECT_FINDINGS,
    ILLUSTRATIVE_EFFORT_HOURS,
    ILLUSTRATIVE_KPIS,
    ILLUSTRATIVE_RADAR_SCORES,
    build_bullet_threshold_option,
    build_defect_donut_option,
    build_effort_stacked_bar_option,
    build_grouped_benchmark_bar_option,
    build_iteration_trend_line_option,
    build_radar_chart_option,
    build_reav_heatmap_option,
    build_reav_waterfall_option,
    extract_live_bullet_thresholds,
    extract_live_defect_findings,
    extract_live_kpis,
)
from coding_agent.core.ui_status import (
    evaluate_final_approval_prerequisites,
    format_cost_or_unavailable,
    format_duration_or_unavailable,
    format_int_or_unavailable,
    render_status_pill_html,
)
from coding_agent.graph.sdlc_workflow import run_sdlc_workflow
from coding_agent.schemas.execution import TERMINAL_RUN_STATUSES, compute_plan_digest
from coding_agent.schemas.planning import RequirementInput
from coding_agent.schemas.workflow import WorkflowRunRequest
from coding_agent.stages.registry import get_default_registry
from ui.components import (
    CAPSTONE_RESEARCH_TITLE,
    build_test_results_chart_option,
    count_diff_line_changes,
    load_control_centre_css,
    render_agent_activity_timeline,
    render_connection_card,
    render_control_centre_header,
    render_control_centre_home,
    render_correction_pipeline_stepper,
    render_eight_stage_ribbon,
    render_empty_state,
    render_enhanced_git_diff_viewer,
    render_error_panel,
    render_executive_summary_strip,
    render_metrics_comparison_dashboard,
    render_searchable_test_results_table,
    render_styled_table,
    status_pill_html,
)
from ui.components.stage_ribbon import render_stage_header_bar

# --------------------------------------------------
# Configuration & Frontend Logging Initialization
# --------------------------------------------------

configure_logging(service_name="frontend")
ui_logger = get_logger("coding_agent.frontend")

API_BASE_URL = os.getenv(
    "PLANNING_API_BASE_URL",
    "http://127.0.0.1:8000",
).rstrip("/")
API_URL = os.getenv(
    "PLANNING_API_URL",
    f"{API_BASE_URL}/planning/from-text",
)

# Strictly allowlisted fixture catalog for Independent Stage Development Workbench
WORKBENCH_STAGE_FIXTURES: dict[str, list[tuple[str, str]]] = {
    StageId.PLANNING.value: [
        ("CP-3 Owner Pagination (Planning Input)", "fixtures/planning/input.json"),
    ],
    StageId.REPOSITORY_CONTEXT.value: [
        ("CP-3 PetClinic Repository Context Input", "fixtures/repository_context/input.json"),
    ],
    StageId.PLAN_VALIDATION.value: [
        ("CP-3 Plan Validation Input", "fixtures/planning/plan_validation_input.json"),
    ],
    StageId.IMPLEMENTATION.value: [
        ("CP-3 Implementation Input", "fixtures/implementation/input.json"),
    ],
    StageId.TESTING.value: [
        ("CP-3 Testing Input", "fixtures/testing/input.json"),
    ],
    StageId.QUALITY.value: [
        ("CP-3 Quality & Security Input", "fixtures/quality/input.json"),
    ],
    StageId.CODE_REVIEW.value: [
        ("CP-3 Ensemble Code Review Input", "fixtures/review/input.json"),
    ],
    StageId.SCORING.value: [
        ("CP-3 Scoring & Benchmarking Input", "fixtures/scoring/input.json"),
    ],
    StageId.FINAL_APPROVAL.value: [
        ("CP-3 Final Approval Input", "fixtures/scoring/final_approval_input.json"),
    ],
    StageId.DELIVERY.value: [
        ("CP-3 Delivery Input (Dry-Run)", "fixtures/scoring/delivery_input.json"),
    ],
    "end_to_end_workflow": [
        ("CP-3 End-to-End Requirement Fixture", "fixtures/requirements/cp3_requirement.json"),
    ],
}

WORKBENCH_STAGE_LABELS: dict[str, str] = {
    StageId.PLANNING.value: "Planning",
    StageId.REPOSITORY_CONTEXT.value: "Repository Context",
    StageId.PLAN_VALIDATION.value: "Plan Validation",
    StageId.IMPLEMENTATION.value: "Code Implementation",
    StageId.TESTING.value: "Testing",
    StageId.QUALITY.value: "Quality and Security",
    StageId.CODE_REVIEW.value: "Ensemble Code Review",
    StageId.SCORING.value: "Scoring",
    StageId.FINAL_APPROVAL.value: "Final Approval",
    StageId.DELIVERY.value: "Delivery",
    "end_to_end_workflow": "End-to-End Workflow",
}

st.set_page_config(
    page_title="Agentic SDLC Control Centre",
    page_icon=":material/hub:",
    layout="wide",
    initial_sidebar_state="expanded",
)
load_control_centre_css()


# --------------------------------------------------
# Session State Initialization (Preserved Across Navigation)
# --------------------------------------------------

_SESSION_DEFAULTS: dict[str, Any] = {
    "planning_result": None,
    "ui_duration": 0.0,
    "execution_history": [],
    "jira_issues": [],
    "jira_preview": None,
    "repo_context_snapshot": None,
    "active_execution_run": None,
    "active_execution_id": None,
    "saved_execution_runs": [],
    "launched_plan_digests": {},
    "jira_overview_data": None,
    "selected_jira_history": [],
    "active_stage": None,
    "stage_user_selected": False,
    "dashboard_execution_mode": "Integrated SDLC Workflow",
    "workbench_result": None,
    "workbench_run_ids": [],
    "backend_health": None,
    "show_activity_drawer": False,
    "show_history_drawer": False,
    "inspected_execution_run": None,
    "live_refresh_seconds": 5,
    "show_environment_editor": False,
    "task_effort_estimates": None,
}
for _key, _default in _SESSION_DEFAULTS.items():
    if _key not in st.session_state:
        st.session_state[_key] = _default

# Apply queued cross-widget state transitions BEFORE widgets instantiate (avoids StreamlitAPIException)
if st.session_state.get("_pending_mode_switch"):
    st.session_state["dashboard_execution_mode"] = st.session_state.pop("_pending_mode_switch")
if "_pending_show_history_drawer" in st.session_state:
    st.session_state["show_history_drawer"] = bool(st.session_state.pop("_pending_show_history_drawer"))
if st.session_state.get("_pending_stage"):
    _p_stage, _p_user_sel = st.session_state.pop("_pending_stage")
    st.session_state["active_stage"] = _p_stage
    st.session_state["stage_user_selected"] = bool(_p_user_sel)
if st.session_state.get("_pending_log_target"):
    _log_jira, _log_rid = st.session_state.pop("_pending_log_target")
    st.session_state["log_viewer_source"] = "execution"
    if _log_jira:
        st.session_state["log_viewer_jira_key"] = str(_log_jira)
    if _log_rid:
        st.session_state["log_viewer_run_id"] = str(_log_rid)
if st.session_state.get("_pending_toast"):
    st.toast(str(st.session_state.pop("_pending_toast")), icon=":material/check_circle:")


# --------------------------------------------------
# Utility & Formatting Helpers (Zero pandas dependency)
# --------------------------------------------------


def extract_error_detail(exc: requests.RequestException) -> str:
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            body = response.json()
            if isinstance(body, dict) and body.get("detail"):
                return str(body["detail"])
        except ValueError:
            pass
    return str(exc)


def approval_error_message(exc: requests.RequestException) -> str:
    response = getattr(exc, "response", None)
    if response is None:
        return (
            "Could not reach FastAPI. Check that the backend is running, "
            "then retry the approval."
        )

    status_code = response.status_code
    if status_code == 404:
        return (
            "This plan's approval checkpoint was not found or has expired, "
            "possibly because FastAPI restarted. Generate a new implementation plan."
        )
    if status_code == 409:
        return (
            "This plan is no longer awaiting approval. A decision may already "
            "have been recorded; do not submit another decision."
        )
    if status_code == 422:
        return (
            "FastAPI rejected the approval request. Check the reviewer name, "
            "decision, and revision feedback."
        )
    if status_code == 502:
        return (
            "FastAPI could not resume the planning workflow. Check backend logs "
            "and confirm the approval status before retrying."
        )

    detail = extract_error_detail(exc)
    return f"Approval request failed (HTTP {status_code}): {detail}"


def parse_approval_response(response: requests.Response, thread_id: str) -> dict:
    try:
        body = response.json()
    except ValueError as exc:
        raise ValueError("FastAPI returned invalid JSON for the approval response.") from exc

    if not isinstance(body, dict):
        raise TypeError("FastAPI returned an invalid approval response.")
    if body.get("thread_id") != thread_id:
        raise ValueError("FastAPI returned a mismatched planning thread ID.")

    approval = body.get("approval")
    valid_statuses = {
        "pending",
        "approved",
        "rejected",
        "revision_requested",
        "not_requested",
    }
    if not isinstance(approval, dict) or approval.get("status") not in valid_statuses:
        raise ValueError("FastAPI returned an invalid approval status.")
    return approval


def record_planning_result(result: dict, ui_duration: float, fallback_title: str) -> None:
    st.session_state.planning_result = result
    st.session_state.ui_duration = ui_duration

    metrics = result.get("execution_metrics", {})
    req_title = result.get("requirement", {}).get("title") or fallback_title
    jira_ticket = result.get("jira_ticket") or {}

    st.session_state.execution_history.append(
        {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "jira_ticket": jira_ticket.get("key") or "-",
            "jira_url": jira_ticket.get("url") or "",
            "requirement": req_title,
            "configured_provider": settings.llm_provider,
            "configured_model": settings.llm_model,
            "total_seconds": metrics.get("total_execution_seconds", 0),
            "ui_seconds": round(ui_duration, 3),
            "analysis_seconds": metrics.get("requirement_analysis_seconds", 0),
            "breakdown_seconds": metrics.get("task_breakdown_seconds", 0),
            "planning_seconds": metrics.get("implementation_planning_seconds", 0),
        }
    )


def display_list(items: list[str], empty_label: str = "No items identified.") -> None:
    if not items:
        st.caption(empty_label)
        return
    for item in items:
        st.markdown(f"- {item}")


def seconds(value: float | None) -> str:
    return f"{float(value or 0):.2f}s"


def rows_to_csv(rows: list[dict]) -> str:
    if not rows:
        return ""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def rows_to_markdown_table(rows: list[dict]) -> str:
    if not rows:
        return ""
    headers = [h for h in rows[0] if h != "jira_url"]
    header_line = "| " + " | ".join(headers) + " |"
    sep_line = "| " + " | ".join("---" for _ in headers) + " |"
    body_lines = []
    for row in rows:
        cells = []
        for h in headers:
            if h == "jira_ticket" and row.get("jira_url") and row.get("jira_ticket") != "-":
                key = str(row["jira_ticket"]).replace("|", "\\|")
                url = str(row["jira_url"]).replace("|", "\\|")
                cells.append(f"[{key}]({url})")
            else:
                cells.append(str(row.get(h, "")).replace("|", "\\|"))
        body_lines.append("| " + " | ".join(cells) + " |")
    return "\n".join([header_line, sep_line, *body_lines])


def render_stage_status_badge(status: StageStatusLabel) -> None:
    """Render an accessible native Streamlit badge (icon + text, never color alone)."""
    _, color, icon = STAGE_STATUS_META.get(status, ("#6B7280", "gray", ":material/info:"))
    st.badge(status, icon=icon, color=color)  # type: ignore[arg-type]


def _stage_status_pill_html(status: StageStatusLabel) -> str:
    hex_color, _, _ = STAGE_STATUS_META.get(status, ("#6B7280", "gray", ""))
    return (
        f'<span style="display:inline-block;padding:2px 8px;border-radius:999px;'
        f'font-size:0.75rem;font-weight:600;color:#FFFFFF;background-color:{hex_color};'
        f'white-space:nowrap;">{html.escape(status)}</span>'
    )


def _styled_html_table(headers: list[str], rows_html: list[list[str]], *, monospace: bool = False) -> str:
    return render_styled_table(headers, rows_html, monospace=monospace)


def _parse_unified_diff_by_file(unified_diff: str) -> dict[str, tuple[str, str]]:
    """Parse a unified diff into {file_path: (before_lines, after_lines)} for before/after inspection."""
    if not unified_diff.strip():
        return {}
    per_file: dict[str, tuple[list[str], list[str]]] = {}
    current_file = ""
    for line in unified_diff.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            per_file.setdefault(current_file, ([], []))
        elif line.startswith("--- a/"):
            if not current_file:
                current_file = line[6:].strip()
                per_file.setdefault(current_file, ([], []))
        elif line.startswith(("diff --git", "index ", "@@ ")):
            continue
        elif current_file:
            before_buf, after_buf = per_file[current_file]
            if line.startswith("-") and not line.startswith("---"):
                before_buf.append(line[1:])
            elif line.startswith("+") and not line.startswith("+++"):
                after_buf.append(line[1:])
            else:
                ctx_line = line.removeprefix(" ")
                before_buf.append(ctx_line)
                after_buf.append(ctx_line)
    return {
        fp: ("\n".join(b_lines), "\n".join(a_lines))
        for fp, (b_lines, a_lines) in per_file.items()
    }


def _select_stage(stage_id: str) -> None:
    """Callback for stage navigation buttons: preserves all state without backend calls."""
    st.session_state.active_stage = stage_id
    st.session_state.stage_user_selected = True


# --------------------------------------------------
# Backend API Client Helpers (Preserved Endpoints)
# --------------------------------------------------


def fetch_execution_run(run_id: str, *, silent: bool = False) -> dict | None:
    try:
        resp = requests.get(f"{API_BASE_URL}/executions/{requests.utils.quote(run_id, safe='')}", timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            st.session_state.active_execution_run = data
            st.session_state.active_execution_id = data.get("run_id") or run_id
            return data
    except requests.RequestException as exc:
        if not silent:
            st.error(f"Could not refresh execution '{run_id}': {extract_error_detail(exc)}")
    return None


def _build_planning_result_from_run(run: dict[str, Any]) -> dict[str, Any]:
    """Hydrate Stage 2 (Requirement) & Stage 3 (Plan) context cleanly from a persisted ExecutionRunRecord.

    Produces a schema-valid ``PlanningResult`` dictionary so downstream endpoints such as
    ``POST /executions/{run_id}/cancel-and-start-fresh`` validate cleanly.
    """
    raw_req = run.get("requirement") if isinstance(run.get("requirement"), dict) else {}
    req = {
        "title": str(raw_req.get("title") or run.get("jira_issue_key") or "Untitled Requirement"),
        "description": str(raw_req.get("description") or raw_req.get("title") or "Restored from persisted execution."),
        "acceptance_criteria": list(raw_req.get("acceptance_criteria") or []),
        "testing_criteria": list(raw_req.get("testing_criteria") or []),
        "create_jira_ticket": raw_req.get("create_jira_ticket"),
        "jira_project_key": raw_req.get("jira_project_key"),
        "jira_issue_type": raw_req.get("jira_issue_type"),
    }
    raw_plan = run.get("approved_plan") if isinstance(run.get("approved_plan"), dict) else {}
    plan = {
        "technical_approach": str(raw_plan.get("technical_approach") or ""),
        "architecture_changes": list(raw_plan.get("architecture_changes") or []),
        "implementation_steps": list(raw_plan.get("implementation_steps") or []),
        "testing_strategy": list(raw_plan.get("testing_strategy") or []),
        "security_considerations": list(raw_plan.get("security_considerations") or []),
        "risks": list(raw_plan.get("risks") or []),
    }
    raw_bd = run.get("task_breakdown") if isinstance(run.get("task_breakdown"), dict) else {}
    breakdown = {"tasks": list(raw_bd.get("tasks") or [])}
    raw_jt = run.get("jira_ticket") if isinstance(run.get("jira_ticket"), dict) else {}
    jira_key = str(run.get("jira_issue_key") or raw_jt.get("key") or "").strip()
    jira_ticket = (
        {
            "key": jira_key,
            "url": str(run.get("jira_issue_url") or raw_jt.get("url") or ""),
            "created": bool(raw_jt.get("created", False)),
        }
        if jira_key
        else None
    )
    return {
        "thread_id": run.get("thread_id") or f"persisted-{run.get('run_id', '')}",
        "requirement": req,
        "jira_ticket": jira_ticket,
        "analysis": {
            "summary": req["description"] or req["title"],
            "functional_requirements": list(req["acceptance_criteria"]),
            "non_functional_requirements": [],
            "testing_requirements": list(req["testing_criteria"]),
            "testing_gaps": [],
            "assumptions": [],
            "ambiguities": [],
            "clarification_questions": [],
        },
        "breakdown": breakdown,
        "plan": plan,
        "approval": {
            "status": "approved",
            "feedback": "",
            "requested_at": run.get("created_at"),
            "decided_at": run.get("created_at"),
            "revision_count": 0,
            "reviewer": (run.get("authorization") or {}).get("authorized_by") or "operator",
        },
        "execution_metrics": {
            "total_execution_seconds": 0.0,
            "requirement_analysis_seconds": 0.0,
            "repository_context_seconds": 0.0,
            "task_breakdown_seconds": 0.0,
            "implementation_planning_seconds": 0.0,
        },
    }


def _normalize_planning_result_for_api(planning_result: dict[str, Any] | None) -> dict[str, Any] | None:
    """Ensure a planning_result dict satisfies ``PlanningResult`` schema before posting to FastAPI."""
    if not isinstance(planning_result, dict):
        return None
    normalized = dict(planning_result)
    raw_metrics = normalized.get("execution_metrics")
    m = dict(raw_metrics) if isinstance(raw_metrics, dict) else {}
    normalized["execution_metrics"] = {
        "total_execution_seconds": float(m.get("total_execution_seconds") or 0.0),
        "requirement_analysis_seconds": float(m.get("requirement_analysis_seconds") or 0.0),
        "repository_context_seconds": float(m.get("repository_context_seconds") or 0.0),
        "task_breakdown_seconds": float(m.get("task_breakdown_seconds") or 0.0),
        "implementation_planning_seconds": float(m.get("implementation_planning_seconds") or 0.0),
    }
    raw_bd = normalized.get("breakdown")
    if not isinstance(raw_bd, dict) or "tasks" not in raw_bd:
        normalized["breakdown"] = {"tasks": list((raw_bd or {}).get("tasks") or []) if isinstance(raw_bd, dict) else []}
    raw_jt = normalized.get("jira_ticket")
    if isinstance(raw_jt, dict) and not str(raw_jt.get("key") or "").strip():
        normalized["jira_ticket"] = None
    return normalized


def _open_execution_run(run_id: str, *, fallback_record: dict[str, Any] | None = None) -> bool:
    """Load a persisted execution run, hydrate workflow state, switch to Workflow mode, and navigate."""
    clean_id = str(run_id or "").strip()
    if not clean_id:
        st.error("Select a valid execution run ID first.")
        return False

    data = fetch_execution_run(clean_id, silent=False)
    used_fallback = False
    if not isinstance(data, dict):
        if isinstance(fallback_record, dict) and str(fallback_record.get("run_id") or "") == clean_id:
            data = fallback_record
            used_fallback = True
            st.session_state.active_execution_run = data
            st.session_state.active_execution_id = clean_id
        else:
            # Keep the error visible on screen instead of wiping it with st.rerun()
            return False

    # Hydrate Requirement/Plan context whenever planning_result is absent or belongs to a different Jira ticket
    existing_plan = st.session_state.planning_result
    existing_jira = str(((existing_plan or {}).get("jira_ticket") or {}).get("key") or "")
    run_jira = str(data.get("jira_issue_key") or "")
    if not isinstance(existing_plan, dict) or (run_jira and existing_jira and existing_jira != run_jira):
        st.session_state.planning_result = _build_planning_result_from_run(data)

    target_stage = resolve_default_active_stage(
        planning_result=st.session_state.planning_result,
        execution_run=data,
    )
    st.session_state["_pending_stage"] = (target_stage, False)
    st.session_state["_pending_mode_switch"] = "Integrated SDLC Workflow"
    st.session_state["_pending_show_history_drawer"] = False
    st.query_params["run_id"] = clean_id
    status_lbl = str(data.get("status") or "loaded").replace("_", " ").title()
    suffix = " (cached summary)" if used_fallback else ""
    st.session_state["_pending_toast"] = f"Opened {run_jira or 'execution'} · {clean_id} ({status_lbl}){suffix}"
    st.rerun()
    return True


def _load_recent_executions(*, open_drawer_if_workflow: bool = False) -> list[dict[str, Any]]:
    """Fetch recent persisted executions from FastAPI into session state."""
    try:
        res = requests.get(f"{API_BASE_URL}/executions", timeout=20)
        res.raise_for_status()
        runs = res.json()
        if isinstance(runs, list):
            st.session_state.saved_execution_runs = runs
            if open_drawer_if_workflow and st.session_state.get("dashboard_execution_mode") == "Integrated SDLC Workflow":
                st.session_state["_pending_show_history_drawer"] = True
            return runs
    except requests.RequestException as exc:
        st.error(f"Could not load executions: {extract_error_detail(exc)}")
    return []


def fetch_jira_overview(*, include_live_jira: bool = False) -> dict | None:
    try:
        resp = requests.get(
            f"{API_BASE_URL}/executions/jira-overview",
            params={"include_live_jira": include_live_jira},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            st.session_state.jira_overview_data = data
            return data
    except requests.RequestException as exc:
        st.error(f"Could not load Jira SDLC Overview: {extract_error_detail(exc)}")
    return None


def fetch_jira_run_history(jira_key: str) -> list[dict]:
    try:
        resp = requests.get(
            f"{API_BASE_URL}/executions/by-jira/{requests.utils.quote(jira_key, safe='')}",
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            st.session_state.selected_jira_history = data
            return data
    except requests.RequestException:
        pass
    return []


def fetch_execution_recovery_summary(run_id: str) -> dict | None:
    try:
        resp = requests.get(
            f"{API_BASE_URL}/executions/{requests.utils.quote(run_id, safe='')}/recovery-summary",
            timeout=5,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            return data
    except requests.RequestException:
        pass
    return None


def _render_recovery_action_panel(
    *,
    owner_run_id: str,
    fallback_jira: str = "-",
    fallback_branch: str = "-",
    fallback_reason: str = "",
    planning_result: dict | None = None,
    key_prefix: str = "owner",
) -> None:
    """Display actual backend state for an existing execution and offer Resume, Cancel & Start Fresh, and Cancel Only."""
    summary = fetch_execution_recovery_summary(owner_run_id)
    jira_lbl = (summary or {}).get("jira_issue_key") or fallback_jira or "-"
    branch_lbl = (summary or {}).get("feature_branch") or fallback_branch or "-"
    status_lbl = (summary or {}).get("current_status") or "unknown"
    last_done = (summary or {}).get("last_completed_phase") or "None"
    first_inc = (summary or {}).get("first_incomplete_phase") or "None"
    test_st_lbl = (summary or {}).get("testing_agent_status") or "unknown"
    eff_cfg = (summary or {}).get("effective_testing_configuration") or "Testing: Enabled on Resume"
    last_fail = (summary or {}).get("last_failure_reason") or fallback_reason or "None"
    branch_own_st = (summary or {}).get("branch_ownership_status") or "active"
    worker_active = bool((summary or {}).get("worker_active"))
    can_resume = True if summary is None else bool(summary.get("can_resume"))
    busy_key = f"_recovery_busy_{owner_run_id}"
    is_busy = bool(st.session_state.get(busy_key, False))

    with st.container(border=True):
        st.markdown(f"#### Existing Execution Recovery — `{owner_run_id}`")
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Jira issue key", str(jira_lbl), border=True)
        m2.metric("Existing execution ID", str(owner_run_id), border=True)
        m3.metric("Feature branch", str(branch_lbl), border=True)
        m4.metric("Current status", str(status_lbl).replace("_", " ").title(), border=True)

        p1, p2, p3, p4 = st.columns(4)
        p1.metric("Last completed phase", str(last_done), border=True)
        p2.metric("First incomplete phase", str(first_inc), border=True)
        p3.metric("Testing Agent status", str(test_st_lbl), border=True)
        p4.metric("Branch ownership", str(branch_own_st), border=True)

        st.caption(
            f"**Effective testing configuration:** {eff_cfg}  \n"
            f"**Last failure reason:** {last_fail}"
        )
        if worker_active:
            st.info(
                "An active backend worker is currently running for this execution. "
                "Wait for it to finish or cancel it before starting a fresh run.",
                icon=":material/hourglass_top:",
            )

        approved_plan_payload = (
            planning_result
            if isinstance(planning_result, dict)
            and isinstance(planning_result.get("approval"), dict)
            and planning_result["approval"].get("status") == "approved"
            else None
        )

        # Keep canonical key names on the conflict banner (`resume_owner_<id>`, `cancel_owner_<id>`)
        resume_key = f"resume_{key_prefix}_{owner_run_id}"
        fresh_key = f"cancel_fresh_{key_prefix}_{owner_run_id}"
        cancel_key = f"cancel_{key_prefix}_{owner_run_id}"

        rc1, rc2, rc3 = st.columns(3)
        if rc1.button(
            "Resume Execution",
            type="primary",
            icon=":material/play_arrow:",
            width="stretch",
            disabled=is_busy or not can_resume,
            key=resume_key,
        ):
            st.session_state[busy_key] = True
            try:
                with st.spinner(f"Resuming {owner_run_id} with Testing enabled..."):
                    resp = requests.post(
                        f"{API_BASE_URL}/executions/{owner_run_id}/resume",
                        json={"skip_testing": False, "operator": "operator", "async_execution": True},
                        timeout=60,
                    )
                    resp.raise_for_status()
                    resumed = resp.json()
                if isinstance(resumed, dict):
                    st.session_state.active_execution_run = resumed
                    st.session_state.active_execution_id = resumed.get("run_id") or owner_run_id
                    st.session_state.stage_user_selected = False
                    st.query_params["run_id"] = owner_run_id
                    st.success(
                        f"Resumed `{owner_run_id}` (status=`{resumed.get('status')}`, "
                        f"stage=`{resumed.get('current_stage')}`)."
                    )
                    st.rerun()
            except requests.RequestException as exc:
                st.error(f"Could not resume '{owner_run_id}': {extract_error_detail(exc)}")
            finally:
                st.session_state[busy_key] = False

        if rc2.button(
            "Cancel & Start Fresh",
            icon=":material/restart_alt:",
            width="stretch",
            disabled=is_busy,
            key=fresh_key,
        ):
            st.session_state[busy_key] = True
            try:
                with st.spinner(
                    f"Cancelling {owner_run_id}, releasing branch ownership, and starting a fresh execution..."
                ):
                    payload: dict[str, Any] = {
                        "operator": "operator",
                        "skip_testing": False,
                        "skip_validation": False,
                        "async_execution": True,
                    }
                    if approved_plan_payload is not None:
                        normalized_plan = _normalize_planning_result_for_api(approved_plan_payload)
                        if normalized_plan is not None:
                            payload["planning_result"] = normalized_plan
                    resp = requests.post(
                        f"{API_BASE_URL}/executions/{owner_run_id}/cancel-and-start-fresh",
                        json=payload,
                        timeout=60,
                    )
                    resp.raise_for_status()
                    data = resp.json()
                new_run = data.get("new_run") or {}
                new_run_id = str(data.get("new_run_id") or new_run.get("run_id") or "")
                if new_run_id:
                    st.session_state.active_execution_run = new_run
                    st.session_state.active_execution_id = new_run_id
                    st.session_state.stage_user_selected = False
                    st.query_params["run_id"] = new_run_id
                    st.success(
                        str(
                            data.get("message")
                            or f"Cancelled `{owner_run_id}` and started fresh execution `{new_run_id}`."
                        )
                    )
                    st.rerun()
            except requests.RequestException as exc:
                st.error(f"Could not cancel & start fresh for '{owner_run_id}': {extract_error_detail(exc)}")
            finally:
                st.session_state[busy_key] = False

        if rc3.button(
            "Cancel Execution Only",
            icon=":material/cancel:",
            width="stretch",
            disabled=is_busy or str(status_lbl).lower() == "cancelled",
            key=cancel_key,
        ):
            st.session_state[busy_key] = True
            try:
                with st.spinner(f"Cancelling {owner_run_id} and releasing branch ownership..."):
                    resp = requests.post(
                        f"{API_BASE_URL}/executions/{owner_run_id}/cancel",
                        json={"operator": "operator", "reason": "Execution cancelled by user."},
                        timeout=45,
                    )
                    resp.raise_for_status()
                    cancelled = resp.json()
                if isinstance(cancelled, dict):
                    st.session_state.active_execution_run = cancelled
                    st.session_state.active_execution_id = cancelled.get("run_id") or owner_run_id
                    st.query_params["run_id"] = owner_run_id
                    st.success(
                        f"Cancelled `{owner_run_id}` (status=`{cancelled.get('status')}`) and released branch ownership. "
                        "No new execution was started."
                    )
                    st.rerun()
            except requests.RequestException as exc:
                st.error(f"Could not cancel '{owner_run_id}': {extract_error_detail(exc)}")
            finally:
                st.session_state[busy_key] = False


def fetch_repository_context(*, refresh_kb: bool = False, refresh_github: bool = False) -> dict | None:
    try:
        spinner_msg = (
            "Refreshing Knowledge Base and querying GitHub MCP server..."
            if refresh_github
            else "Loading cached Repository Knowledge Base and GitHub sidecar..."
        )
        with st.spinner(spinner_msg):
            res = requests.get(
                f"{API_BASE_URL}/planning/repository-context",
                params={"refresh_kb": refresh_kb, "refresh_github": refresh_github},
                timeout=90 if refresh_github else 60,
            )
            res.raise_for_status()
            data = res.json()
            st.session_state.repo_context_snapshot = data
            return data
    except requests.RequestException as exc:
        st.error(f"Could not load repository context: {extract_error_detail(exc)}")
    return None


# --------------------------------------------------
# Shared Reusable Panels
# --------------------------------------------------


def _format_command_entries(items: list[Any]) -> list[str]:
    """Render documented/inferred command dicts cleanly instead of raw Python dict strings."""
    formatted: list[str] = []
    for item in items:
        if isinstance(item, dict):
            cmd = str(item.get("command") or "").strip()
            ev = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
            ev_path = str(ev.get("path") or "").strip()
            ev_line = ev.get("line_start")
            loc = f"{ev_path}:{ev_line}" if ev_path and ev_line else ev_path
            basis = str(item.get("basis") or "").strip()
            if cmd:
                suffix = f" *({loc})*" if loc else ""
                if basis:
                    suffix += f" — {basis}"
                formatted.append(f"`{cmd}`{suffix}")
        elif item:
            formatted.append(f"`{item}`")
    return formatted


def render_repository_kb_details(repo_ctx: dict | None) -> None:
    if not isinstance(repo_ctx, dict) or not repo_ctx:
        st.info(
            "No repository context loaded yet. Click **Load cached Repository KB** or run a plan to inspect it."
        )
        return

    status = str(repo_ctx.get("status", "unknown"))
    if repo_ctx.get("summary"):
        st.caption(repo_ctx["summary"])

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Indexed Files", int(repo_ctx.get("total_files_indexed") or 0), border=True)
    k2.metric("Source Files", int(repo_ctx.get("source_files_indexed") or 0), border=True)
    k3.metric("Test Files", int(repo_ctx.get("test_files_indexed") or 0), border=True)
    k4.metric("Test Methods", int(repo_ctx.get("test_methods_indexed") or 0), border=True)

    cache_label = "Hit" if repo_ctx.get("cache_hit") else "Miss / Rebuilt"
    st.write(
        f"**KB Status:** `{status}` | **Cache:** `{cache_label}` | "
        f"**Baseline Commit:** `{str(repo_ctx.get('baseline_commit') or 'unknown')[:12]}` | "
        f"**Fingerprint:** `{str(repo_ctx.get('working_tree_fingerprint') or 'unknown')[:16]}`"
    )
    langs = ", ".join(repo_ctx.get("languages") or []) or "Unknown"
    fws = ", ".join(repo_ctx.get("frameworks") or []) or "Unknown"
    builds = ", ".join(repo_ctx.get("build_systems") or []) or "Unknown"
    st.write(f"**Languages:** {langs} | **Frameworks:** {fws} | **Build systems:** {builds}")

    src_col, test_col = st.columns(2)
    with src_col:
        st.markdown("#### Relevant source files")
        display_list(repo_ctx.get("relevant_source_files") or [])
    with test_col:
        st.markdown("#### Relevant test files")
        display_list(repo_ctx.get("relevant_test_files") or [])

    if repo_ctx.get("coding_standards"):
        st.markdown("#### Coding standards & guidance")
        display_list(repo_ctx["coding_standards"])

    if repo_ctx.get("inferred_test_commands") or repo_ctx.get("documented_build_commands"):
        st.markdown("#### Documented build & test commands")
        display_list(
            _format_command_entries(
                (repo_ctx.get("documented_build_commands") or [])
                + (repo_ctx.get("inferred_test_commands") or [])
            )
        )

    if repo_ctx.get("warnings"):
        with st.expander(f"Repository context warnings ({len(repo_ctx['warnings'])})"):
            display_list(repo_ctx["warnings"])


def render_github_mcp_details(repo_ctx: dict | None) -> None:
    gh = repo_ctx.get("github_context") if isinstance(repo_ctx, dict) else None
    if not isinstance(gh, dict):
        st.info(
            "GitHub MCP context has not been queried yet. Click **Refresh live GitHub MCP** to verify remote state."
        )
        return

    g1, g2, g3, g4 = st.columns(4)
    g1.metric("GitHub Status", str(gh.get("status", "unavailable")).title(), border=True)
    g2.metric("MCP Connection", str(gh.get("mcp_connection_status", "unavailable")).title(), border=True)
    g3.metric(
        "Sync Status",
        str(gh.get("synchronization_status", "unknown")).replace("_", " ").title(),
        border=True,
    )
    g4.metric("MCP Tools", len(gh.get("available_mcp_tools") or []), border=True)

    for label, key in (
        ("Target repository", "target_repository"),
        ("Framework repository", "framework_repository"),
        ("Upstream repository", "upstream_repository"),
    ):
        ident = gh.get(key)
        if isinstance(ident, dict) and ident.get("owner") and ident.get("name"):
            full_name = f"{ident['owner']}/{ident['name']}"
            url = ident.get("url")
            link = f"[{full_name}]({url})" if url else full_name
            st.write(f"**{label}:** {link}")

    st.write(
        f"**Default branch:** `{gh.get('default_branch') or 'unknown'}` | "
        f"**Local branch:** `{gh.get('local_branch') or 'n/a'}` | "
        f"**Remote branch:** `{gh.get('remote_branch') or 'n/a'}` | "
        f"**Working tree:** `{gh.get('working_tree_status') or 'unknown'}`"
    )

    if gh.get("available_mcp_tools"):
        st.write(
            "**Discovered read-only MCP tools:** "
            + ", ".join(f"`{t}`" for t in gh["available_mcp_tools"])
        )

    commits = gh.get("recent_commits") or []
    if commits:
        st.markdown("#### Recent remote commits")
        for commit in commits[:5]:
            if isinstance(commit, dict):
                sha = str(commit.get("sha") or "")[:8]
                msg = str(commit.get("message") or "").splitlines()[0]
                author = commit.get("author") or "unknown"
                st.markdown(f"- `{sha}` {msg} *(by {author})*")

    prs = gh.get("pull_requests") or []
    if prs:
        st.markdown("#### Open pull requests")
        for pr in prs[:5]:
            if isinstance(pr, dict):
                num = pr.get("number", "")
                pr_title = pr.get("title", "")
                pr_url = pr.get("url")
                item_md = f"[#{num} {pr_title}]({pr_url})" if pr_url else f"#{num} {pr_title}"
                st.markdown(f"- {item_md} (`{pr.get('state', 'open')}`)")

    if gh.get("errors"):
        st.error("GitHub MCP errors:\n" + "\n".join(f"- {e}" for e in gh["errors"]))
    if gh.get("warnings"):
        st.warning("GitHub MCP warnings:\n" + "\n".join(f"- {w}" for w in gh["warnings"]))


_CI_REMEDIATION_STATUS_STYLE: dict[str, tuple[str, str, str]] = {
    "idle": ("Pending", "#475569", "#f1f5f9"),
    "failure_detected": ("CI Failure Detected", "#b45309", "#fffbeb"),
    "awaiting_user_action": ("Awaiting User Action", "#b45309", "#fffbeb"),
    "analysing_failure": ("Analysing Failure", "#1d4ed8", "#eff6ff"),
    "correction_in_progress": ("Correction In Progress", "#1d4ed8", "#eff6ff"),
    "local_testing_in_progress": ("Local Testing In Progress", "#1d4ed8", "#eff6ff"),
    "validation_in_progress": ("Validation In Progress", "#1d4ed8", "#eff6ff"),
    "commit_created": ("Correction Commit Created", "#1d4ed8", "#eff6ff"),
    "push_in_progress": ("Push In Progress", "#1d4ed8", "#eff6ff"),
    "fresh_ci_queued": ("Fresh CI Queued", "#1d4ed8", "#eff6ff"),
    "fresh_ci_running": ("Fresh CI Running", "#1d4ed8", "#eff6ff"),
    "ci_passed": ("CI Passed", "#15803d", "#f0fdf4"),
    "ci_failed": ("CI Failed", "#dc2626", "#fef2f2"),
    "max_attempts_exhausted": ("Max Attempts Exhausted", "#dc2626", "#fef2f2"),
    "human_intervention_required": ("Human Intervention Required", "#dc2626", "#fef2f2"),
    "cancelled": ("Remediation Cancelled", "#b45309", "#fffbeb"),
}


def _render_ci_remediation_pill_html(status: str) -> str:
    label, fg, bg = _CI_REMEDIATION_STATUS_STYLE.get(
        str(status or "idle").lower(),
        (str(status or "Pending"), "#475569", "#f1f5f9"),
    )
    return (
        f"<span style='display:inline-block;padding:2px 9px;border-radius:999px;"
        f"font-size:0.78rem;font-weight:700;color:{fg};background:{bg};border:1px solid {fg}44;'>"
        f"{html.escape(label)}</span>"
    )


def render_ci_verification_panel(run: dict, *, key_prefix: str = "ci") -> None:
    """Dedicated Pull Request CI Verification & Interactive CI Remediation panel."""
    run_id = str(run.get("run_id") or "")
    jira_key = str(run.get("jira_issue_key") or "")
    ci = run.get("ci_record") or {}
    ci_history = run.get("ci_history") or []
    ci_rem = run.get("ci_remediation") or {}
    pr = run.get("pull_request") or {}

    top1, top2, top3 = st.columns([2.2, 1, 1], vertical_alignment="center")
    with top1:
        pr_num = pr.get("pr_number")
        pr_badge = f"&nbsp; **PR:** `#{pr_num}`" if pr_num else ""
        wf_name = ci.get("workflow_name")
        wf_badge = f"&nbsp; **Workflow:** `{wf_name}`" if wf_name else ""
        st.markdown(
            f"**Overall CI Gate:** {render_status_pill_html(ci.get('status', 'not_started'))} "
            f"&nbsp; **Mode:** `{ci.get('mode', 'not_started')}` &nbsp; "
            f"**Commit:** `{str(ci.get('commit_sha') or run.get('current_commit_sha') or '-')[:12]}`"
            f"{pr_badge}{wf_badge}",
            unsafe_allow_html=True,
        )
    with top2:
        if run_id and st.button("Refresh CI checks", icon=":material/refresh:", key=f"{key_prefix}_refresh_{run_id}", width="stretch"):
            try:
                resp = requests.post(f"{API_BASE_URL}/executions/{run_id}/refresh-ci", timeout=30)
                resp.raise_for_status()
                st.session_state.active_execution_run = resp.json()
                st.rerun()
            except requests.RequestException as exc:
                st.error(f"CI refresh failed: {extract_error_detail(exc)}")
    with top3:
        wf_url = ci.get("workflow_run_url") or pr.get("pr_url")
        if wf_url:
            st.link_button("Open workflow / PR", url=str(wf_url), icon=":material/open_in_new:", width="stretch")

    if ci.get("stale"):
        st.warning("Previous CI evidence is stale because a newer commit was created. Fresh CI is required.")
    if ci.get("summary"):
        st.caption(ci["summary"])

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total checks", int(ci.get("total_checks") or 0), border=True)
    c2.metric("Passed", int(ci.get("passed_checks") or 0), border=True)
    c3.metric("Failed", int(ci.get("failed_checks") or 0), border=True)
    c4.metric(
        "Running / Queued",
        f"{int(ci.get('running_checks') or 0)} / {int(ci.get('queued_checks') or 0)}",
        border=True,
    )
    c5.metric(
        "CI duration",
        format_duration_or_unavailable(ci.get("duration_seconds") or (run.get("metrics") or {}).get("ci_execution_seconds")),
        border=True,
    )

    if ci.get("missing_mandatory_checks"):
        st.error(
            "Missing mandatory CI checks: "
            + ", ".join(f"`{m}`" for m in ci["missing_mandatory_checks"])
        )
    if ci.get("failure_classification") and ci.get("failure_classification") != "none":
        st.error(f"**Failure classification:** `{ci['failure_classification']}`")

    # ------------------------------------------------------------------
    # Interactive CI Failure Remediation Controls (Sections 3, 14, 15, 17)
    # ------------------------------------------------------------------
    ci_status = str(ci.get("status") or "not_started").lower()
    rem_status = str(ci_rem.get("status") or "idle").lower()
    rem_in_progress = bool(ci_rem.get("in_progress"))
    rem_attempt = int(ci_rem.get("current_attempt") or 0)
    rem_max = int(ci_rem.get("max_attempts") or 3)
    show_remediation = (
        (not ci.get("mandatory_passed") and ci_status in {"failed", "blocked", "unavailable"})
        or rem_status not in {"idle", ""}
        or bool(ci_rem.get("attempts"))
        or bool(ci_rem.get("latest_analysis"))
    )

    if run_id and show_remediation:
        with st.container(border=True):
            st.markdown(
                f"#### Interactive CI Failure Remediation &nbsp; "
                f"{_render_ci_remediation_pill_html(rem_status)} &nbsp; "
                f"`Attempt {rem_attempt}/{rem_max}` &nbsp; "
                f"`Mode: {ci_rem.get('mode', run.get('ci_remediation_mode', 'user_triggered'))}`",
                unsafe_allow_html=True,
            )
            if ci_rem.get("status_message"):
                st.caption(str(ci_rem["status_message"]))
            st.caption(
                "**Fix CI Issues scope:** analyses failed CI job logs, applies targeted fixes on the existing "
                "Jira feature branch, runs local Testing & Validation, creates a correction commit (invalidating "
                "stale CI/Review/HITL 2), pushes & updates the existing PR when authorized, and monitors fresh CI. "
                "Never auto-merges PRs or weakens mandatory policies."
            )

            opt_c1, opt_c2 = st.columns([2.5, 1])
            extra_instructions = opt_c1.text_input(
                "Additional remediation instructions (optional)",
                placeholder="e.g., Fix the JUnit mock setup in OwnerControllerTests without changing acceptance criteria",
                key=f"{key_prefix}_rem_instr_{run_id}",
                disabled=rem_in_progress,
            )
            rem_max_input = opt_c2.number_input(
                "Max remediation attempts",
                min_value=max(1, rem_attempt),
                max_value=10,
                value=max(rem_max, rem_attempt, 3),
                step=1,
                key=f"{key_prefix}_rem_max_{run_id}",
                disabled=rem_in_progress,
            )

            can_fix = (not rem_in_progress) and (not ci.get("mandatory_passed")) and (rem_attempt < int(rem_max_input))
            b1, b2, b3, b4 = st.columns(4)
            analyse_clicked = b1.button(
                "Analyse Failure",
                icon=":material/search:",
                disabled=rem_in_progress,
                width="stretch",
                key=f"{key_prefix}_btn_analyse_{run_id}",
            )
            fix_clicked = b2.button(
                "Fix CI Issues",
                type="primary",
                icon=":material/build:",
                disabled=not can_fix,
                width="stretch",
                key=f"{key_prefix}_btn_fix_{run_id}",
            )
            retry_clicked = b3.button(
                "Retry CI Only",
                icon=":material/replay:",
                disabled=not can_fix,
                width="stretch",
                key=f"{key_prefix}_btn_retry_{run_id}",
            )
            logs_key = f"{key_prefix}_show_ci_logs_{run_id}"
            if b4.button(
                "View CI Logs",
                icon=":material/article:",
                width="stretch",
                key=f"{key_prefix}_btn_logs_{run_id}",
            ):
                st.session_state[logs_key] = not bool(st.session_state.get(logs_key, False))

            if rem_in_progress and st.button(
                "Cancel Remediation",
                icon=":material/cancel:",
                key=f"{key_prefix}_btn_cancel_{run_id}",
            ):
                try:
                    c_resp = requests.post(
                        f"{API_BASE_URL}/executions/{run_id}/ci-remediation",
                        json={"action": "cancel", "operator": "operator", "async_execution": False},
                        timeout=30,
                    )
                    c_resp.raise_for_status()
                    st.session_state.active_execution_run = c_resp.json()
                    st.rerun()
                except requests.RequestException as exc:
                    st.error(f"Could not cancel remediation: {extract_error_detail(exc)}")

            triggered_action = (
                "analyse"
                if analyse_clicked
                else "fix"
                if fix_clicked
                else "retry_ci"
                if retry_clicked
                else None
            )
            if triggered_action:
                try:
                    with st.spinner(f"Executing CI remediation action '{triggered_action}'..."):
                        r_resp = requests.post(
                            f"{API_BASE_URL}/executions/{run_id}/ci-remediation",
                            json={
                                "action": triggered_action,
                                "user_instructions": extra_instructions.strip(),
                                "max_attempts": int(rem_max_input),
                                "operator": "operator",
                                "async_execution": triggered_action in {"fix", "retry_ci"},
                            },
                            timeout=60,
                        )
                        r_resp.raise_for_status()
                        st.session_state.active_execution_run = r_resp.json()
                        st.rerun()
                except requests.RequestException as exc:
                    st.error(f"CI remediation '{triggered_action}' failed: {extract_error_detail(exc)}")

            # Latest Root-Cause Analysis Card (Section 14)
            analysis = ci_rem.get("latest_analysis")
            if isinstance(analysis, dict) and analysis.get("root_cause_summary"):
                with st.expander(
                    f"CI Root-Cause Analysis — {analysis.get('failure_classification', 'unknown')} "
                    f"(Responsible: {analysis.get('responsible_agent', '-')})",
                    expanded=True,
                ):
                    a1, a2, a3, a4 = st.columns(4)
                    a1.metric("Classification", str(analysis.get("failure_classification") or "-"), border=True)
                    a2.metric("Responsible agent", str(analysis.get("responsible_agent") or "-"), border=True)
                    a3.metric(
                        "Human intervention",
                        "Required" if analysis.get("human_intervention_required") else "Not required",
                        border=True,
                    )
                    a4.metric("Failed jobs", len(analysis.get("failed_jobs") or []), border=True)

                    st.markdown(f"**Root Cause Summary:** {analysis.get('root_cause_summary')}")
                    if analysis.get("proposed_correction_approach"):
                        st.markdown(f"**Proposed Approach:** {analysis.get('proposed_correction_approach')}")
                    if analysis.get("human_intervention_reason"):
                        st.warning(f"**Human Intervention Required:** {analysis['human_intervention_reason']}")
                    if analysis.get("affected_files"):
                        st.caption("Affected files: " + ", ".join(f"`{f}`" for f in analysis["affected_files"][:10]))
                    if analysis.get("failed_jobs"):
                        st.markdown(
                            rows_to_markdown_table(
                                [
                                    {
                                        "Job": j.get("job_name", "-"),
                                        "Failed Step": j.get("failed_step_name") or "-",
                                        "Conclusion": j.get("conclusion", "-"),
                                        "Logs Retrieved": "Yes" if j.get("logs_retrieved") else (j.get("log_retrieval_error") or "No"),
                                    }
                                    for j in analysis["failed_jobs"]
                                ]
                            )
                        )
                    if analysis.get("supporting_log_excerpt"):
                        st.code(str(analysis["supporting_log_excerpt"])[:3000], language="text")

            # View CI Logs drawer (job logs + centralized ci.log & ci_remediation.log)
            if st.session_state.get(logs_key, False):
                st.markdown("##### CI & Remediation Logs")
                if ci.get("workflow_logs_excerpt"):
                    st.caption("Captured workflow / check log excerpt:")
                    st.code(str(ci["workflow_logs_excerpt"])[:3500], language="text")
                if jira_key and run_id:
                    for phase_log in ("ci_remediation", "ci"):
                        try:
                            pl = query_log_entries(
                                source="execution",
                                jira_key=jira_key,
                                execution_id=run_id,
                                phase=phase_log,
                                lines=120,
                            )
                            if pl.get("entries"):
                                st.caption(f"Centralized `{phase_log}.log` (`{pl.get('file_path', '')}`):")
                                st.code(_format_entries_as_text(pl["entries"]), language="text")
                        except Exception as exc:  # noqa: BLE001
                            ui_logger.debug("Unable to read %s.log: %s", phase_log, exc)

            # Persisted CI Remediation Attempt History (Section 15)
            attempts = ci_rem.get("attempts") or []
            if attempts:
                with st.expander(f"CI Remediation History ({len(attempts)} attempt(s))", expanded=False):
                    st.markdown(
                        rows_to_markdown_table(
                            [
                                {
                                    "Attempt": a.get("attempt_number", idx),
                                    "Action": a.get("action", "fix"),
                                    "Classification": a.get("failure_classification", "-"),
                                    "Agent": a.get("responsible_agent", "-"),
                                    "Files": len(a.get("modified_files") or []),
                                    "Commit": str(a.get("commit_sha") or "-")[:10],
                                    "Local Tests": a.get("local_testing_summary") or a.get("local_testing_status", "-"),
                                    "CI Run": a.get("ci_workflow_run_id") or "-",
                                    "CI Result": a.get("ci_result", "-"),
                                    "Duration": format_duration_or_unavailable(a.get("duration_seconds")),
                                    "Cost": format_cost_or_unavailable(a.get("estimated_cost_usd")),
                                }
                                for idx, a in enumerate(attempts, start=1)
                            ]
                        )
                    )

    checks = ci.get("checks") or []
    if checks:
        chk_headers = [
            "Check Name",
            "Workflow",
            "Mandatory",
            "Status",
            "Conclusion",
            "Duration",
            "Commit SHA",
            "URL",
            "Failure Summary",
        ]
        chk_rows: list[list[str]] = []
        for chk in checks:
            if not isinstance(chk, dict):
                continue
            url_html = (
                f'<a href="{html.escape(str(chk["html_url"]))}" target="_blank">Logs</a>'
                if chk.get("html_url")
                else "-"
            )
            concl_raw = chk.get("conclusion")
            concl_pill = render_status_pill_html(concl_raw) if concl_raw else render_status_pill_html(chk.get("status"))
            chk_rows.append(
                [
                    f"<b>{html.escape(str(chk.get('check_name') or ''))}</b>",
                    html.escape(str(chk.get("workflow_name") or "-")),
                    "Mandatory" if chk.get("mandatory", True) else "Optional",
                    render_status_pill_html(chk.get("status")),
                    concl_pill,
                    format_duration_or_unavailable(chk.get("duration_seconds")),
                    f"<code>{html.escape(str(chk.get('commit_sha') or '-')[:10])}</code>",
                    url_html,
                    html.escape(str(chk.get("failure_summary") or "-")[:140]),
                ]
            )
        st.markdown(_styled_html_table(chk_headers, chk_rows), unsafe_allow_html=True)
    else:
        st.info("No individual CI checks recorded yet.")

    if len(ci_history) > 1:
        with st.expander(f"Historical CI attempts ({len(ci_history)} total)", expanded=False):
            hist_rows = [
                {
                    "Attempt": item.get("attempt_number", idx),
                    "Commit": str(item.get("commit_sha") or "-")[:10],
                    "Status": item.get("status", "-"),
                    "Passed/Total": f"{item.get('passed_checks', 0)}/{item.get('total_checks', 0)}",
                    "Stale": "Yes" if item.get("stale") else "Current",
                    "Summary": item.get("summary", ""),
                }
                for idx, item in enumerate(ci_history, start=1)
            ]
            st.markdown(rows_to_markdown_table(hist_rows))


def render_jira_overview_dashboard(overview: dict) -> None:
    """Render the Jira SDLC Overview Dashboard with live summary counters, filters, and badges."""
    st.subheader("Jira SDLC Overview Dashboard")
    if overview.get("jira_warning"):
        st.caption(f"Notice: {overview['jira_warning']}")

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Total issues", int(overview.get("total_issues") or 0), border=True)
    c2.metric("Running", int(overview.get("running_count") or 0), border=True)
    c3.metric("Completed", int(overview.get("completed_count") or 0), border=True)
    c4.metric("Failed", int(overview.get("failed_count") or 0), border=True)
    c5.metric("Blocked", int(overview.get("blocked_count") or 0), border=True)
    c6.metric("Waiting approval", int(overview.get("approval_pending_count") or 0), border=True)

    rows = overview.get("rows") or []
    if not rows:
        st.info("No Jira issues or persisted SDLC executions found yet.")
        return

    quick_view = st.segmented_control(
        "Quick status filter",
        options=["All", "Running", "Completed", "Failed", "Blocked", "Waiting Approval"],
        default="All",
        key="jira_overview_quick_filter",
    )

    f1, f2, f3 = st.columns(3)
    jira_search = (
        f1.text_input(
            "Filter by Jira issue key or summary",
            placeholder="e.g. CP-4",
            key="jira_overview_search",
        )
        .strip()
        .lower()
    )
    jira_statuses = sorted({str(r.get("jira_status") or "Unknown") for r in rows})
    selected_jira_status = f2.selectbox(
        "Actual Jira status",
        options=["All", *jira_statuses],
        key="jira_overview_jira_status",
    )
    sdlc_statuses = sorted({str(r.get("sdlc_status") or "not_started") for r in rows})
    selected_sdlc_status = f3.selectbox(
        "Internal SDLC status",
        options=["All", *sdlc_statuses],
        key="jira_overview_sdlc_status",
    )

    filtered: list[dict] = []
    for r in rows:
        st_val = str(r.get("sdlc_status") or "not_started").lower()
        if quick_view == "Running" and st_val not in {"queued", "running", "retrying"}:
            continue
        if quick_view == "Completed" and st_val != "completed":
            continue
        if quick_view == "Failed" and st_val not in {"failed", "rejected"}:
            continue
        if quick_view == "Blocked" and st_val not in {"blocked", "interrupted"}:
            continue
        if quick_view == "Waiting Approval" and st_val not in {
            "awaiting_human_approval",
            "awaiting_authorization",
        }:
            continue
        if jira_search and jira_search not in f"{r.get('jira_issue_key', '')} {r.get('jira_summary', '')}".lower():
            continue
        if selected_jira_status != "All" and str(r.get("jira_status") or "Unknown") != selected_jira_status:
            continue
        if selected_sdlc_status != "All" and st_val != selected_sdlc_status:
            continue
        filtered.append(r)

    headers = [
        "Jira Key",
        "Summary",
        "Jira Status",
        "SDLC Status",
        "Current Phase",
        "Execution ID",
        "Progress",
        "Target Repo",
        "Feature Branch",
        "PR",
        "CI Status",
        "Elapsed",
    ]
    table_rows: list[list[str]] = []
    for r in filtered:
        key_esc = html.escape(str(r.get("jira_issue_key") or "-"))
        jira_cell = (
            f'<a href="{html.escape(str(r["jira_url"]))}" target="_blank"><b>{key_esc}</b></a>'
            if r.get("jira_url")
            else f"<b>{key_esc}</b>"
        )
        pr_cell = "-"
        if r.get("pr_number") and r.get("pr_url"):
            pr_cell = (
                f'<a href="{html.escape(str(r["pr_url"]))}" target="_blank">'
                f'#{html.escape(str(r["pr_number"]))}</a>'
            )
        elif r.get("pr_number"):
            pr_cell = f"#{html.escape(str(r['pr_number']))}"

        table_rows.append(
            [
                jira_cell,
                html.escape(str(r.get("jira_summary") or "")[:60]),
                f"<code>{html.escape(str(r.get('jira_status') or 'Unknown'))}</code>",
                render_status_pill_html(r.get("sdlc_status")),
                html.escape(str(r.get("current_phase") or "-")),
                f"<code>{html.escape(str(r.get('run_id') or '-'))}</code>",
                f"{float(r.get('progress_percent') or 0):.0f}%",
                f"<code>{html.escape(str(r.get('target_repository') or '-'))}</code>",
                f"<code>{html.escape(str(r.get('feature_branch') or '-'))}</code>",
                pr_cell,
                render_status_pill_html(r.get("ci_status")),
                format_duration_or_unavailable(r.get("elapsed_seconds")),
            ]
        )

    st.markdown(_styled_html_table(headers, table_rows), unsafe_allow_html=True)

    runnable_rows = [r for r in filtered if r.get("run_id")]
    if runnable_rows:
        sel_col, btn_col = st.columns([3, 1], vertical_alignment="bottom")
        labels = {
            f"{r['jira_issue_key']} — {r['run_id']} ({r['sdlc_status']})": (
                r["jira_issue_key"],
                r["run_id"],
            )
            for r in runnable_rows
        }
        chosen = sel_col.selectbox(
            "Open persisted Jira execution",
            options=list(labels.keys()),
            key="jira_overview_open_select",
        )
        if btn_col.button("Inspect execution", type="primary", width="stretch", key="jira_overview_open_btn"):
            jira_k, run_id = labels[chosen]
            fetch_jira_run_history(jira_k)
            _open_execution_run(str(run_id))


# --------------------------------------------------
# Reusable Stage Renderers (Eight Primary Stages)
# --------------------------------------------------


def render_stage_start(ctx: dict[str, Any]) -> None:
    """Stage 1: Start — Project Setup, Repository KB, MCP Connections, LLM Configuration."""
    repo_ctx = ctx["repo_ctx"]
    target_repo_display = ctx["target_repo_display"]
    jira_ready = ctx["jira_ready"]
    gh_ctx = repo_ctx.get("github_context") if isinstance(repo_ctx, dict) else None
    run = ctx["execution_run"] or {}
    bw = run.get("branch_workspace") or {}

    t_setup, t_kb, t_mcp, t_llm = st.tabs(list(STAGE_BY_ID["start"].sub_tabs))

    with t_setup:
        st.markdown("#### Project & target repository configuration")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Project name", "Capstone SDLC", border=True)
        c2.metric("Target repository", target_repo_display, border=True)
        c3.metric(
            "Active branch",
            str(
                bw.get("feature_branch")
                or (gh_ctx or {}).get("local_branch")
                or getattr(settings, "target_repo_base_branch", "main")
            ),
            border=True,
        )
        c4.metric(
            "Commit SHA",
            str(
                run.get("current_commit_sha")
                or (repo_ctx or {}).get("baseline_commit")
                or "Not loaded"
            )[:12],
            border=True,
        )

        st.write(
            f"**Framework repository:** `Capstone` | "
            f"**Local target path:** `{target_repo_display}` | "
            f"**FastAPI backend:** `{API_BASE_URL}`"
        )
        b1, b2, b3 = st.columns(3)
        if b1.button("Load cached Repository KB", type="primary", width="stretch", key="start_load_kb"):
            fetch_repository_context(refresh_kb=False, refresh_github=False)
            st.rerun()
        if b2.button("Rebuild Repository KB cache", width="stretch", key="start_rebuild_kb"):
            fetch_repository_context(refresh_kb=True, refresh_github=False)
            st.rerun()
        if b3.button("Refresh live GitHub MCP", width="stretch", key="start_refresh_gh"):
            fetch_repository_context(refresh_kb=False, refresh_github=True)
            st.rerun()

        if repo_ctx:
            st.download_button(
                label="Download repository context (JSON)",
                data=json.dumps(repo_ctx, indent=2, ensure_ascii=False),
                file_name="repository_context.json",
                mime="application/json",
                key="dl_start_repo_ctx",
            )

    with t_kb:
        render_repository_kb_details(repo_ctx)

    with t_mcp:
        st.markdown("#### Service & MCP connection status")
        st.caption("Distinguishes **Configured** (settings present), **Connected** (runtime handshake succeeded), and **Verified** (read-only query confirmed).")

        gh_configured = bool(os.getenv("GITHUB_TOKEN") or getattr(settings, "github_token", ""))
        gh_connected = isinstance(gh_ctx, dict) and str(gh_ctx.get("mcp_connection_status", "")).lower() in {
            "connected",
            "ready",
            "ok",
        }
        gh_verified = isinstance(gh_ctx, dict) and str(gh_ctx.get("status", "")).lower() in {
            "ready",
            "ok",
            "synchronized",
            "connected",
        } and not gh_ctx.get("errors")

        jira_connected = bool(st.session_state.jira_issues or st.session_state.jira_preview or (ctx["planning_result"] or {}).get("jira_ticket"))
        jira_verified = bool((ctx["planning_result"] or {}).get("jira_ticket") or st.session_state.jira_preview)

        conf_configured = bool(os.getenv("CONFLUENCE_BASE_URL") or os.getenv("CONFLUENCE_URL"))
        llm_configured = bool(settings.llm_provider and settings.llm_model)
        llm_verified = bool((ctx["planning_result"] or {}).get("plan"))

        cc1, cc2, cc3, cc4 = st.columns(4)
        with cc1:
            render_connection_card(
                "GitHub MCP",
                "verified" if gh_verified else ("connected" if gh_connected else ("configured" if gh_configured else "not_configured")),
                endpoint_or_detail=(
                    f"{len((gh_ctx or {}).get('available_mcp_tools') or [])} read-only tool(s)"
                    if isinstance(gh_ctx, dict)
                    else "Click 'Refresh live GitHub MCP' to verify"
                ),
                error_message=(str(gh_ctx["errors"][0])[:90] if isinstance(gh_ctx, dict) and gh_ctx.get("errors") else None),
            )
        with cc2:
            render_connection_card(
                "Jira Integration",
                "verified" if jira_verified else ("connected" if jira_connected else ("configured" if jira_ready else "not_configured")),
                endpoint_or_detail=(
                    f"Project {getattr(settings, 'jira_project_key', 'CP')}"
                    if jira_ready
                    else "Credentials not configured"
                ),
            )
        with cc3:
            render_connection_card(
                "Confluence MCP",
                "configured" if conf_configured else "not_implemented",
                endpoint_or_detail="MCP server available in mcp/; live dashboard check pending",
            )
        with cc4:
            render_connection_card(
                "LLM Provider",
                "verified" if llm_verified else ("configured" if llm_configured else "not_configured"),
                endpoint_or_detail=f"{settings.llm_provider or 'Unset'} / {settings.llm_model or 'Unset'}",
            )

        svc_rows = [
            {
                "Service": "GitHub MCP",
                "Configured": "Yes" if gh_configured else "No",
                "Connected": "Yes" if gh_connected else "Not checked",
                "Verified": "Yes" if gh_verified else "Not verified",
                "Notes": (
                    f"{len((gh_ctx or {}).get('available_mcp_tools') or [])} read-only tool(s) discovered"
                    if isinstance(gh_ctx, dict)
                    else "Click 'Refresh live GitHub MCP' to verify"
                ),
            },
            {
                "Service": "Jira Integration / MCP",
                "Configured": "Yes" if jira_ready else "No",
                "Connected": "Yes" if jira_connected else "Not checked",
                "Verified": "Yes" if jira_verified else "Not verified",
                "Notes": (
                    f"Project {getattr(settings, 'jira_project_key', 'CP')}"
                    if jira_ready
                    else "Configure JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN"
                ),
            },
            {
                "Service": "Confluence MCP",
                "Configured": "Yes" if conf_configured else "No",
                "Connected": "Not checked",
                "Verified": "Not Implemented",
                "Notes": "Confluence MCP server exists in mcp/; dashboard verification not yet wired.",
            },
        ]
        st.markdown(rows_to_markdown_table(svc_rows))
        st.divider()
        render_github_mcp_details(repo_ctx)

    with t_llm:
        st.markdown("#### Configured LLM providers")
        fallback_raw = getattr(settings, "llm_fallback_providers", "") or ""
        fallbacks = [p.strip() for p in fallback_raw.split(",") if p.strip()]
        plan_verified = bool((ctx["planning_result"] or {}).get("plan"))

        l1, l2, l3 = st.columns(3)
        l1.metric("Primary provider", settings.llm_provider or "Not configured", border=True)
        l2.metric("Configured model", settings.llm_model or "Not configured", border=True)
        l3.metric("Fallback providers", ", ".join(fallbacks) if fallbacks else "None", border=True)

        provider_rows = [
            {
                "Role": "Primary",
                "Provider": settings.llm_provider or "Unset",
                "Model": settings.llm_model or "Unset",
                "Configured": "Yes" if bool(settings.llm_provider and settings.llm_model) else "No",
                "Verified in Session": "Yes (plan generated)" if plan_verified else "Not yet verified",
            }
        ]
        for fb in fallbacks:
            provider_rows.append(
                {
                    "Role": "Fallback",
                    "Provider": fb,
                    "Model": "Provider default",
                    "Configured": "Yes",
                    "Verified in Session": "Not checked",
                }
            )
        st.markdown(rows_to_markdown_table(provider_rows))


def render_stage_requirement(ctx: dict[str, Any]) -> None:
    """Stage 2: Requirement — Jira Ticket, Requirement Analysis, Acceptance Criteria, Testing Criteria."""
    result = ctx["planning_result"] or {}
    submitted_req = result.get("requirement") or {}
    jira_ticket = result.get("jira_ticket") or {}
    analysis = result.get("analysis") or {}
    metrics = result.get("execution_metrics") or {}
    jira_ready = ctx["jira_ready"]
    refresh_github_on_plan = ctx["refresh_github_on_plan"]

    t_jira, t_analysis, t_ac, t_tc = st.tabs(list(STAGE_BY_ID["requirement"].sub_tabs))

    with t_jira:
        if jira_ticket.get("key") or result.get("thread_id"):
            action_label = "Jira Ticket Created" if jira_ticket.get("created") else "Linked Jira Ticket"
            ticket_link = (
                f"[{jira_ticket['key']}]({jira_ticket['url']})"
                if jira_ticket.get("url")
                else (jira_ticket.get("key") or "Not linked")
            )
            st.info(
                f"**{action_label}:** {ticket_link} | "
                f"**Workflow Thread ID:** `{result.get('thread_id') or 'Unavailable'}`"
            )

        input_mode = (
            st.segmented_control(
                "Requirement source",
                options=["From Jira Ticket", "Manual Text Input"],
                default="From Jira Ticket",
                key="req_source_selector",
            )
            or "From Jira Ticket"
        )

        if input_mode == "From Jira Ticket":
            col_key, col_load = st.columns([2, 1], vertical_alignment="bottom")

            selected_key = ""
            if st.session_state.jira_issues:
                options = [
                    f"{item['key']} — ({item['issue_type']} | {item['status']}) {item['summary']}"
                    for item in st.session_state.jira_issues
                ]
                chosen = st.selectbox("Select an open Jira ticket", options=options, key="req_open_jira_select")
                selected_key = chosen.split(" — ", 1)[0].strip()

            with col_key:
                issue_key = (
                    st.text_input(
                        "Jira issue key",
                        value=selected_key or jira_ticket.get("key") or "CP-2",
                        placeholder="CP-2",
                        key="req_jira_key_input",
                    )
                    .strip()
                    .upper()
                )

            with col_load:
                if st.button("Load Open Jira Tickets", width="stretch", key="req_load_jira_btn"):
                    try:
                        with st.spinner("Fetching open Jira tickets..."):
                            res = requests.get(f"{API_BASE_URL}/planning/jira/issues", timeout=30)
                            res.raise_for_status()
                            st.session_state.jira_issues = res.json()
                        if not st.session_state.jira_issues:
                            st.info("No open Jira tickets found.")
                        else:
                            st.rerun()
                    except requests.RequestException as exc:
                        st.error(f"Could not load Jira tickets: {extract_error_detail(exc)}")

            col_preview, col_run = st.columns(2)
            preview_clicked = col_preview.button("Preview Jira Ticket", width="stretch", key="req_preview_btn")
            run_jira_clicked = col_run.button(
                "Fetch from Jira & Generate Plan",
                type="primary",
                width="stretch",
                key="req_fetch_plan_btn",
            )

            if preview_clicked:
                if not issue_key:
                    st.error("Enter a Jira issue key such as CP-2.")
                else:
                    try:
                        with st.spinner(f"Fetching {issue_key} from Jira..."):
                            res = requests.get(
                                f"{API_BASE_URL}/planning/jira/issues/{issue_key}",
                                timeout=30,
                            )
                            res.raise_for_status()
                            st.session_state.jira_preview = res.json()
                    except requests.RequestException as exc:
                        st.error(f"Failed to fetch {issue_key}: {extract_error_detail(exc)}")

            if st.session_state.jira_preview:
                preview = st.session_state.jira_preview
                with st.expander(f"Jira Preview: {preview.get('title', '')}", expanded=True):
                    st.markdown("**Description**")
                    st.write(preview.get("description", ""))
                    st.markdown("**Extracted acceptance criteria**")
                    display_list(preview.get("acceptance_criteria", []))
                    st.markdown("**Extracted testing criteria**")
                    display_list(preview.get("testing_criteria", []))

            if run_jira_clicked:
                if not issue_key:
                    st.error("Enter a Jira issue key such as CP-2.")
                else:
                    st.session_state.planning_result = None
                    try:
                        start_time = time.perf_counter()
                        with st.spinner(f"Fetching {issue_key} from Jira and running LangGraph agents..."):
                            response = requests.post(
                                f"{API_BASE_URL}/planning/from-jira/{issue_key}",
                                params={"refresh_github": refresh_github_on_plan},
                                timeout=600,
                            )
                            response.raise_for_status()
                            new_result = response.json()

                        ui_duration = time.perf_counter() - start_time
                        record_planning_result(new_result, ui_duration, issue_key)
                        st.session_state.active_stage = "plan"
                        st.session_state.stage_user_selected = True
                        st.success(f"Fetched {issue_key} from Jira and generated implementation plan!")
                        st.rerun()
                    except requests.Timeout:
                        st.error(
                            "The planning request timed out. "
                            "Check the configured LLM provider and FastAPI logs."
                        )
                    except requests.RequestException as exc:
                        st.error(f"FastAPI request failed: {extract_error_detail(exc)}")
                    except ValueError as exc:
                        st.error(f"Invalid JSON response: {exc}")
        else:
            with st.form("requirement_form"):
                title = st.text_input(
                    "Requirement title",
                    placeholder="Implement Pet Vaccination Record Tracking & Expiry Reminder Alerts",
                )
                description = st.text_area(
                    "Requirement description",
                    height=150,
                    placeholder="Describe the software requirement, business objective, and expected behavior...",
                )
                acceptance = st.text_area(
                    "Acceptance criteria (one per line)",
                    height=120,
                    placeholder="API accepts patient identifier\nAPI returns observations in JSON",
                )
                testing = st.text_area(
                    "Testing criteria (one per line)",
                    height=120,
                    placeholder="Verify valid input\nVerify invalid input\nVerify existing functionality",
                )

                jira_col1, jira_col2, jira_col3 = st.columns([2, 1, 1], vertical_alignment="bottom")
                with jira_col1:
                    create_jira = st.checkbox(
                        "Create Jira ticket automatically",
                        value=jira_ready,
                        help="Creates a Jira issue before running planning so this run can be tracked.",
                    )
                with jira_col2:
                    jira_project = (
                        st.text_input(
                            "Jira project key",
                            value=getattr(settings, "jira_project_key", "CP") or "CP",
                            placeholder="CP",
                        )
                        .strip()
                        .upper()
                    )
                with jira_col3:
                    jira_issue_type = st.text_input(
                        "Jira issue type",
                        value=getattr(settings, "jira_issue_type", "Task") or "Task",
                        placeholder="Task",
                    ).strip()

                submitted = st.form_submit_button(
                    "Analyze Requirement & Generate Plan",
                    type="primary",
                    width="stretch",
                )

            if submitted:
                if not title.strip() or not description.strip():
                    st.error("Requirement title and description are mandatory.")
                else:
                    payload = {
                        "title": title.strip(),
                        "description": description.strip(),
                        "acceptance_criteria": [
                            item.strip() for item in acceptance.splitlines() if item.strip()
                        ],
                        "testing_criteria": [
                            item.strip() for item in testing.splitlines() if item.strip()
                        ],
                        "create_jira_ticket": create_jira,
                        "jira_project_key": jira_project or None,
                        "jira_issue_type": jira_issue_type or None,
                    }
                    st.session_state.planning_result = None
                    try:
                        start_time = time.perf_counter()
                        spinner_msg = (
                            "Creating Jira ticket and running LangGraph agents..."
                            if create_jira
                            else "LangGraph agents are analyzing the requirement..."
                        )
                        with st.spinner(spinner_msg):
                            response = requests.post(
                                API_URL,
                                params={"refresh_github": refresh_github_on_plan},
                                json=payload,
                                timeout=600,
                            )
                            response.raise_for_status()
                            new_result = response.json()

                        ui_duration = time.perf_counter() - start_time
                        record_planning_result(new_result, ui_duration, title.strip())
                        st.session_state.active_stage = "plan"
                        st.session_state.stage_user_selected = True
                        st.rerun()
                    except requests.Timeout:
                        st.error(
                            "The planning request timed out. "
                            "Check the configured LLM provider and FastAPI logs."
                        )
                    except requests.RequestException as exc:
                        st.error(f"FastAPI request failed: {extract_error_detail(exc)}")
                    except ValueError as exc:
                        st.error(f"Invalid JSON response: {exc}")

    with t_analysis:
        if not analysis:
            st.info("No requirement analysis available yet. Fetch a Jira ticket or submit a requirement.")
        else:
            m1, m2, m3 = st.columns(3)
            m1.metric("Functional requirements", len(analysis.get("functional_requirements") or []), border=True)
            m2.metric("Non-functional requirements", len(analysis.get("non_functional_requirements") or []), border=True)
            m3.metric("Analysis duration", seconds(metrics.get("requirement_analysis_seconds")), border=True)

            st.markdown("#### Requirement summary")
            st.write(analysis.get("summary", ""))

            col_fr, col_nfr = st.columns(2)
            with col_fr:
                st.markdown("#### Functional requirements")
                display_list(analysis.get("functional_requirements") or [])
                st.markdown("#### Assumptions")
                display_list(analysis.get("assumptions") or [])
            with col_nfr:
                st.markdown("#### Non-functional requirements")
                display_list(analysis.get("non_functional_requirements") or [])
                st.markdown("#### Ambiguities & clarification questions")
                display_list(
                    (analysis.get("ambiguities") or [])
                    + (analysis.get("clarification_questions") or [])
                )

            st.download_button(
                label="Download requirement analysis (JSON)",
                data=json.dumps({"requirement": submitted_req, "analysis": analysis}, indent=2, ensure_ascii=False),
                file_name="requirement_analysis.json",
                mime="application/json",
                key="dl_req_analysis",
            )

    with t_ac:
        if submitted_req:
            with st.container(border=True):
                jira_k_lbl = jira_ticket.get("key") or "Manual Requirement"
                jira_st_lbl = jira_ticket.get("status") or "Not fetched"
                sdlc_st_lbl = str((ctx["execution_run"] or {}).get("status") or "planning").replace("_", " ").title()
                st.markdown(
                    f'<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:6px;">'
                    f'<span style="font-size:1.02rem;font-weight:700;">{html.escape(str(jira_k_lbl))} — {html.escape(str(submitted_req.get("title", "Requirement")))}</span>'
                    f'<span style="display:inline-flex;gap:6px;flex-wrap:wrap;">'
                    f'{status_pill_html("configured", custom_label=f"Jira: {jira_st_lbl}")}'
                    f'{status_pill_html(sdlc_st_lbl, custom_label=f"SDLC: {sdlc_st_lbl}")}'
                    f"</span></div>",
                    unsafe_allow_html=True,
                )
                st.caption("Original requirement content (separated from AI-generated analysis in the Requirement Analysis tab).")
                st.write(submitted_req.get("description", ""))
            st.markdown("#### Numbered Acceptance Criteria Checklist")
            ac_items = submitted_req.get("acceptance_criteria") or []
            if ac_items:
                ac_rows = [
                    [f"<code>AC{idx}</code>", html.escape(str(ac)), status_pill_html("verified", custom_label="Captured")]
                    for idx, ac in enumerate(ac_items, start=1)
                ]
                st.markdown(_styled_html_table(["ID", "Acceptance Criterion", "Status"], ac_rows), unsafe_allow_html=True)
            else:
                render_empty_state("No Acceptance Criteria Supplied", "Add acceptance criteria in Jira or manual input.", icon="○")
        elif st.session_state.jira_preview:
            st.markdown("#### Acceptance criteria (from Jira preview)")
            display_list(st.session_state.jira_preview.get("acceptance_criteria") or [])
        else:
            render_empty_state("No Requirement Loaded", "Submit or preview a Jira ticket in the Jira Ticket tab to inspect acceptance criteria.", icon="○")

    with t_tc:
        exact_tc = (
            submitted_req.get("testing_criteria")
            or (st.session_state.jira_preview or {}).get("testing_criteria")
            or []
        )
        st.markdown("#### Exact testing criteria (from Jira / requirement)")
        if exact_tc:
            for idx, tc in enumerate(exact_tc, start=1):
                st.markdown(f"- **TC{idx}:** {tc}")
        else:
            st.caption("No explicit testing criteria supplied.")

        if analysis:
            st.markdown("#### Analyzed testing requirements")
            display_list(analysis.get("testing_requirements") or [])
            st.markdown("#### Identified testing gaps")
            display_list(analysis.get("testing_gaps") or [])


def render_stage_plan(ctx: dict[str, Any]) -> None:
    """Stage 3: Plan — Task Breakdown, Implementation Plan, Repo-Aware Validation, Human Approval."""
    result = ctx["planning_result"]
    repo_ctx = ctx["repo_ctx"]
    target_repo_display = ctx["target_repo_display"]

    if result is None:
        st.info("No implementation plan generated yet. Complete Stage 2 (Requirement) to generate a plan.")
        return

    submitted_req = result.get("requirement", {})
    jira_ticket = result.get("jira_ticket") or {}
    breakdown = result.get("breakdown", {})
    plan = result.get("plan", {})
    metrics = result.get("execution_metrics", {})

    t_tasks, t_plan, t_repo_val, t_approval = st.tabs(list(STAGE_BY_ID["plan"].sub_tabs))

    with t_tasks:
        tasks = breakdown.get("tasks", [])
        c1, c2, c3 = st.columns(3)
        c1.metric("Total development tasks", len(tasks), border=True)
        c2.metric("Task breakdown duration", seconds(metrics.get("task_breakdown_seconds")), border=True)
        c3.metric("Backend planning total", seconds(metrics.get("total_execution_seconds")), border=True)

        if not tasks:
            st.caption("No development tasks recorded in this plan.")
        for task in tasks:
            task_id = task.get("task_id", "")
            task_title = task.get("title", "")
            with st.expander(f"{task_id} — {task_title}", expanded=True):
                st.write(task.get("description", ""))
                dependencies = task.get("dependencies", [])
                st.write("**Dependencies:**", ", ".join(dependencies) if dependencies else "None")

    with t_plan:
        st.markdown("#### Technical approach")
        st.write(plan.get("technical_approach", ""))

        sections = [
            ("Architecture changes", "architecture_changes"),
            ("Implementation steps", "implementation_steps"),
            ("Testing strategy", "testing_strategy"),
            ("Security considerations", "security_considerations"),
            ("Technical risks", "risks"),
        ]
        for heading, key in sections:
            st.markdown(f"#### {heading}")
            display_list(plan.get(key, []))

        analysis_seconds = float(metrics.get("requirement_analysis_seconds", 0) or 0)
        repo_context_seconds = float(metrics.get("repository_context_seconds", 0) or 0)
        breakdown_seconds = float(metrics.get("task_breakdown_seconds", 0) or 0)
        planning_seconds = float(metrics.get("implementation_planning_seconds", 0) or 0)

        with st.expander("Planning agent execution timing & raw plan JSON", expanded=False):
            st.echarts_chart(
                {
                    "tooltip": {"trigger": "axis", "formatter": "{b}: {c}s"},
                    "xAxis": {
                        "type": "category",
                        "data": [
                            "Requirement Analysis",
                            "Repository Context",
                            "Task Breakdown",
                            "Implementation Planning",
                        ],
                    },
                    "yAxis": {"type": "value", "name": "Seconds"},
                    "series": [
                        {
                            "type": "bar",
                            "data": [
                                analysis_seconds,
                                repo_context_seconds,
                                breakdown_seconds,
                                planning_seconds,
                            ],
                            "label": {"show": True, "position": "top", "formatter": "{c}s"},
                        }
                    ],
                },
                alt="Duration in seconds for Requirement Analysis, Repository Context, Task Breakdown, and Implementation Planning",
            )
            st.json(result)

        st.download_button(
            label="Download Implementation Plan (JSON)",
            data=json.dumps(result, indent=2, ensure_ascii=False),
            file_name="implementation_plan.json",
            mime="application/json",
            key="dl_impl_plan_json",
        )

    with t_repo_val:
        st.markdown("#### Repository-aware plan validation")
        if not isinstance(repo_ctx, dict) or not repo_ctx:
            st.info(
                "Repository Knowledge Base context is not attached to this plan yet. "
                "Load the Repository KB from Stage 1 (Start) to verify file references and build commands."
            )
        else:
            rel_src = repo_ctx.get("relevant_source_files") or []
            rel_tests = repo_ctx.get("relevant_test_files") or []
            plan_text = json.dumps(plan).lower()
            referenced_src = [f for f in rel_src if os.path.basename(f).lower() in plan_text]
            referenced_tests = [f for f in rel_tests if os.path.basename(f).lower() in plan_text]

            v1, v2, v3, v4 = st.columns(4)
            v1.metric("Repository Context", seconds(metrics.get("repository_context_seconds")), border=True)
            v2.metric("Relevant Source Files", len(rel_src), border=True)
            v3.metric("Referenced in Plan", len(referenced_src), border=True)
            v4.metric("Relevant Test Files", len(rel_tests), border=True)

            st.caption(
                f"Validated against KB commit `{str(repo_ctx.get('baseline_commit') or 'unknown')[:12]}` "
                f"({int(repo_ctx.get('total_files_indexed') or 0)} indexed files; {len(referenced_tests)} test file(s) referenced)."
            )
            render_repository_kb_details(repo_ctx)
            if isinstance(repo_ctx.get("github_context"), dict):
                st.divider()
                st.markdown("#### GitHub MCP Context")
                render_github_mcp_details(repo_ctx)

    with t_approval:
        approval = result.get("approval")
        if not isinstance(approval, dict):
            approval = {}
        approval_status = approval.get("status", "not_requested")
        thread_id = result.get("thread_id")
        thread_id_is_valid = isinstance(thread_id, str) and bool(thread_id.strip())
        gate_cls = (
            "sdlc-gate-header gate-approved"
            if approval_status == "approved"
            else ("sdlc-gate-header gate-rejected" if approval_status == "rejected" else "sdlc-gate-header")
        )
        st.markdown(
            f'<div class="{gate_cls}">'
            f'<div><strong>HITL 1 — Implementation Plan Approval Gate</strong>'
            f'<div style="font-size:0.78rem;opacity:0.8;">Jira: <code>{html.escape(str(jira_ticket.get("key") or "Not linked"))}</code>'
            f' · Revisions: <code>{int(approval.get("revision_count", 0))}</code>'
            f' · Requested: <code>{html.escape(str(approval.get("requested_at") or "Not available")[:19])}</code></div></div>'
            f"{status_pill_html(approval_status)}"
            f"</div>",
            unsafe_allow_html=True,
        )
        if approval.get("decided_at"):
            st.caption(f"Decided at: `{approval['decided_at']}`")
        approval_reviewer = approval.get("reviewer")
        reviewer_suffix = f" by {approval_reviewer}" if approval_reviewer else ""

        if approval_status == "pending" and thread_id_is_valid:
            reviewer_key = f"approval_reviewer_{thread_id}"
            comments_key = f"approval_comments_{thread_id}"
            reviewer = st.text_input("Reviewer name", key=reviewer_key)
            review_comments = st.text_area(
                "Review comments",
                key=comments_key,
                placeholder="Optional for approval or rejection; required for a revision request.",
            )

            go_col, revise_col, no_go_col = st.columns(3)
            go_clicked = go_col.button(
                "GO — Approve",
                type="primary",
                key=f"approval_go_{thread_id}",
                width="stretch",
            )
            revise_clicked = revise_col.button(
                "Request Revision",
                key=f"approval_revise_{thread_id}",
                width="stretch",
            )
            no_go_clicked = no_go_col.button(
                "NO GO — Reject",
                key=f"approval_reject_{thread_id}",
                width="stretch",
            )

            selected_decision = (
                "approve"
                if go_clicked
                else "revise"
                if revise_clicked
                else "reject"
                if no_go_clicked
                else None
            )

            if selected_decision == "revise" and not review_comments.strip():
                st.error("Enter review comments before requesting a revision.")
            elif selected_decision:
                request_payload = {
                    "decision": selected_decision,
                    "feedback": review_comments.strip(),
                    "reviewer": reviewer.strip() or None,
                }
                approval_url = (
                    f"{API_BASE_URL}/planning/"
                    f"{requests.utils.quote(thread_id.strip(), safe='')}/approval"
                )
                try:
                    with st.spinner("Recording your plan review..."):
                        response = requests.post(
                            approval_url,
                            json=request_payload,
                            timeout=60,
                        )
                        response.raise_for_status()
                        updated_approval = parse_approval_response(response, thread_id)
                        expected_status = {
                            "approve": "approved",
                            "reject": "rejected",
                            "revise": "revision_requested",
                        }[selected_decision]
                        if updated_approval["status"] != expected_status:
                            raise ValueError(
                                "FastAPI returned an approval status that does not "
                                "match the submitted decision."
                            )

                    updated_result = dict(result)
                    updated_result["thread_id"] = thread_id
                    updated_result["approval"] = updated_approval
                    st.session_state.planning_result = updated_result
                    st.rerun()
                except requests.Timeout:
                    st.error(
                        "The approval request timed out. Its outcome is unconfirmed; "
                        "check FastAPI logs before retrying."
                    )
                except requests.RequestException as exc:
                    st.error(approval_error_message(exc))
                except (TypeError, ValueError) as exc:
                    st.error(str(exc))
        elif approval_status == "pending":
            st.warning(
                "This plan is pending approval but has no valid thread ID. "
                "Generate a new implementation plan to create an approval checkpoint."
            )
        elif approval_status == "approved":
            st.success(f"Plan approved{reviewer_suffix}.")
            if approval.get("feedback"):
                st.write("**Review comments:**", approval["feedback"])

            st.divider()
            st.markdown("#### Automated Enterprise SDLC Execution (GO)")
            plan_digest = compute_plan_digest(submitted_req, plan, breakdown)
            default_jira = jira_ticket.get("key") or ""
            if not default_jira and isinstance(submitted_req.get("title"), str) and ":" in submitted_req["title"]:
                default_jira = submitted_req["title"].split(":", 1)[0].strip().upper()

            st.caption(
                f"Approved Plan Digest: `{plan_digest[:16]}...` — Clicking GO creates a Jira-based feature "
                "branch on the configured target repository and runs the automated post-GO SDLC pipeline."
            )

            with st.expander("Target Application Repository & Publication Authorization", expanded=True):
                cfg_c1, cfg_c2, cfg_c_runner = st.columns([1.2, 2, 1])
                go_jira_key = (
                    cfg_c1.text_input(
                        "Jira Issue Key (for feature branch)",
                        value=default_jira,
                        placeholder="CP-4",
                        key=f"go_jira_{plan_digest[:10]}",
                    )
                    .strip()
                    .upper()
                )
                repo_preset = cfg_c2.selectbox(
                    "Target Application Repository",
                    options=[
                        "repos/petclinic-python",
                        "repos/spring-petclinic",
                        "Custom path...",
                    ],
                    index=1 if target_repo_display == "repos/spring-petclinic" else 0,
                    key=f"go_repo_preset_{plan_digest[:10]}",
                )
                go_test_runner = cfg_c_runner.selectbox(
                    "Build / Test Runner",
                    options=["auto", "gradle", "maven", "pytest"],
                    index=0,
                    key=f"go_runner_{plan_digest[:10]}",
                )
                go_target_path = (
                    st.text_input(
                        "Custom Target Repository Local Path",
                        value=target_repo_display,
                        key=f"go_repo_path_{plan_digest[:10]}",
                    ).strip()
                    if repo_preset == "Custom path..."
                    else repo_preset
                )
                cfg_c3, cfg_c4, cfg_c5 = st.columns(3)
                go_target_url = cfg_c3.text_input(
                    "Target Repository URL (optional)",
                    value=getattr(settings, "target_repo_url", "") or "",
                    key=f"go_repo_url_{plan_digest[:10]}",
                ).strip()
                go_base_branch = cfg_c4.text_input(
                    "Target Base Branch",
                    value=getattr(settings, "target_repo_base_branch", "main") or "main",
                    key=f"go_base_branch_{plan_digest[:10]}",
                ).strip()
                go_branch_tpl = cfg_c5.text_input(
                    "Feature Branch Template",
                    value=getattr(settings, "target_branch_template", "feature/{jira_issue_key}")
                    or "feature/{jira_issue_key}",
                    key=f"go_branch_tpl_{plan_digest[:10]}",
                ).strip()

                auth_c1, auth_c2, auth_c3, auth_c4 = st.columns(4)
                go_auth_push = auth_c1.checkbox("Authorize Git Push", value=False, key=f"go_auth_push_{plan_digest[:10]}")
                go_auth_pr = auth_c2.checkbox("Authorize PR Creation", value=False, key=f"go_auth_pr_{plan_digest[:10]}")
                go_auth_rev = auth_c3.checkbox("Authorize AI PR Comments", value=False, key=f"go_auth_rev_{plan_digest[:10]}")
                go_auth_dev = auth_c4.checkbox("Authorize DEV Validation", value=False, key=f"go_auth_dev_{plan_digest[:10]}")

                dev_c1, dev_c2, dev_c3 = st.columns([1.4, 1.4, 0.9])
                go_skip_testing = dev_c1.checkbox(
                    "Skip Testing Agent (diagnostic only — enabled by default)",
                    value=False,
                    key=f"go_skip_testing_{plan_digest[:10]}",
                )
                go_skip_validation = dev_c2.checkbox(
                    "Skip Validation Agent (diagnostic only — enabled by default)",
                    value=False,
                    key=f"go_skip_validation_{plan_digest[:10]}",
                )
                go_max_corr = dev_c3.number_input(
                    "Max pre-PR retries",
                    min_value=0,
                    max_value=6,
                    value=3,
                    step=1,
                    key=f"go_max_corr_{plan_digest[:10]}",
                )
                tm_c1, ci_c1, ci_c2 = st.columns([1.4, 1.6, 0.8])
                _default_tm = getattr(settings, "testing_mode", "basic") or "basic"
                _tm_options = ["basic", "standard", "full"]
                go_testing_mode = tm_c1.selectbox(
                    "Local Testing Mode",
                    options=_tm_options,
                    index=_tm_options.index(_default_tm) if _default_tm in _tm_options else 0,
                    format_func=lambda m: {
                        "basic": "Basic Testing — Default",
                        "standard": "Standard Testing",
                        "full": "Full Regression Testing",
                    }[m],
                    key=f"go_testing_mode_{plan_digest[:10]}",
                )
                go_ci_rem_mode = ci_c1.selectbox(
                    "CI Failure Remediation Mode",
                    options=["user_triggered", "automatic"],
                    index=0,
                    format_func=lambda m: (
                        "User-triggered (click 'Fix CI Issues' — default)"
                        if m == "user_triggered"
                        else "Automatic remediation for correctable CI failures"
                    ),
                    key=f"go_ci_rem_mode_{plan_digest[:10]}",
                )
                go_max_ci_rem = ci_c2.number_input(
                    "Max CI remediation attempts",
                    min_value=1,
                    max_value=10,
                    value=3,
                    step=1,
                    key=f"go_max_ci_rem_{plan_digest[:10]}",
                )
                if go_skip_testing or go_skip_validation:
                    st.warning(
                        "**Diagnostic execution mode selected:** Skipped local gates will be marked "
                        "`SKIPPED` (grey) and must be verified through GitHub PR CI before final delivery."
                    )
                else:
                    st.caption(
                        "**Normal execution mode:** Testing Agent and Validation Agent will execute "
                        "automatically after Code and Test Integration."
                    )

            existing_exec_id = st.session_state.launched_plan_digests.get(plan_digest)
            active_run_obj = st.session_state.active_execution_run or {}
            active_run_skipped_testing = bool(
                active_run_obj.get("skip_testing")
                if "skip_testing" in active_run_obj
                else active_run_obj.get("skip_testing_and_validation")
            )
            can_supersede_skipped = (
                bool(active_run_obj.get("run_id"))
                and active_run_skipped_testing
                and (not go_skip_testing)
                and active_run_obj.get("status") in {"awaiting_human_approval", "awaiting_authorization"}
            )
            go_disabled = (
                bool(existing_exec_id)
                and (
                    active_run_obj.get("status")
                    in {"queued", "running", "awaiting_authorization", "awaiting_human_approval"}
                )
                and not can_supersede_skipped
            )
            go_btn_label = (
                "GO — Cancel Old Skipped Run & Start Fresh Execution (Testing Enabled)"
                if can_supersede_skipped
                else "GO — Execute Automated Enterprise SDLC Workflow"
            )

            if st.button(
                go_btn_label,
                type="primary",
                disabled=go_disabled,
                key=f"go_execute_{plan_digest[:12]}",
                width="stretch",
            ):
                if not go_jira_key:
                    st.error("Enter a valid Jira issue key (e.g., CP-4) before clicking GO.")
                else:
                    exec_payload = {
                        "planning_result": result,
                        "plan_digest": plan_digest,
                        "jira_issue_key": go_jira_key,
                        "jira_issue_url": jira_ticket.get("url"),
                        "target_repo": {
                            "local_path": go_target_path,
                            "repo_url": go_target_url,
                            "base_branch": go_base_branch or "main",
                            "branch_naming_template": go_branch_tpl or "feature/{jira_issue_key}",
                            "test_runner": go_test_runner,
                        },
                        "authorization": {
                            "authorize_branch_push": go_auth_push,
                            "authorize_pr_creation": go_auth_pr,
                            "authorize_pr_review_comments": go_auth_rev,
                            "authorize_dev_validation": go_auth_dev,
                            "authorized_by": approval.get("reviewer") or "operator",
                        },
                        "max_correction_attempts": int(go_max_corr),
                        "continue_on_test_validation_failure": False,
                        "skip_testing": bool(go_skip_testing),
                        "skip_validation": bool(go_skip_validation),
                        "skip_testing_and_validation": bool(go_skip_testing and go_skip_validation),
                        "testing_mode": go_testing_mode,
                        "supersede_skipped_run": bool(not go_skip_testing),
                        "ci_remediation_mode": go_ci_rem_mode,
                        "max_ci_remediation_attempts": int(go_max_ci_rem),
                        "async_execution": True,
                    }
                    try:
                        with st.spinner(f"Starting automated SDLC execution for {go_jira_key}..."):
                            resp = requests.post(
                                f"{API_BASE_URL}/executions/start",
                                json=exec_payload,
                                timeout=60,
                            )
                            resp.raise_for_status()
                            start_data = resp.json()
                        run_obj = start_data.get("run") or {}
                        run_id = start_data.get("run_id") or run_obj.get("run_id")
                        created_new = start_data.get("created_new", True)
                        st.session_state.active_execution_run = run_obj
                        st.session_state.active_execution_id = run_id
                        if run_id:
                            st.session_state.launched_plan_digests[plan_digest] = run_id
                            st.query_params["run_id"] = str(run_id)
                        st.session_state.active_stage = "implementation"
                        st.session_state.stage_user_selected = True
                        if created_new:
                            st.success(f"Automated SDLC execution started: `{run_id}`")
                        else:
                            st.info(f"Resumed existing execution run `{run_id}`.")
                        st.rerun()
                    except requests.RequestException as exc:
                        st.error(f"Could not start execution: {extract_error_detail(exc)}")
        elif approval_status == "rejected":
            st.warning(f"Plan rejected{reviewer_suffix}.")
            if approval.get("feedback"):
                st.write("**Review comments:**", approval["feedback"])
        elif approval_status == "revision_requested":
            st.info(
                f"Revision requested{reviewer_suffix}. "
                "Automatic plan regeneration is not available yet."
            )
            if approval.get("feedback"):
                st.write("**Revision feedback:**", approval["feedback"])
        else:
            st.info(
                "This result has no active approval checkpoint (for example, it may "
                "pre-date approval support). Generate a new plan to request approval."
            )


def render_stage_implementation(ctx: dict[str, Any]) -> None:
    """Stage 4: Implementation — Repo Context, Code Gen, Modified Files, Git Diff, Execution Metrics."""
    run = ctx["execution_run"] or {}
    repo_ctx = ctx["repo_ctx"]
    plan = (ctx["planning_result"] or {}).get("plan") or {}
    bw = run.get("branch_workspace") or {}
    coding_out = run.get("coding_output") or {}
    tc_out = run.get("testcase_output") or {}
    integ = run.get("integration_result") or {}
    stages = run.get("stages") or []
    metrics = run.get("metrics") or {}
    events = run.get("events") or []

    c_stage = next((s for s in stages if s.get("stage") == "coding_agent"), {})
    tc_stage = next((s for s in stages if s.get("stage") == "test_case_agent"), {})

    t_ctx, t_gen, t_files, t_diff, t_metrics = st.tabs(list(STAGE_BY_ID["implementation"].sub_tabs))

    with t_ctx:
        if plan:
            st.markdown("#### Approved implementation steps")
            display_list(plan.get("implementation_steps") or [])
            st.divider()
        render_repository_kb_details(repo_ctx)

    with t_gen:
        if not run:
            st.info("Code generation has not started yet. Approve the plan and click GO in Stage 3 (Plan).")
        else:
            w1, w2, w3, w4 = st.columns(4)
            w1.metric("Feature branch", str(bw.get("feature_branch") or "Pending"), border=True)
            w2.metric("Base commit", str(bw.get("base_commit_sha") or "-")[:10], border=True)
            w3.metric("Head commit", str(run.get("current_commit_sha") or "-")[:10], border=True)
            w4.metric("Integration", "Clean" if integ.get("succeeded") else "Pending", border=True)

            if bw.get("feature_worktree_path") or coding_out.get("workspace_path"):
                st.caption(
                    f"Isolated workspace: `{coding_out.get('workspace_path') or bw.get('feature_worktree_path')}`"
                )

            p1, p2 = st.columns(2)
            with p1, st.container(border=True):
                st.markdown(
                    f"**Coding Agent:** {render_status_pill_html(c_stage.get('status', 'pending'))}",
                    unsafe_allow_html=True,
                )
                st.caption(
                    f"Provider/Model: {coding_out.get('provider') or c_stage.get('provider') or 'Unavailable'} / "
                    f"{coding_out.get('model') or c_stage.get('model') or 'Unavailable'} | "
                    f"Duration: {format_duration_or_unavailable(c_stage.get('duration_seconds'))}"
                )
                if coding_out.get("decisions"):
                    st.markdown("**Implementation decisions**")
                    display_list(coding_out["decisions"])
                if c_stage.get("error"):
                    st.error(c_stage["error"])
            with p2, st.container(border=True):
                st.markdown(
                    f"**Parallel Test Case Agent:** {render_status_pill_html(tc_stage.get('status', 'pending'))}",
                    unsafe_allow_html=True,
                )
                st.caption(
                    f"Framework: {tc_out.get('test_framework') or 'Unavailable'} | "
                    f"Duration: {format_duration_or_unavailable(tc_stage.get('duration_seconds'))}"
                )
                if tc_out.get("decisions"):
                    st.markdown("**Test generation decisions**")
                    display_list(tc_out["decisions"])
                if tc_stage.get("error"):
                    st.error(tc_stage["error"])

            impl_events = [
                e for e in events if e.get("stage") in {"git_branch_creation", "coding_agent", "code_test_integration", "parallel_development"}
            ][-12:]
            if impl_events:
                with st.expander(f"Implementation logs ({len(impl_events)} recent events)", expanded=False):
                    st.markdown(
                        rows_to_markdown_table(
                            [
                                {
                                    "Time": str(ev.get("timestamp", ""))[:19],
                                    "Stage": ev.get("stage", ""),
                                    "Message": ev.get("message", ""),
                                }
                                for ev in reversed(impl_events)
                            ]
                        )
                    )

    with t_files:
        mod_files = coding_out.get("modified_files") or []
        cre_files = coding_out.get("created_files") or []
        del_files = coding_out.get("deleted_files") or []
        all_integrated = integ.get("integrated_files") or []
        raw_diff_for_counts = integ.get("unified_diff") or coding_out.get("unified_diff") or ""
        lines_added, lines_removed = count_diff_line_changes(raw_diff_for_counts)

        if not (mod_files or cre_files or del_files or all_integrated):
            render_empty_state(
                "No Modified or Created Source Files Yet",
                "Changed application and test files appear here once Coding Agent and Test Case Agent complete.",
                icon="○",
            )
        else:
            f1, f2, f3, f4, f5 = st.columns(5)
            f1.metric("Modified", len(mod_files), border=True)
            f2.metric("Created", len(cre_files), border=True)
            f3.metric("Deleted", len(del_files), border=True)
            f4.metric("Integrated total", len(all_integrated), border=True)
            f5.metric("Line delta", f"+{lines_added} / -{lines_removed}", border=True)

            display_list([f"`{f}`" for f in (all_integrated or [*mod_files, *cre_files])])

            diff_map = _parse_unified_diff_by_file(raw_diff_for_counts)
            if diff_map:
                selected_file = st.selectbox(
                    "Inspect before & after source excerpt",
                    options=list(diff_map.keys()),
                    key="impl_before_after_file",
                )
                before_src, after_src = diff_map[selected_file]
                b_col, a_col = st.columns(2)
                with b_col:
                    st.markdown("**Before (diff context)**")
                    st.code(before_src[:12000] or "(new file)", language="text")
                with a_col:
                    st.markdown("**After (diff context)**")
                    st.code(after_src[:12000] or "(deleted file)", language="text")

    with t_diff:
        diff_text = integ.get("unified_diff") or coding_out.get("unified_diff") or ""
        if diff_text:
            render_enhanced_git_diff_viewer(diff_text, key_prefix="s4_diff")
            st.download_button(
                label="Download unified diff (.diff)",
                data=diff_text,
                file_name=f"{run.get('jira_issue_key') or 'changes'}.diff",
                mime="text/plain",
                key="dl_impl_diff",
            )
        else:
            render_empty_state(
                "No Unified Git Diff Available Yet",
                "Unified Git diff appears after code generation and integration complete.",
                icon="○",
            )

    with t_metrics:
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Model", str(coding_out.get("model") or c_stage.get("model") or "Unavailable"), border=True)
        m2.metric("Coding duration", format_duration_or_unavailable(c_stage.get("duration_seconds")), border=True)
        m3.metric(
            "Tokens (In / Out)",
            f"{format_int_or_unavailable(c_stage.get('prompt_tokens'))} / {format_int_or_unavailable(c_stage.get('completion_tokens'))}",
            border=True,
        )
        m4.metric("Provider cost", format_cost_or_unavailable(metrics.get("provider_cost_usd")), border=True)

        p1, p2 = st.columns(2)
        p1.metric("Parallel wall time", format_duration_or_unavailable(metrics.get("parallel_wall_seconds")), border=True)
        p2.metric("Parallel overlap", format_duration_or_unavailable(metrics.get("parallel_overlap_seconds")), border=True)

        if events:
            with st.expander(f"Implementation Agent Activity Timeline ({len(events)} run events)", expanded=False):
                render_agent_activity_timeline(events, key_prefix="s4_timeline", title=None)

        if run:
            st.download_button(
                label="Download implementation artifact (JSON)",
                data=json.dumps(
                    {
                        "branch_workspace": bw,
                        "coding_output": coding_out,
                        "integration_result": integ,
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                file_name="implementation_stage_output.json",
                mime="application/json",
                key="dl_impl_json",
            )


def render_stage_testing(ctx: dict[str, Any]) -> None:
    """Stage 5: Testing — Test Cases, Test Execution, Regression Testing, Coverage, Execution Logs."""
    run = ctx["execution_run"] or {}
    submitted_req = (ctx["planning_result"] or {}).get("requirement") or {}
    tc_out = run.get("testcase_output") or {}
    test_ev = run.get("testing_evidence") or {}
    stages = run.get("stages") or []
    events = run.get("events") or []
    ci = run.get("ci_record") or {}

    t_stage_rec = next((s for s in stages if s.get("stage") == "testing_agent"), {})

    t_cases, t_exec, t_reg, t_cov, t_logs = st.tabs(list(STAGE_BY_ID["testing"].sub_tabs))

    with t_cases:
        st.markdown("#### Required Jira testing criteria (exact identifiers preserved)")
        req_tc = submitted_req.get("testing_criteria") or []
        if req_tc:
            for idx, item in enumerate(req_tc, start=1):
                st.markdown(f"- **TC{idx}:** {item}")
        else:
            st.caption("No explicit testing criteria recorded on the requirement.")

        st.divider()
        st.markdown("#### Generated test artifacts")
        gen_files = test_ev.get("generated_test_files") or (
            (tc_out.get("created_files") or []) + (tc_out.get("modified_files") or [])
        )
        if gen_files:
            st.write(f"**Framework:** `{tc_out.get('test_framework') or test_ev.get('adapter') or 'Unavailable'}`")
            display_list([f"`{f}`" for f in gen_files])
            if tc_out.get("requirement_mapping"):
                with st.expander("Requirement-to-test mapping", expanded=False):
                    st.json(tc_out["requirement_mapping"])
        else:
            st.info("No generated test files recorded yet.")

    with t_exec:
        skip_testing_flag = bool(
            run.get("skip_testing")
            if "skip_testing" in run
            else run.get("skip_testing_and_validation")
        )
        if skip_testing_flag or t_stage_rec.get("status") == "skipped":
            old_run_id = str(run.get("run_id") or "")
            st.warning(
                f"Execution `{old_run_id}` previously ran with local Testing skipped "
                "(`skip_testing=true`), so Stage 5 shows **Degraded** for this historical run. "
                "Choose **Resume Execution** to re-enable Testing on this run, or **Cancel & Start Fresh** for a clean run."
            )
            if old_run_id:
                _render_recovery_action_panel(
                    owner_run_id=old_run_id,
                    fallback_jira=str(run.get("jira_issue_key") or "-"),
                    fallback_branch=str((run.get("branch_workspace") or {}).get("feature_branch") or "-"),
                    fallback_reason=str(run.get("failure_reason") or ""),
                    planning_result=ctx.get("planning_result"),
                    key_prefix="stage5_skipped",
                )
        elif str(run.get("status") or "").lower() in {"interrupted", "failed", "blocked"} and str(
            t_stage_rec.get("status") or ""
        ).lower() in {"interrupted", "failed", "blocked"}:
            interrupted_id = str(run.get("run_id") or "")
            if interrupted_id:
                _render_recovery_action_panel(
                    owner_run_id=interrupted_id,
                    fallback_jira=str(run.get("jira_issue_key") or "-"),
                    fallback_branch=str((run.get("branch_workspace") or {}).get("feature_branch") or "-"),
                    fallback_reason=str(run.get("failure_reason") or ""),
                    planning_result=ctx.get("planning_result"),
                    key_prefix="stage5_interrupted",
                )
        if not test_ev and not t_stage_rec:
            st.info("Testing Agent has not executed yet. It runs automatically after Code and Test Integration.")
        else:
            stage_live_status = str(t_stage_rec.get("status") or "").lower()
            t_status = (
                stage_live_status
                if stage_live_status in {"running", "retrying"}
                else (test_ev.get("execution_status") or stage_live_status or "pending")
            )
            jira_lbl = test_ev.get("jira_issue_key") or run.get("jira_issue_key") or "-"
            phase_lbl = (
                f"retesting (attempt {t_stage_rec.get('attempt', 1)})"
                if stage_live_status in {"running", "retrying"}
                else (test_ev.get("current_testing_phase") or stage_live_status or "-")
            )
            corr_cnt = max(
                int(test_ev.get("correction_attempt_count") or 0),
                len(run.get("correction_history") or []),
            )
            max_corr_budget = int(run.get("max_correction_attempts") or 3)
            live_activity = (
                str(t_stage_rec.get("current_activity") or "").strip()
                or str(test_ev.get("testing_activity_status") or "").strip()
                or (
                    "Testing Passed"
                    if t_status == "passed"
                    else (
                        "Build Failed"
                        if test_ev.get("build_failed_before_tests")
                        else ("Testing Failed" if t_status in {"failed", "blocked"} else "Build Running")
                    )
                )
            )
            sel_mode = str(test_ev.get("testing_mode") or run.get("testing_mode") or "basic").upper()
            eff_mode = str(test_ev.get("effective_testing_mode") or sel_mode).upper()
            mode_badge = f"{sel_mode} → {eff_mode} (broadened)" if test_ev.get("scope_broadened") else sel_mode
            st.markdown(
                f"**Jira:** `{jira_lbl}` &nbsp;|&nbsp; "
                f"**Status:** {render_status_pill_html(t_status)} &nbsp;|&nbsp; "
                f"**Activity:** `{live_activity}` &nbsp;|&nbsp; "
                f"**Mode:** `{mode_badge}` &nbsp;|&nbsp; "
                f"**Framework:** `{test_ev.get('adapter') or 'Unavailable'}` &nbsp;|&nbsp; "
                f"**Phase:** `{phase_lbl}` &nbsp;|&nbsp; "
                f"**Exit Code:** `{test_ev.get('exit_code') if test_ev.get('exit_code') is not None else 'Unavailable'}` &nbsp;|&nbsp; "
                f"**Classification:** `{test_ev.get('failure_classification') or 'none'}` &nbsp;|&nbsp; "
                f"**Corrections:** `{corr_cnt}/{max_corr_budget}`",
                unsafe_allow_html=True,
            )
            if test_ev.get("build_failed_before_tests"):
                not_exec_cnt = int(test_ev.get("not_executed_tests_count") or 0)
                st.warning(
                    f"Build failed before tests could execute. **{not_exec_cnt}** test unit(s) are marked "
                    "**Not Executed** (not Failed) until the compilation/build error is resolved.",
                    title="Build Failed — Tests Not Executed",
                    icon=":material/error_outline:",
                )
            if test_ev.get("scope_broadened") and test_ev.get("broadening_reasons"):
                st.info(
                    "; ".join(str(r) for r in test_ev["broadening_reasons"][:4]),
                    title=f"Local testing scope broadened automatically ({sel_mode} → {eff_mode})",
                    icon=":material/shield:",
                )
            if test_ev.get("targeted_command"):
                st.caption(f"**Targeted / focused command:** `{test_ev['targeted_command']}`")
            if test_ev.get("test_command"):
                cmd_label = (
                    "Executed full regression command"
                    if test_ev.get("is_full_regression")
                    else "Executed selected test command"
                )
                st.caption(f"**{cmd_label}:** `{test_ev['test_command']}`")
            st.caption(f"**Runtime:** {test_ev.get('runtime_info') or 'Unavailable'}")

            manifest_data = test_ev.get("selection_manifest") or run.get("test_selection_manifest") or {}
            disc_units = manifest_data.get("total_discovered_test_units")
            disc_val = test_ev.get("tests_discovered")
            sel_cnt = int(
                test_ev.get("selected_test_count")
                if test_ev.get("selected_test_count") is not None
                else len(manifest_data.get("selected_tests") or [])
            )
            not_sel_cnt = int(
                test_ev.get("not_selected_test_count")
                if test_ev.get("not_selected_test_count") is not None
                else len(manifest_data.get("not_selected_tests") or [])
            )

            c0, c1, c2, c3, c4, c5 = st.columns(6)
            c0.metric("Discovered", int(disc_val) if disc_val is not None else (int(disc_units) if disc_units is not None else "Unavailable"), border=True)
            c1.metric("Selected units", sel_cnt, border=True)
            c2.metric("Executed", int(test_ev.get("total_tests") or 0), border=True)
            c3.metric("Passed", int(test_ev.get("passed_tests") or 0), border=True)
            c4.metric("Failed", int(test_ev.get("failed_tests") or 0), border=True)
            c5.metric("Skipped (runner)", int(test_ev.get("skipped_tests") or 0), border=True)

            e1, e2, e3, e4, e5 = st.columns(5)
            e1.metric("Not selected", not_sel_cnt, border=True)
            e2.metric("Build succeeded", "Yes" if test_ev.get("build_succeeded") else "No", border=True)
            e3.metric(
                "Generated tests",
                f"{int(test_ev.get('generated_tests_passed') or 0)}/{int(test_ev.get('generated_tests_executed') or 0)} passed",
                border=True,
            )
            e4.metric("Duration", format_duration_or_unavailable(test_ev.get("duration_seconds")), border=True)
            e5.metric("Evidence verified", "Yes" if test_ev.get("evidence_verified") else "No", border=True)

            # Visual Automatic Correction Pipeline Stepper (only when failures or corrections occurred)
            render_correction_pipeline_stepper(test_ev, run, t_stage_rec)

            # Visual Test Execution Breakdown Chart & Searchable Test Results Table
            passed_cnt = int(test_ev.get("passed_tests") or 0)
            failed_cnt = int(test_ev.get("failed_tests") or 0)
            skipped_cnt = int(test_ev.get("skipped_tests") or 0)
            not_exec_cnt = int(test_ev.get("not_executed_tests_count") or 0)
            if (passed_cnt + failed_cnt + skipped_cnt + not_exec_cnt) > 0:
                tc_chart_col, tc_tbl_col = st.columns([1.1, 1.9], vertical_alignment="top")
                with tc_chart_col, st.container(border=True):
                    st.markdown("##### Test results breakdown")
                    st.echarts_chart(
                        build_test_results_chart_option(
                            passed=passed_cnt,
                            failed=failed_cnt,
                            skipped=skipped_cnt,
                            not_executed=not_exec_cnt,
                        ),
                        height=240,
                        key=f"s5_test_donut_{run.get('run_id') or 'none'}",
                        alt=(
                            f"Test execution breakdown chart: {passed_cnt} passed, {failed_cnt} failed, "
                            f"{not_exec_cnt} not executed, {skipped_cnt} skipped"
                        ),
                    )
                with tc_tbl_col, st.container(border=True):
                    st.markdown("##### Searchable test results")
                    render_searchable_test_results_table(test_ev, key_prefix=f"s5_tbl_{run.get('run_id') or 'none'}")

            sel_entries = manifest_data.get("selected_tests") or []
            if sel_entries:
                with st.expander(
                    f"Test selection manifest & reasons ({len(sel_entries)} selected, {not_sel_cnt} not selected)",
                    expanded=False,
                ):
                    st.markdown(
                        rows_to_markdown_table(
                            [
                                {
                                    "Test": str(entry.get("test_id") or "-"),
                                    "Category": str(entry.get("category") or "-"),
                                    "Selection Reason": str(entry.get("reason") or "-"),
                                }
                                for entry in sel_entries[:40]
                            ]
                        )
                    )
                    not_sel_list = manifest_data.get("not_selected_tests") or test_ev.get("not_selected_test_identifiers") or []
                    if not_sel_list:
                        st.caption(
                            f"**Not selected in {eff_mode} mode ({len(not_sel_list)}) — deferred to Full Regression / Mandatory CI:** "
                            + ", ".join(f"`{t}`" for t in not_sel_list[:20])
                            + (" ..." if len(not_sel_list) > 20 else "")
                        )

            if test_ev.get("generated_test_results"):
                with st.expander(
                    f"Generated test case results ({len(test_ev['generated_test_results'])} executed)",
                    expanded=False,
                ):
                    st.markdown(
                        rows_to_markdown_table(
                            [
                                {
                                    "Test": str(item.get("id") or item.get("name") or "-"),
                                    "Source File": str(item.get("source_file") or "-"),
                                    "Status": str(item.get("status") or "-"),
                                    "Duration (s)": f"{float(item.get('duration_seconds') or 0.0):.3f}",
                                }
                                for item in test_ev["generated_test_results"][:30]
                            ]
                        )
                    )

            if test_ev.get("report_paths"):
                st.caption("Verified report files: " + ", ".join(f"`{p}`" for p in test_ev["report_paths"][:5]))
            if test_ev.get("structured_errors"):
                with st.expander(
                    f"Structured compiler / test errors ({len(test_ev['structured_errors'])})",
                    expanded=True,
                ):
                    for se in test_ev["structured_errors"][:5]:
                        loc = f"{se.get('file')}:{se.get('line')}" if se.get("line") else str(se.get("file", ""))
                        st.markdown(f"- **`{loc}`** — {se.get('message', '')}")
                        if se.get("snippet"):
                            st.code(str(se["snippet"]), language="text")
            if test_ev.get("failure_details"):
                render_error_panel(
                    "Test Execution Failures Detected",
                    stage="Stage 5 — Testing",
                    reason=str(test_ev["failure_details"][0])[:220],
                    suggestion="Inspect structured errors below or click Fix & Retry to trigger automatic failure recovery.",
                    technical_details="\n".join(f"- {d}" for d in test_ev["failure_details"][:12]),
                )
            preexisting = test_ev.get("preexisting_baseline_failures") or []
            if preexisting:
                st.info(
                    f"Detected **{len(preexisting)}** pre-existing test failure(s) already failing on the "
                    "unmodified base commit (`base_commit_sha`). They were verified on a clean baseline "
                    "checkout and excluded from blocking this Jira ticket's tests.",
                    title="Pre-existing baseline failures separated automatically",
                    icon=":material/info:",
                )
                with st.expander(
                    f"Pre-existing baseline failures on unmodified base commit ({len(preexisting)})",
                    expanded=False,
                ):
                    for item in preexisting[:15]:
                        st.markdown(f"- `{item}`")
            corr_history = run.get("correction_history") or []
            if corr_history:
                with st.expander(
                    f"Automatic correction summary ({len(corr_history)}/{max_corr_budget} attempt(s))",
                    expanded=(t_status in {"failed", "blocked", "retrying"}),
                ):
                    st.markdown(
                        rows_to_markdown_table(
                            [
                                {
                                    "Attempt": f"#{c.get('attempt_number', idx + 1)}",
                                    "Agent": str(c.get("responsible_agent") or "-"),
                                    "Resolved": "Yes" if c.get("resolved") else "No",
                                    "Modified Files": ", ".join(c.get("modified_files") or []) or "-",
                                    "Summary": str(c.get("summary") or "-")[:140],
                                }
                                for idx, c in enumerate(corr_history[-5:])
                            ]
                        )
                    )
            run_id_fix = str(run.get("run_id") or "")
            if (
                run_id_fix
                and str(run.get("status") or "").lower() in {"blocked", "failed", "interrupted"}
                and stage_live_status in {"failed", "blocked", "interrupted"}
            ):
                st.info(
                    f"Automatic correction reached `{corr_cnt}/{max_corr_budget}` attempt(s). "
                    "Click **Fix & Retry** to analyse the latest error, invoke the responsible agent, "
                    "retest, and continue this same execution automatically.",
                    title="Automatic correction attempts exhausted",
                    icon=":material/build:",
                )
                if st.button(
                    "Fix & Retry",
                    type="primary",
                    icon=":material/build:",
                    width="stretch",
                    key=f"fix_retry_testing_{run_id_fix}",
                ):
                    try:
                        with st.spinner(f"Resuming {run_id_fix} for targeted failure fix & retest..."):
                            resp = requests.post(
                                f"{API_BASE_URL}/executions/{run_id_fix}/resume",
                                json={
                                    "fix_and_retry": True,
                                    "extra_correction_attempts": 1,
                                    "skip_testing": False,
                                    "operator": "operator",
                                    "async_execution": True,
                                },
                                timeout=60,
                            )
                            resp.raise_for_status()
                            resumed = resp.json()
                        if isinstance(resumed, dict):
                            st.session_state.active_execution_run = resumed
                            st.session_state.active_execution_id = resumed.get("run_id") or run_id_fix
                            st.session_state.stage_user_selected = False
                            st.query_params["run_id"] = run_id_fix
                            st.success(f"Started Fix & Retry on `{run_id_fix}`.")
                            st.rerun()
                    except requests.RequestException as exc:
                        st.error(f"Could not start Fix & Retry on '{run_id_fix}': {extract_error_detail(exc)}")

    with t_reg:
        st.markdown("#### Regression & suite verification")
        reg_mode = str(test_ev.get("effective_testing_mode") or run.get("testing_mode") or "basic").upper()
        is_full_reg = bool(test_ev.get("is_full_regression"))
        if test_ev.get("evidence_verified"):
            gen_exec = int(test_ev.get("generated_tests_executed") or 0)
            reg_tot = int(test_ev.get("regression_tests_total") or 0)
            reg_pass = int(test_ev.get("regression_tests_passed") or 0)
            reg_fail = int(test_ev.get("regression_tests_failed") or 0)
            not_sel_reg = int(test_ev.get("not_selected_test_count") or 0)
            preexisting_reg = test_ev.get("preexisting_baseline_failures") or []
            new_reg_fail = (
                int(test_ev.get("new_regression_failures") or 0)
                if preexisting_reg
                else reg_fail
            )
            if is_full_reg:
                st.write(
                    f"Full target repository test suite executed via `{test_ev.get('adapter')}` "
                    f"covering **{int(test_ev.get('total_tests') or 0)}** total test(s): "
                    f"**{gen_exec}** generated test(s) and **{reg_tot}** baseline regression test(s)."
                )
            else:
                st.info(
                    f"Local testing executed in **{reg_mode}** selective mode "
                    f"({int(test_ev.get('selected_test_count') or 0)} selected test unit(s), "
                    f"**{not_sel_reg}** unrelated test unit(s) not selected locally). "
                    "Selective local testing accelerates development feedback and **does not** replace "
                    "mandatory comprehensive GitHub CI verification.",
                    title=f"Selective local verification ({reg_mode} mode)",
                    icon=":material/tune:",
                )
            r1, r2, r3, r4 = st.columns(4)
            r1.metric("Related / regression executed", reg_tot, border=True)
            r2.metric("Passed", reg_pass, border=True)
            r3.metric(
                "New regressions" if preexisting_reg else "Failed",
                new_reg_fail,
                border=True,
            )
            r4.metric("CI checks passed", int(ci.get("passed_checks") or 0), border=True)
            if preexisting_reg:
                st.caption(
                    f"Note: {len(preexisting_reg)} additional failure(s) were verified as pre-existing on the "
                    "unmodified base commit and are listed in the Test Execution tab."
                )
        else:
            st.info(
                "Regression testing evidence is not available yet. Run the Testing Agent (or PR CI) to verify regression status."
            )

        # Optional on-demand Run Full Regression action using existing Testing Agent & execution state
        reg_run_id = str(run.get("run_id") or "")
        reg_status = str(run.get("status") or "").lower()
        if (
            reg_run_id
            and reg_status not in {"queued", "running", "retrying", "cancelled"}
            and st.button(
                "Run Full Regression",
                icon=":material/playlist_play:",
                width="stretch",
                key=f"run_full_regression_{reg_run_id}",
            )
        ):
                try:
                    with st.spinner(f"Running full repository regression suite for {reg_run_id}..."):
                        resp = requests.post(
                            f"{API_BASE_URL}/executions/{reg_run_id}/run-full-regression",
                            json={"operator": "operator", "async_execution": False},
                            timeout=360,
                        )
                        resp.raise_for_status()
                        updated = resp.json()
                    if isinstance(updated, dict):
                        st.session_state.active_execution_run = updated
                        st.success(f"Completed full regression run for `{reg_run_id}`.")
                        st.rerun()
                except requests.RequestException as exc:
                    st.error(f"Could not run full regression for '{reg_run_id}': {extract_error_detail(exc)}")

        if run and ci:
            st.divider()
            render_ci_verification_panel(run, key_prefix="s5_ci")

    with t_cov:
        line_cov = test_ev.get("line_coverage_percent")
        branch_cov = test_ev.get("branch_coverage_percent")
        c1, c2 = st.columns(2)
        c1.metric(
            "Line coverage",
            f"{float(line_cov):.1f}%" if line_cov is not None else "Unavailable",
            border=True,
        )
        c2.metric(
            "Branch coverage",
            f"{float(branch_cov):.1f}%" if branch_cov is not None else "Unavailable",
            border=True,
        )
        if line_cov is None and branch_cov is None:
            st.caption(
                "Coverage metrics are reported only when JaCoCo or coverage XML reports are generated by the target build."
            )

    with t_logs:
        run_id_lbl = str(run.get("run_id") or "")
        jira_key_lbl = str(run.get("jira_issue_key") or "")
        if jira_key_lbl and run_id_lbl:
            try:
                tlog_payload = query_log_entries(
                    source="execution",
                    jira_key=jira_key_lbl,
                    execution_id=run_id_lbl,
                    phase="testing",
                    lines=150,
                )
                if tlog_payload.get("entries"):
                    st.markdown(f"#### Centralized Testing Agent log (`{tlog_payload.get('file_path', '')}`)")
                    st.code(_format_entries_as_text(tlog_payload["entries"]), language="text")
            except Exception as exc:  # noqa: BLE001
                ui_logger.debug("Could not load testing.log for %s/%s: %s", jira_key_lbl, run_id_lbl, exc)
        if test_ev.get("logs_excerpt"):
            st.markdown("#### Test execution log excerpt")
            st.code(test_ev["logs_excerpt"], language="text")
        test_events = [e for e in events if e.get("stage") in {"test_case_agent", "testing_agent"}][-20:]
        if test_events:
            st.markdown("#### Testing stage backend events")
            st.markdown(
                rows_to_markdown_table(
                    [
                        {
                            "Time": str(ev.get("timestamp", ""))[:19],
                            "Stage": ev.get("stage", ""),
                            "Message": ev.get("message", ""),
                        }
                        for ev in reversed(test_events)
                    ]
                )
            )
        elif not test_ev.get("logs_excerpt"):
            st.info("No test execution logs recorded yet.")

        if test_ev:
            st.download_button(
                label="Download testing evidence (JSON)",
                data=json.dumps(test_ev, indent=2, ensure_ascii=False),
                file_name="testing_evidence.json",
                mime="application/json",
                key="dl_testing_json",
            )


def render_post_review_human_approval_panel(ctx: dict[str, Any], *, key_prefix: str) -> None:
    """Reusable HITL 2 Post-Review Human Approval component shared by Stage 6 (Review) and Stage 8 (DoD).

    Reads and mutates the single persisted Phase 17 approval record in ``active_execution_run`` and
    submits decisions exclusively to ``POST /executions/{run_id}/human-review``. Uses strictly measured
    execution evidence (never illustrative demo data) and enforces all prerequisites independently.
    """
    run = ctx["execution_run"] or {}
    p_res = ctx["planning_result"] or {}
    run_id = str(run.get("run_id") or "")
    status = str(run.get("status") or "not_started")
    bw = run.get("branch_workspace") or {}
    pr = run.get("pull_request") or {}
    integ = run.get("integration_result") or {}
    test_ev = run.get("testing_evidence") or {}
    val_ev = run.get("validation_evidence") or {}
    ci = run.get("ci_record") or {}
    latest_review = run.get("latest_review") or {}
    human_app = run.get("human_approval") or {}
    approval_history = run.get("human_approval_history") or []
    metrics = run.get("metrics") or {}
    coding_out = run.get("coding_output") or {}

    req = run.get("requirement") or p_res.get("requirement") or {}
    plan = run.get("approved_plan") or p_res.get("plan") or {}
    jira_key = str(run.get("jira_issue_key") or (p_res.get("jira_ticket") or {}).get("key") or "Not linked")
    bound_sha = str(run.get("current_commit_sha") or human_app.get("bound_commit_sha") or "")
    art_digest = str(integ.get("artifact_digest") or human_app.get("bound_artifact_digest") or "")

    dod_eval = evaluate_dod_checklist(planning_result=ctx["planning_result"], execution_run=ctx["execution_run"])
    can_approve, unmet_prereqs = (
        evaluate_final_approval_prerequisites(run) if run else (False, ["No active execution run."])
    )

    if str(st.session_state.get("quality_data_view", "")).startswith("Illustrative"):
        st.caption(
            "Note: Quality stage is displaying illustrative demo charts, but **Human Approval evaluates "
            "strictly measured execution evidence**. Illustrative data never enables approval."
        )

    # Separate pre-PR publication authorization control (not confused with HITL 2 post-review approval)
    if status == "awaiting_authorization" and run_id:
        with st.container(border=True):
            st.warning(
                "Publication Authorization Pause (Pre-PR): Execution paused before remote Git push / "
                "Pull Request creation pending explicit operator authorization."
            )
            auth_push = st.checkbox("Authorize feature branch push", value=True, key=f"{key_prefix}_auth_push_{run_id}")
            auth_pr = st.checkbox("Authorize Pull Request creation", value=True, key=f"{key_prefix}_auth_pr_{run_id}")
            auth_comments = st.checkbox("Authorize AI review comments on PR", value=False, key=f"{key_prefix}_auth_rev_{run_id}")
            auth_dev = st.checkbox("Authorize isolated DEV validation", value=False, key=f"{key_prefix}_auth_dev_{run_id}")
            auth_by = st.text_input("Authorized by", value="operator", key=f"{key_prefix}_auth_by_{run_id}")
            if st.button("Submit Authorization & Resume", type="primary", key=f"{key_prefix}_auth_btn_{run_id}"):
                try:
                    resp = requests.post(
                        f"{API_BASE_URL}/executions/{run_id}/authorize-publish",
                        json={
                            "authorize_branch_push": auth_push,
                            "authorize_pr_creation": auth_pr,
                            "authorize_pr_review_comments": auth_comments,
                            "authorize_dev_validation": auth_dev,
                            "authorized_by": auth_by.strip() or "operator",
                        },
                        timeout=60,
                    )
                    resp.raise_for_status()
                    st.session_state.active_execution_run = resp.json()
                    st.rerun()
                except requests.RequestException as exc:
                    st.error(f"Authorization failed: {extract_error_detail(exc)}")

    # Canonical HITL 2 status banner (synchronized between Stage 6 & Stage 8)
    raw_decision = str(human_app.get("decision") or "pending").lower()
    if not run:
        hitl2_badge_status: StageStatusLabel = "Not Started"
    elif status == "awaiting_human_approval" and raw_decision == "pending":
        hitl2_badge_status = "Awaiting Approval"
    elif raw_decision == "approve" and not human_app.get("stale"):
        hitl2_badge_status = "Completed"
    elif raw_decision == "reject" or status == "rejected":
        hitl2_badge_status = "Failed"
    elif raw_decision == "request_changes" or status == "changes_requested":
        hitl2_badge_status = "Awaiting Approval"
    elif status in {"failed", "blocked"}:
        hitl2_badge_status = "Blocked" if status == "blocked" else "Failed"
    else:
        hitl2_badge_status = "Not Started"

    gate2_cls = (
        "sdlc-gate-header gate-approved"
        if raw_decision == "approve" and not human_app.get("stale")
        else ("sdlc-gate-header gate-rejected" if raw_decision == "reject" or status == "rejected" else "sdlc-gate-header")
    )
    st.markdown(
        f'<div class="{gate2_cls}">'
        f'<div><strong>HITL 2 — Post-Review Final Human Approval Gate</strong>'
        f'<div style="font-size:0.78rem;opacity:0.8;">Synchronized across Stage 6 (Review) & Stage 8 (DoD Criteria) · '
        f'Bound to commit <code>{html.escape(bound_sha[:12] or "-")}</code> · Never auto-merges</div></div>'
        f"{status_pill_html(hitl2_badge_status)}"
        f"</div>",
        unsafe_allow_html=True,
    )

    if not run:
        st.info("No post-GO execution run is active yet. Approve the plan and click GO in Stage 3 (Plan) first.")
        return

    # Persisted Approval Record Metadata
    id_type = str(human_app.get("reviewer_identity_type") or "self_reported")
    id_type_label = "Authenticated" if id_type == "authenticated" else "Self-Reported (unverified)"
    st.markdown(
        f"**Approval ID:** `{human_app.get('approval_id') or '-'}` | "
        f"**Decision:** {render_status_pill_html(raw_decision)} | "
        f"**Bound Commit:** `{bound_sha[:12] or '-'}` | "
        f"**Artifact Digest:** `{art_digest[:12] or '-'}` | "
        f"**Stale:** `{bool(human_app.get('stale'))}`",
        unsafe_allow_html=True,
    )
    if human_app.get("reviewer"):
        st.write(
            f"**Reviewer:** {human_app['reviewer']} (`{id_type_label}`) | "
            f"**Decided at:** {human_app.get('decided_at') or '-'} | "
            f"**Wait / Active:** {format_duration_or_unavailable(human_app.get('waiting_seconds'))} / "
            f"{format_duration_or_unavailable(human_app.get('active_review_seconds'))}"
        )
    if human_app.get("signature"):
        st.caption(f"Integrity seal (SHA-256): `{str(human_app['signature'])[:24]}...`")
    if human_app.get("stale") and human_app.get("invalidation_reason"):
        st.warning(f"Previous approval invalidated: {human_app['invalidation_reason']}")

    if raw_decision == "approve" and not human_app.get("stale"):
        st.success(
            f"Implementation approved by **{human_app.get('reviewer') or 'reviewer'}** ({id_type_label}) "
            f"for commit `{bound_sha[:10]}`."
        )
        if human_app.get("comments"):
            st.write("**Approval comments:**", human_app["comments"])
    elif raw_decision == "reject" or status == "rejected":
        st.error(
            f"Implementation rejected by **{human_app.get('reviewer') or 'reviewer'}**: "
            f"{human_app.get('comments') or run.get('failure_reason') or 'No reason recorded.'}"
        )
    elif raw_decision == "request_changes" or status == "changes_requested":
        st.warning(
            f"Changes requested by **{human_app.get('reviewer') or 'reviewer'}**: "
            f"{human_app.get('comments') or 'Awaiting correction & fresh verification.'}"
        )

    # Structured 5-Section Measured Evidence Summary (Section 7)
    with st.expander("1. Requirement & Plan Information", expanded=False):
        st.write(f"**Jira Issue:** `{jira_key}` — {req.get('title') or '-'}")
        if req.get("description"):
            st.write(req["description"])
        st.markdown("**Approved acceptance criteria**")
        display_list(req.get("acceptance_criteria") or [])
        st.markdown("**Implementation plan steps**")
        display_list(plan.get("implementation_steps") or [])

    with st.expander("2. Implementation Information & Git Diff", expanded=False):
        i1, i2, i3, i4 = st.columns(4)
        i1.metric("Target repo", str((run.get("target_repo") or {}).get("local_path") or "-"), border=True)
        i2.metric("Feature branch", str(bw.get("feature_branch") or "-"), border=True)
        i3.metric("Base SHA", str(bw.get("base_commit_sha") or "-")[:10], border=True)
        i4.metric("Head SHA", bound_sha[:10] or "-", border=True)
        if pr.get("pr_url"):
            st.link_button(f"Open Pull Request #{pr.get('pr_number')}", url=str(pr["pr_url"]))
        if coding_out.get("decisions"):
            st.markdown("**Implementation summary**")
            display_list(coding_out["decisions"])
        mod_files = integ.get("integrated_files") or (
            (coding_out.get("modified_files") or []) + (coding_out.get("created_files") or [])
        )
        if mod_files:
            st.write("**Modified / integrated files:**", ", ".join(f"`{f}`" for f in mod_files))
        if integ.get("unified_diff"):
            render_enhanced_git_diff_viewer(integ["unified_diff"], key_prefix=f"{key_prefix}_hitl2_diff", default_expand_first=False)

    with st.expander("3. Testing, Validation & Mandatory CI Evidence", expanded=False):
        t1, t2, t3, t4 = st.columns(4)
        t1.metric(
            "Tests passed",
            f"{int(test_ev.get('passed_tests') or 0)}/{int(test_ev.get('total_tests') or 0)}"
            if test_ev.get("evidence_verified")
            else "Unavailable",
            border=True,
        )
        t2.metric(
            "Line coverage",
            f"{float(test_ev['line_coverage_percent']):.1f}%"
            if test_ev.get("line_coverage_percent") is not None
            else "Unavailable",
            border=True,
        )
        t3.metric("Validation status", str(val_ev.get("status") or "not_executed").upper(), border=True)
        t4.metric(
            "CI checks",
            f"{int(ci.get('passed_checks') or 0)}/{int(ci.get('total_checks') or 0)} ({ci.get('status', 'not_started')})",
            border=True,
        )
        if val_ev.get("security_findings") or val_ev.get("secret_findings"):
            st.error(
                f"Security findings: {len(val_ev.get('security_findings') or [])} | "
                f"Secret findings: {len(val_ev.get('secret_findings') or [])}"
            )
        elif val_ev:
            st.success("Zero secret or critical security findings reported by Validation Agent.")

    with st.expander("4. Review Evidence (Deterministic & AI Review Findings)", expanded=False):
        rev_findings = latest_review.get("findings") or []
        unresolved_blockers = [
            f for f in rev_findings if f.get("actionable") and f.get("severity") in {"critical", "high"}
        ]
        r1, r2, r3 = st.columns(3)
        r1.metric("AI review verdict", str(latest_review.get("verdict") or "Unavailable"), border=True)
        r2.metric("Consolidated findings", len(rev_findings), border=True)
        r3.metric("Unresolved blocking", len(unresolved_blockers), border=True)
        if latest_review.get("summary"):
            st.write(latest_review["summary"])
        if rev_findings:
            st.markdown(
                rows_to_markdown_table(
                    [
                        {
                            "Severity": f.get("severity", ""),
                            "Location": f"{f.get('file_path', '')}:{f.get('line_number') or ''}",
                            "Status": "Confirmed" if f.get("confirmed") else "Uncertain",
                            "Evidence": f.get("supporting_evidence") or f.get("description", ""),
                        }
                        for f in rev_findings
                    ]
                )
            )
        st.caption("REAV Risk Classification, Multi-LLM Ensemble Fusion, and Adversarial Judge are currently Not Implemented.")

    with st.expander("5. Quality & DoD Summary (Measured Evidence Only)", expanded=False):
        q1, q2, q3, q4 = st.columns(4)
        q1.metric(
            "Measured quality score",
            str(metrics["final_score"]) if metrics.get("final_score") is not None else "Unavailable",
            border=True,
        )
        q2.metric(
            "Mandatory gates",
            "Passed" if val_ev.get("mandatory_gates_passed") else "Not Passed",
            border=True,
        )
        q3.metric(
            "Traceability mapped",
            len(val_ev.get("requirement_traceability") or {}),
            border=True,
        )
        q4.metric(
            "DoD mandatory",
            f"{dod_eval['mandatory_completed']}/{dod_eval['mandatory_total']}",
            border=True,
        )
        st.caption(
            f"Automated time: {format_duration_or_unavailable(metrics.get('automated_execution_seconds'))} | "
            f"CI time: {format_duration_or_unavailable(metrics.get('ci_execution_seconds'))} | "
            f"Approval wait: {format_duration_or_unavailable(metrics.get('human_approval_waiting_seconds'))}"
        )

    # Action Controls (only while awaiting human approval and not already decided)
    if status == "awaiting_human_approval" and raw_decision == "pending" and bound_sha and run_id:
        with st.container(border=True):
            if not can_approve:
                st.warning(
                    "**GO — Approve Implementation** is disabled until all mandatory prerequisites are satisfied:\n"
                    + "\n".join(f"- {u}" for u in unmet_prereqs)
                )

            st.caption(
                "Authentication notice: No enterprise SSO session is active; the reviewer name below is recorded as a "
                "**self-reported** identity and does not prove independent cryptographic authentication."
            )
            h_c1, h_c2, h_c3 = st.columns([2, 1, 1])
            h_reviewer = h_c1.text_input(
                "Reviewer identity (self-reported)",
                value="praveen",
                key=f"{key_prefix}_rev_{run_id}",
            )
            active_mins = h_c2.number_input(
                "Active review (min)",
                min_value=0.0,
                value=2.0,
                step=0.5,
                key=f"{key_prefix}_act_{run_id}",
            )
            mod_mins = h_c3.number_input(
                "Human rework (min)",
                min_value=0.0,
                value=0.0,
                step=0.5,
                key=f"{key_prefix}_mod_{run_id}",
            )
            f_c1, f_c2 = st.columns(2)
            accepted_ai = f_c1.number_input(
                "AI findings accepted by reviewer",
                min_value=0,
                value=0,
                step=1,
                key=f"{key_prefix}_acc_ai_{run_id}",
            )
            disputed_ai = f_c2.number_input(
                "AI findings disputed by reviewer",
                min_value=0,
                value=0,
                step=1,
                key=f"{key_prefix}_disp_ai_{run_id}",
            )
            h_comments = st.text_area(
                "Review comments (required for Request Changes and Reject)",
                placeholder="Optional for approval; mandatory when requesting changes or rejecting.",
                key=f"{key_prefix}_comm_{run_id}",
            )
            ack_review = st.checkbox(
                f"I acknowledge reviewing the diff, verification gates, and review findings for commit {bound_sha[:10]}",
                value=False,
                key=f"{key_prefix}_ack_{run_id}",
            )
            trigger_auto_corr = st.checkbox(
                "Automatically run correction cycle & fresh verification if Request Changes is clicked",
                value=True,
                key=f"{key_prefix}_autocorr_{run_id}",
            )

            b1, b2, b3 = st.columns(3)
            approve_btn = b1.button(
                "GO — Approve Implementation",
                type="primary",
                disabled=(not can_approve) or (not ack_review),
                key=f"{key_prefix}_app_{run_id}",
                width="stretch",
            )
            changes_btn = b2.button(
                "Request Changes",
                key=f"{key_prefix}_chg_{run_id}",
                width="stretch",
            )
            reject_btn = b3.button(
                "NO GO — Reject",
                key=f"{key_prefix}_rej_{run_id}",
                width="stretch",
            )

            chosen = (
                "approve"
                if approve_btn
                else "request_changes"
                if changes_btn
                else "reject"
                if reject_btn
                else None
            )
            if chosen in {"request_changes", "reject"} and not h_comments.strip():
                st.error("Enter review comments explaining the requested changes or rejection reason.")
            elif chosen:
                try:
                    with st.spinner("Persisting human review decision..."):
                        resp = requests.post(
                            f"{API_BASE_URL}/executions/{run_id}/human-review",
                            json={
                                "decision": chosen,
                                "head_commit_sha": bound_sha,
                                "expected_artifact_digest": art_digest or None,
                                "reviewer": h_reviewer.strip() or "human-reviewer",
                                "reviewer_identity_type": "self_reported",
                                "acknowledged_review": bool(ack_review),
                                "comments": h_comments.strip(),
                                "active_review_seconds": round(float(active_mins) * 60.0, 2),
                                "human_modification_seconds": round(float(mod_mins) * 60.0, 2),
                                "accepted_ai_findings": int(accepted_ai),
                                "disputed_ai_findings": int(disputed_ai),
                                "trigger_correction": bool(chosen == "request_changes" and trigger_auto_corr),
                            },
                            timeout=240,
                        )
                        resp.raise_for_status()
                        st.session_state.active_execution_run = resp.json()
                        st.rerun()
                except requests.RequestException as exc:
                    st.error(f"Human review submission failed: {extract_error_detail(exc)}")
    elif not can_approve and status not in {"completed", "rejected"}:
        st.caption("Blocking prerequisites before Human Approval can be enabled:")
        display_list(unmet_prereqs)

    if approval_history:
        with st.expander(f"Approval audit history ({len(approval_history)} recorded)", expanded=False):
            st.markdown(
                rows_to_markdown_table(
                    [
                        {
                            "Approval ID": h.get("approval_id", "-"),
                            "Decision": h.get("decision", "-"),
                            "Reviewer": f"{h.get('reviewer') or '-'} ({h.get('reviewer_identity_type', 'self_reported')})",
                            "Commit": str(h.get("bound_commit_sha") or "-")[:10],
                            "Stale": "Yes" if h.get("stale") else "No",
                            "Decided At": str(h.get("decided_at") or "-")[:19],
                            "Comments / Invalidation": h.get("invalidation_reason") or h.get("comments") or "-",
                        }
                        for h in reversed(approval_history)
                    ]
                )
            )


def render_stage_review(ctx: dict[str, Any]) -> None:
    """Stage 6: Review — REAV Architecture + Synchronized HITL 2 Human Approval."""
    run = ctx["execution_run"] or {}
    val_ev = run.get("validation_evidence") or {}
    latest_review = run.get("latest_review") or {}
    corrections = run.get("correction_history") or []

    (
        t_tools,
        t_risk,
        t_ind,
        t_fusion,
        t_adv,
        t_findings,
        t_metrics,
        t_human_approval,
    ) = st.tabs(list(STAGE_BY_ID["review"].sub_tabs))

    with t_tools:
        st.markdown("#### Deterministic static, secret & security tool review")
        sec_f = val_ev.get("security_findings") or []
        secret_f = val_ev.get("secret_findings") or []
        static_f = val_ev.get("static_findings") or []
        dep_f = val_ev.get("dependency_findings") or []

        tool_rows = [
            {
                "Tool / Analyzer": "Built-in Secret Scanner",
                "Status": "Completed" if val_ev else "Not Started",
                "Findings": len(secret_f) if val_ev else "Unavailable",
                "Notes": "Runs on integrated diff and changed files.",
            },
            {
                "Tool / Analyzer": "Built-in SAST / Guardrails (SEC-001..006)",
                "Status": "Completed" if val_ev else "Not Started",
                "Findings": len(sec_f) if val_ev else "Unavailable",
                "Notes": "Detects hardcoded secrets, eval/exec, SQL concat, shell=True, insecure deserialization.",
            },
            {
                "Tool / Analyzer": "Static Hygiene & Dependency Manifest Check",
                "Status": "Completed" if val_ev else "Not Started",
                "Findings": (len(static_f) + len(dep_f)) if val_ev else "Unavailable",
                "Notes": "Flags line length, TODO/FIXME markers, and dependency manifest edits.",
            },
            {"Tool / Analyzer": "SonarQube", "Status": "Not Implemented", "Findings": "Unavailable", "Notes": "External adapter slot reserved for Quality & Security team."},
            {"Tool / Analyzer": "PMD", "Status": "Not Implemented", "Findings": "Unavailable", "Notes": "External adapter slot reserved."},
            {"Tool / Analyzer": "Checkstyle", "Status": "Not Implemented", "Findings": "Unavailable", "Notes": "External adapter slot reserved."},
            {"Tool / Analyzer": "SpotBugs", "Status": "Not Implemented", "Findings": "Unavailable", "Notes": "External adapter slot reserved."},
            {"Tool / Analyzer": "OWASP Dependency-Check", "Status": "Not Implemented", "Findings": "Unavailable", "Notes": "External adapter slot reserved."},
        ]
        st.markdown(rows_to_markdown_table(tool_rows))

        if secret_f or sec_f or static_f or dep_f:
            with st.expander("Inspect deterministic tool findings", expanded=True):
                st.json(
                    {
                        "secret_findings": secret_f,
                        "security_findings": sec_f,
                        "static_findings": static_f,
                        "dependency_findings": dep_f,
                    }
                )

    with t_risk:
        st.markdown("#### REAV Risk Classification")
        render_stage_status_badge("Not Implemented")
        st.info(
            "Automated REAV risk-tier classification (Low / Medium / High / Security-Critical diff routing) "
            "is not yet implemented in the live execution backend. No risk scores are fabricated."
        )

    with t_ind:
        st.markdown("#### Independent LLM Reviews")
        configured_primary = f"{settings.llm_provider} ({settings.llm_model})"
        reviewer_rows = [
            {
                "Reviewer Slot": f"Configured Review Agent — {configured_primary}",
                "Status": (
                    "Completed"
                    if latest_review and not latest_review.get("stale")
                    else ("Degraded (Stale)" if latest_review.get("stale") else "Not Started")
                ),
                "Verdict": str(latest_review.get("verdict") or "Unavailable"),
                "Findings": len(latest_review.get("findings") or []) if latest_review else "Unavailable",
            },
            {
                "Reviewer Slot": "Independent GPT Reviewer (REAV Ensemble)",
                "Status": "Not Implemented",
                "Verdict": "Unavailable",
                "Findings": "Unavailable",
            },
            {
                "Reviewer Slot": "Independent Claude Reviewer (REAV Ensemble)",
                "Status": "Not Implemented",
                "Verdict": "Unavailable",
                "Findings": "Unavailable",
            },
            {
                "Reviewer Slot": "Independent Gemini Reviewer (REAV Ensemble)",
                "Status": "Not Implemented",
                "Verdict": "Unavailable",
                "Findings": "Unavailable",
            },
        ]
        st.markdown(rows_to_markdown_table(reviewer_rows))
        if latest_review.get("summary"):
            st.markdown("#### Active Review Agent summary")
            st.write(latest_review["summary"])

    with t_fusion:
        st.markdown("#### REAV Evidence-Weighted Ensemble Fusion")
        if latest_review and latest_review.get("agreement_ratio") is not None:
            st.metric("Recorded reviewer agreement", f"{float(latest_review['agreement_ratio']):.2f}", border=True)
        render_stage_status_badge("Not Implemented")
        st.info(
            "Multi-model evidence-weighted fusion and domain-specific reviewer weighting are planned "
            "under the REAV ensemble review architecture. Use the Independent Stage Development Workbench "
            "to test contract-compliant mock ensemble variants (`review_ensemble`, `review_weighted_consensus`)."
        )

    with t_adv:
        st.markdown("#### REAV Adversarial Verification (Proponent–Challenger & Judge)")
        render_stage_status_badge("Not Implemented")
        st.info(
            "Proponent–challenger verification and independent judge verdicts are not yet executed by "
            "the live backend. Confirmed vs. unverified findings from the active Review Agent are shown "
            "in **Consolidated Findings**."
        )

    with t_findings:
        st.markdown("#### Consolidated Findings (Confirmed, Refuted & Uncertain)")
        findings = latest_review.get("findings") or []
        if latest_review:
            st.markdown(
                f"**Verdict:** {render_status_pill_html(latest_review.get('verdict', 'comment'))} | "
                f"**Reviewed commit:** `{str(latest_review.get('reviewed_commit_sha', ''))[:12]}` | "
                f"**Stale:** `{latest_review.get('stale', False)}` | "
                f"**Published to PR:** `{latest_review.get('published_to_pr', False)}`",
                unsafe_allow_html=True,
            )
        if findings:
            sev_counts_rev = {"critical": 0, "high": 0, "medium": 0, "low": 0}
            for f in findings:
                sk = str(f.get("severity") or "").lower()
                if sk in sev_counts_rev:
                    sev_counts_rev[sk] += 1
            rk1, rk2, rk3, rk4, rk5 = st.columns(5)
            rk1.metric("Total findings", len(findings), border=True)
            rk2.metric("Critical", sev_counts_rev["critical"], border=True)
            rk3.metric("High", sev_counts_rev["high"], border=True)
            rk4.metric("Medium", sev_counts_rev["medium"], border=True)
            rk5.metric("Low", sev_counts_rev["low"], border=True)

            rf1, rf2 = st.columns([2.2, 1.2], vertical_alignment="bottom")
            rev_query = rf1.text_input(
                "Search findings",
                placeholder="Filter by file, category, or description...",
                key="s6_findings_search",
            ).strip().lower()
            rev_sev = rf2.selectbox(
                "Filter by severity",
                options=["All", "Critical", "High", "Medium", "Low"],
                key="s6_findings_sev",
            )
            visible_findings = [
                f
                for f in findings
                if (rev_sev == "All" or str(f.get("severity") or "").lower() == rev_sev.lower())
                and (
                    not rev_query
                    or rev_query
                    in f"{f.get('finding_id', '')} {f.get('category', '')} {f.get('file_path', '')} {f.get('description', '')}".lower()
                )
            ]
            if visible_findings:
                f_rows_html = [
                    [
                        f"<code>{html.escape(str(f.get('finding_id') or '-'))}</code>",
                        status_pill_html("passed" if f.get("confirmed") else "warning", custom_label="Confirmed" if f.get("confirmed") else "Uncertain"),
                        status_pill_html(
                            "critical"
                            if str(f.get("severity", "")).lower() == "critical"
                            else ("failed" if str(f.get("severity", "")).lower() == "high" else ("warning" if str(f.get("severity", "")).lower() == "medium" else "pending")),
                            custom_label=str(f.get("severity") or "info").title(),
                        ),
                        html.escape(str(f.get("category") or "-")),
                        f"<code>{html.escape(str(f.get('file_path', '')))}:{html.escape(str(f.get('line_number') or ''))}</code>",
                        html.escape(str(f.get("description") or "")),
                    ]
                    for f in visible_findings
                ]
                st.markdown(
                    _styled_html_table(
                        ["ID", "Status", "Severity", "Category", "Source Location", "Evidence / Description"],
                        f_rows_html,
                    ),
                    unsafe_allow_html=True,
                )
            else:
                render_empty_state("No Matching Findings", "Adjust the severity or search filter above.", icon="○")
        elif latest_review:
            st.success("Zero defects reported by the Review Agent on the current revision.")
        else:
            render_empty_state(
                "Review Agent Not Yet Executed",
                "Automated Review Agent runs after mandatory pre-review CI checks complete.",
                icon="◷",
            )

        if corrections:
            st.markdown("#### Correction cycle history")
            c_rows = [
                {
                    "Attempt": c.get("attempt_number", 0),
                    "Phase": c.get("phase", ""),
                    "Classification": c.get("failure_classification") or "-",
                    "Agent": c.get("responsible_agent", ""),
                    "Resolved": "Yes" if c.get("resolved") else "No",
                    "Commit": str(c.get("resulting_commit_sha") or "-")[:10],
                    "Summary": c.get("summary", ""),
                }
                for c in corrections
            ]
            st.markdown(rows_to_markdown_table(c_rows))

    with t_metrics:
        rm1, rm2, rm3, rm4 = st.columns(4)
        rm1.metric(
            "Confirmed findings",
            format_int_or_unavailable(latest_review.get("confirmed_count") if latest_review else None),
            border=True,
        )
        rm2.metric(
            "Uncertain / Unverified",
            format_int_or_unavailable(latest_review.get("unverified_count") if latest_review else None),
            border=True,
        )
        rm3.metric(
            "Agreement ratio",
            f"{float(latest_review['agreement_ratio']):.2f}"
            if latest_review and latest_review.get("agreement_ratio") is not None
            else "Unavailable",
            border=True,
        )
        rm4.metric(
            "Review duration",
            format_duration_or_unavailable(latest_review.get("duration_seconds") if latest_review else None),
            border=True,
        )
        st.caption(
            "Precision, Recall, and F1-Score remain **Unavailable** until validated ground-truth reference labels are provided."
        )
        if latest_review:
            st.download_button(
                label="Download review findings (JSON)",
                data=json.dumps(latest_review, indent=2, ensure_ascii=False),
                file_name="code_review_findings.json",
                mime="application/json",
                key="dl_review_json",
            )

    with t_human_approval:
        render_post_review_human_approval_panel(ctx, key_prefix="s6_hitl2")


def render_stage_quality(ctx: dict[str, Any]) -> None:
    """Stage 7: Quality — 9 visual analytics answering quality, effectiveness, and release readiness."""
    run = ctx["execution_run"] or {}
    val_ev = run.get("validation_evidence") or {}
    test_ev = run.get("testing_evidence") or {}
    latest_review = run.get("latest_review") or {}
    metrics = run.get("metrics") or {}
    scoring_rep = metrics.get("scoring_report") or {}

    st.caption(
        "Answers three core questions: **How good is the software delivered?** · "
        "**How effective is the proposed Agentic AI SDLC vs. manual?** · "
        "**Is the software ready for final approval and delivery?**"
    )
    data_view = (
        st.segmented_control(
            "Quality dashboard data source",
            options=[
                "Measured Execution Evidence",
                "Illustrative Demo Data (Spring PetClinic · CP-3)",
            ],
            default="Measured Execution Evidence",
            key="quality_data_view",
        )
        or "Measured Execution Evidence"
    )
    is_demo = data_view.startswith("Illustrative")
    if is_demo:
        st.warning(
            "**Illustrative Demo Data — Spring PetClinic · CP-3:** "
            "Charts below display illustrative benchmark and REAV metrics for Capstone demonstration. "
            "Switch to **Measured Execution Evidence** for actual recorded run measurements."
        )

    t_score, t_gates, t_bench, t_prod, t_cost = st.tabs(list(STAGE_BY_ID["quality"].sub_tabs))

    # ------------------------------------------------------------------
    # Sub-tab 1: Quality Score — KPI Cards (1), Radar (2), Defect Donut + Drill-Down (5)
    # ------------------------------------------------------------------
    with t_score:
        st.markdown("#### Software quality KPI overview")
        if not is_demo and run.get("unevaluated_criteria"):
            st.warning(
                "Unevaluated criteria (excluded from benchmark scoring): "
                + ", ".join(f"`{c}`" for c in run["unevaluated_criteria"])
            )

        kpis = ILLUSTRATIVE_KPIS if is_demo else extract_live_kpis(run)
        row1 = st.columns(3)
        row2 = st.columns(3)
        for col, item in zip([*row1, *row2], kpis, strict=True):
            col.metric(
                item["label"],
                item["value"],
                item["delta"],
                delta_color="off" if not is_demo else "normal",
                border=True,
                height="stretch",
            )

        st.divider()
        col_radar, col_donut = st.columns(2)

        with col_radar, st.container(border=True):
            st.markdown("#### Software quality dimensions (Radar)")
            if is_demo:
                st.caption("Normalized quality scores out of 100 — illustrative comparison.")
                cb1, cb2, cb3 = st.columns(3)
                show_manual = cb1.checkbox("Manual SDLC", value=True, key="radar_show_manual")
                show_basic = cb2.checkbox("Basic AI", value=True, key="radar_show_basic")
                show_proposed = cb3.checkbox("Proposed AI SDLC", value=True, key="radar_show_proposed")
                selected_series = [
                    name
                    for name, enabled in (
                        ("Manual SDLC", show_manual),
                        ("Basic AI", show_basic),
                        ("Proposed AI SDLC", show_proposed),
                    )
                    if enabled
                ]
                if selected_series:
                    st.echarts_chart(
                        build_radar_chart_option(ILLUSTRATIVE_RADAR_SCORES, selected_series),
                        height=330,
                        key="quality_radar_demo",
                        alt="Normalized software quality scores out of 100 across six dimensions comparing Manual SDLC, Basic AI, and Proposed AI SDLC",
                    )
                else:
                    st.info("Select at least one SDLC mode above to display the radar comparison.")
            else:
                dim_scores = scoring_rep.get("dimension_scores") if isinstance(scoring_rep, dict) else None
                if isinstance(dim_scores, dict) and dim_scores:
                    measured_vals = [
                        float(dim_scores.get(k) or 0)
                        for k in (
                            "functional_completeness",
                            "testing",
                            "code_quality",
                            "security",
                            "maintainability",
                            "code_review",
                        )
                    ]
                    st.echarts_chart(
                        build_radar_chart_option({"Proposed AI SDLC": measured_vals}),
                        height=330,
                        key="quality_radar_live",
                        alt="Measured software quality dimension scores for the active execution run",
                    )
                else:
                    st.info(
                        "Measured multi-dimension radar scores appear after Scoring & Reporting completes. "
                        "Switch to **Illustrative Demo Data** above to preview the three-mode radar comparison."
                    )

        with col_donut, st.container(border=True):
            st.markdown("#### Defect severity distribution")
            findings_src = ILLUSTRATIVE_DEFECT_FINDINGS if is_demo else extract_live_defect_findings(run)
            donut_opt, sev_counts = build_defect_donut_option(findings_src)
            if is_demo or findings_src or val_ev or latest_review:
                st.caption(
                    "Illustrative consolidated review findings (Critical: 0, High: 4, Medium: 8, Low: 12)."
                    if is_demo
                    else "Measured findings from Validation Agent guardrails and AI Review Agent."
                )
                d_c1, d_c2, d_c3, d_c4 = st.columns(4)
                d_c1.metric("Critical", sev_counts["Critical"], border=True)
                d_c2.metric("High", sev_counts["High"], border=True)
                d_c3.metric("Medium", sev_counts["Medium"], border=True)
                d_c4.metric("Low", sev_counts["Low"], border=True)
                st.echarts_chart(
                    donut_opt,
                    height=260,
                    key="quality_defect_donut",
                    alt="Defect severity distribution across Critical, High, Medium, and Low findings",
                )
            else:
                st.info("No static analysis, security, or code review findings recorded yet.")

        # Interactive Defect Drill-Down Table
        if findings_src:
            with st.expander(f"Drill down into consolidated findings ({len(findings_src)} items)", expanded=is_demo):
                sev_filter = (
                    st.segmented_control(
                        "Filter findings by severity",
                        options=["All", "Critical", "High", "Medium", "Low"],
                        default="All",
                        key="quality_defect_sev_filter",
                    )
                    or "All"
                )
                filtered_findings = [
                    f
                    for f in findings_src
                    if sev_filter == "All" or str(f.get("severity", "")).title() == sev_filter
                ]
                if filtered_findings:
                    st.markdown(
                        rows_to_markdown_table(
                            [
                                {
                                    "Severity": f["severity"],
                                    "Source File": f["file"],
                                    "Line": f["line"],
                                    "Tool": f["tool"],
                                    "Supporting Evidence": f["evidence"],
                                    "Resolution Status": f["status"],
                                }
                                for f in filtered_findings
                            ]
                        )
                    )
                else:
                    st.success(f"Zero {sev_filter} severity findings recorded.")

        if scoring_rep and not is_demo:
            with st.expander("Full measured scoring breakdown (JSON)", expanded=False):
                st.json(scoring_rep)

    # ------------------------------------------------------------------
    # Sub-tab 2: Quality Gates — Compact Bullet Threshold Charts (4) + Mandatory Gates Table
    # ------------------------------------------------------------------
    with t_gates:
        st.markdown("#### Quality threshold evaluation (Bullet charts)")
        bullet_items = ILLUSTRATIVE_BULLET_THRESHOLDS if is_demo else extract_live_bullet_thresholds(run)
        if bullet_items:
            st.caption(
                "Vertical markers indicate target thresholds (illustrative targets)."
                if is_demo
                else "Vertical markers indicate configured quality targets against measured values."
            )
            st.echarts_chart(
                build_bullet_threshold_option(bullet_items),
                height=max(200, 56 * len(bullet_items) + 40),
                key="quality_bullet_thresholds",
                alt="Quality threshold bullet chart comparing actual percentages against required targets",
            )
            t_rows = [
                [
                    f"<b>{html.escape(str(item['metric']))}</b>",
                    f"{item['actual']}{item['unit']}",
                    f"Target: {item['target']}{item['unit']}",
                    render_status_pill_html("passed" if item["actual"] >= item["target"] else "failed"),
                ]
                for item in bullet_items
            ]
            st.markdown(
                _styled_html_table(["Metric", "Actual", "Target", "Threshold Status"], t_rows),
                unsafe_allow_html=True,
            )
        else:
            st.info(
                "No measured threshold metrics available yet. Run Testing and Scoring, or toggle "
                "**Illustrative Demo Data** to preview all six threshold bullet charts."
            )

        st.divider()
        st.markdown("#### Independent mandatory quality gates")
        st.caption(
            "Governance invariant: Mandatory quality gates are evaluated independently of weighted quality scores "
            "and cannot be overridden by a high score."
        )
        gates = val_ev.get("gates") or []
        if gates:
            passed_cnt = sum(1 for g in gates if g.get("passed"))
            failed_cnt = sum(1 for g in gates if not g.get("passed"))
            g1, g2, g3, g4 = st.columns(4)
            g1.metric("Validation status", str(val_ev.get("status") or "pending").upper(), border=True)
            g2.metric("Gates passed", passed_cnt, border=True)
            g3.metric("Gates failed", failed_cnt, border=True)
            g4.metric("Artifact verified", "Yes" if val_ev.get("artifact_verified") else "No", border=True)

            g_rows = [
                [
                    f"<code>{html.escape(str(g.get('gate_name', '')))}</code>",
                    "Mandatory" if g.get("mandatory") else "Advisory",
                    render_status_pill_html("passed" if g.get("passed") else "failed"),
                    html.escape(str(g.get("details", ""))),
                ]
                for g in gates
            ]
            st.markdown(_styled_html_table(["Gate", "Type", "Result", "Details"], g_rows), unsafe_allow_html=True)
            if val_ev.get("blocking_reasons"):
                st.error("Blocking reasons:\n" + "\n".join(f"- {r}" for r in val_ev["blocking_reasons"]))
        else:
            st.info("No deterministic validation gate results recorded yet.")

    # ------------------------------------------------------------------
    # Sub-tab 3: SE Benchmarks — Grouped Bar (3), REAV Heatmap (6), REAV Waterfall (9)
    # ------------------------------------------------------------------
    with t_bench:
        if is_demo:
            st.markdown("#### Software engineering benchmark comparison (Grouped bar)")
            st.caption("Illustrative percentage-based metrics comparing Basic AI and Proposed AI on identical CP-3 baselines.")
            st.echarts_chart(
                build_grouped_benchmark_bar_option(),
                height=340,
                key="quality_benchmark_grouped_bar",
                alt="Grouped bar chart comparing Coverage, Precision, Recall, F1-score, and Acceptance across Basic AI and Proposed AI",
            )

            st.divider()
            col_heat, col_wf = st.columns(2)
            with col_heat, st.container(border=True):
                st.markdown("#### Reviewer performance by quality dimension (REAV Heatmap)")
                st.caption("Illustrative F1-scores across GPT, Claude, Gemini, and REAV ensemble — not measured model performance.")
                st.echarts_chart(
                    build_reav_heatmap_option(),
                    height=340,
                    key="quality_reav_heatmap",
                    alt="Heatmap of illustrative F1-scores for GPT, Claude, Gemini, and REAV across six code review quality dimensions",
                )

            with col_wf, st.container(border=True):
                st.markdown("#### Review finding consolidation (REAV Waterfall)")
                st.caption(
                    "Illustrative REAV consolidation: 44 raw findings → 24 unique → 14 confirmed "
                    "(3 uncertain findings remain open for human investigation)."
                )
                w1, w2, w3 = st.columns(3)
                w1.metric("Raw findings", "44", border=True)
                w2.metric("Unique findings", "24", border=True)
                w3.metric("Confirmed findings", "14", border=True)
                st.echarts_chart(
                    build_reav_waterfall_option(),
                    height=265,
                    key="quality_reav_waterfall",
                    alt="Waterfall chart showing progressive consolidation from 44 raw LLM findings to 24 unique findings and 14 confirmed findings",
                )
        else:
            st.markdown("#### Measured software engineering metrics")
            st.caption(
                "Metrics are calculated strictly from verified evidence; missing measurements stay **Unavailable**. "
                "Switch to **Illustrative Demo Data** above to preview the Grouped Benchmark Bar, REAV Heatmap, and Waterfall charts."
            )
            total_t = int(test_ev.get("total_tests") or 0)
            passed_t = int(test_ev.get("passed_tests") or 0)
            pass_rate = f"{(passed_t / total_t) * 100.0:.1f}%" if total_t > 0 and test_ev.get("evidence_verified") else "Unavailable"
            line_cov = (
                f"{float(test_ev['line_coverage_percent']):.1f}%"
                if test_ev.get("line_coverage_percent") is not None
                else "Unavailable"
            )
            sec_cnt = len(val_ev.get("security_findings") or []) + len(val_ev.get("secret_findings") or [])

            se_rows = [
                {"Metric": "Test pass rate", "Measured Value": pass_rate, "Source": test_ev.get("adapter") or "Unavailable"},
                {"Metric": "Line coverage", "Measured Value": line_cov, "Source": "JaCoCo / Coverage XML"},
                {"Metric": "Security & secret findings", "Measured Value": str(sec_cnt) if val_ev else "Unavailable", "Source": "Validation Agent"},
                {"Metric": "Static maintainability findings", "Measured Value": str(len(val_ev.get("static_findings") or [])) if val_ev else "Unavailable", "Source": "Validation Agent"},
                {"Metric": "Cyclomatic complexity / Duplication", "Measured Value": "Unavailable", "Source": "Not Implemented (SonarQube / PMD)"},
                {"Metric": "Defect density", "Measured Value": "Unavailable", "Source": "Requires LOC + verified defects"},
                {"Metric": "Review Precision / Recall / F1-Score", "Measured Value": "Unavailable", "Source": "Requires labeled ground-truth dataset"},
                {"Metric": "Confirmed review findings", "Measured Value": str(latest_review.get("confirmed_count")) if latest_review else "Unavailable", "Source": "Review Agent"},
            ]
            st.markdown(rows_to_markdown_table(se_rows))

            st.markdown("#### SDLC mode comparison (Manual vs. Basic AI-Assisted vs. Proposed Agentic SDLC)")
            comp_rows = [
                {
                    "Dimension": "Automated Execution Time",
                    "Manual SDLC": "Unavailable (baseline not supplied)",
                    "Basic AI-Assisted SDLC": "Unavailable (baseline not supplied)",
                    "Proposed Agentic SDLC": format_duration_or_unavailable(metrics.get("automated_execution_seconds")),
                },
                {
                    "Dimension": "Human Active Review Effort",
                    "Manual SDLC": "Unavailable",
                    "Basic AI-Assisted SDLC": "Unavailable",
                    "Proposed Agentic SDLC": format_duration_or_unavailable(metrics.get("human_active_review_seconds")),
                },
                {
                    "Dimension": "Correction / Rework Cycles",
                    "Manual SDLC": "Unavailable",
                    "Basic AI-Assisted SDLC": "Unavailable",
                    "Proposed Agentic SDLC": str(metrics.get("correction_cycles")) if metrics else "Unavailable",
                },
                {
                    "Dimension": "Final Weighted Score",
                    "Manual SDLC": "Unavailable",
                    "Basic AI-Assisted SDLC": "Unavailable",
                    "Proposed Agentic SDLC": str(metrics.get("final_score")) if metrics.get("final_score") is not None else "Unavailable",
                },
            ]
            st.markdown(rows_to_markdown_table(comp_rows))

    # ------------------------------------------------------------------
    # Sub-tab 4: Productivity Metrics — Iteration Trend Line (7) + Effort Stacked Bar (8) + Live KPIs
    # ------------------------------------------------------------------
    with t_prod:
        if is_demo:
            col_trend, col_effort = st.columns(2)
            with col_trend, st.container(border=True):
                st.markdown("#### Quality improvement across iterations")
                st.caption("Illustrative execution history across Initial, Review 1, Rework 1, Review 2, and Final.")
                st.echarts_chart(
                    build_iteration_trend_line_option(),
                    height=330,
                    key="quality_iteration_trend",
                    alt="Line chart comparing quality score improvement from Initial through Final across Manual, Basic AI, and Proposed AI SDLC",
                )

            with col_effort, st.container(border=True):
                st.markdown("#### Human effort comparison by SDLC activity")
                st.caption("Illustrative person-hours across Requirement, Planning, Implementation, Testing, Review, and Rework.")
                manual_tot = sum(ILLUSTRATIVE_EFFORT_HOURS["Manual SDLC"])
                proposed_tot = sum(ILLUSTRATIVE_EFFORT_HOURS["Proposed AI SDLC"])
                reduction_pct = ((manual_tot - proposed_tot) / manual_tot) * 100.0
                ef1, ef2, ef3 = st.columns(3)
                ef1.metric("Manual effort", f"{manual_tot:.0f} hrs", border=True)
                ef2.metric("Proposed framework", f"{proposed_tot:.1f} hrs", border=True)
                ef3.metric("Illustrative reduction", f"{reduction_pct:.1f}%", border=True)
                st.echarts_chart(
                    build_effort_stacked_bar_option(),
                    height=255,
                    key="quality_effort_stacked_bar",
                    alt="Stacked horizontal bar chart comparing person-hours across SDLC activities for Manual, Basic AI, and Proposed AI SDLC",
                )
            st.divider()

        st.markdown("#### Measured productivity & human effort separation")
        p1, p2, p3, p4 = st.columns(4)
        p1.metric("Automated agent time", format_duration_or_unavailable(metrics.get("automated_execution_seconds")), border=True)
        p2.metric("CI verification time", format_duration_or_unavailable(metrics.get("ci_execution_seconds")), border=True)
        p3.metric("Human active review", format_duration_or_unavailable(metrics.get("human_active_review_seconds")), border=True)
        p4.metric("Approval wait time", format_duration_or_unavailable(metrics.get("human_approval_waiting_seconds")), border=True)

        p5, p6, p7, p8 = st.columns(4)
        p5.metric("Human rework time", format_duration_or_unavailable(metrics.get("human_modification_seconds")), border=True)
        p6.metric("Correction cycles", format_int_or_unavailable(metrics.get("correction_cycles") if metrics else None), border=True)
        p7.metric("CI failures / reruns", f"{int(metrics.get('ci_failure_count') or 0)} / {int(metrics.get('ci_rerun_count') or 0)}", border=True)
        p8.metric("Commits created", format_int_or_unavailable(metrics.get("commit_count") if metrics else None), border=True)

        if metrics and (
            metrics.get("ci_remediation_attempts")
            or metrics.get("ci_initial_failures")
            or metrics.get("first_pass_ci_success") is not None
        ):
            st.markdown("#### CI remediation & self-healing metrics")
            rm1, rm2, rm3, rm4 = st.columns(4)
            rm1.metric("Remediation attempts", int(metrics.get("ci_remediation_attempts") or 0), border=True)
            rm2.metric(
                "Fixed / Infra retries",
                f"{int(metrics.get('ci_successful_corrections') or 0)} / {int(metrics.get('ci_infrastructure_retries') or 0)}",
                border=True,
            )
            rm3.metric(
                "First-pass / Final CI",
                f"{'Pass' if metrics.get('first_pass_ci_success') else ('Fail' if metrics.get('first_pass_ci_success') is False else 'N/A')} / "
                f"{'Pass' if metrics.get('final_ci_success') else ('Fail' if metrics.get('final_ci_success') is False else 'N/A')}",
                border=True,
            )
            rm4.metric(
                "Total remediation time",
                format_duration_or_unavailable(metrics.get("ci_remediation_total_seconds")),
                border=True,
            )

    # ------------------------------------------------------------------
    # Sub-tab 5: Cost Analysis
    # ------------------------------------------------------------------
    with t_cost:
        st.markdown("#### Token consumption & provider cost")
        st.caption("Actual measured provider costs and estimated costs are shown separately; missing values stay Unavailable.")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Total tokens", format_int_or_unavailable(metrics.get("total_tokens")), border=True)
        c2.metric("Measured provider cost (USD)", format_cost_or_unavailable(metrics.get("provider_cost_usd")), border=True)
        c3.metric("Estimated cost (USD)", format_cost_or_unavailable(metrics.get("estimated_cost_usd")), border=True)
        c4.metric("Session planning runs", len(st.session_state.execution_history), border=True)

        if st.session_state.execution_history:
            st.markdown("#### Session planning execution history")
            st.markdown(rows_to_markdown_table(st.session_state.execution_history))
            st.download_button(
                label="Download Execution Metrics (CSV)",
                data=rows_to_csv(st.session_state.execution_history),
                file_name="agent_execution_metrics.csv",
                mime="text/csv",
                key="dl_quality_history_csv",
            )


def render_stage_dod(ctx: dict[str, Any]) -> None:
    """Stage 8: DoD Criteria — Checklist, Final Human Approval, GitHub Delivery, Consolidated Report."""
    run = ctx["execution_run"] or {}
    bw = run.get("branch_workspace") or {}
    pr = run.get("pull_request") or {}
    dev_val = run.get("dev_validation") or {}
    stages = run.get("stages") or []
    events = run.get("events") or []

    dod_eval = evaluate_dod_checklist(
        planning_result=ctx["planning_result"],
        execution_run=ctx["execution_run"],
    )

    t_check, t_human, t_gh, t_report = st.tabs(list(STAGE_BY_ID["dod"].sub_tabs))

    with t_check:
        m_done = dod_eval["mandatory_completed"]
        m_tot = dod_eval["mandatory_total"]
        dod_pct = (float(m_done) / float(m_tot)) if m_tot else 0.0
        adv_items = [i for i in [*dod_eval["pre_delivery"], *dod_eval["post_delivery"]] if not i.get("mandatory")]
        adv_done = sum(1 for i in adv_items if i.get("status") == "Completed")
        d_k1, d_k2, d_k3, d_k4 = st.columns(4)
        d_k1.metric("Mandatory satisfied", f"{m_done}/{m_tot}", border=True)
        d_k2.metric("Readiness progress", f"{dod_pct * 100:.0f}%", border=True)
        d_k3.metric("Advisory satisfied", f"{adv_done}/{len(adv_items)}", border=True)
        d_k4.metric("Workflow complete", "Yes" if dod_eval["workflow_complete"] else "No", border=True)
        st.progress(
            min(max(dod_pct, 0.0), 1.0),
            text=f"Mandatory Definition of Done Readiness: {m_done}/{m_tot} ({dod_pct * 100:.0f}%)",
        )
        if dod_eval["workflow_complete"]:
            st.success(f"All {m_done}/{m_tot} applicable mandatory Definition of Done criteria are satisfied.")
        else:
            st.info(
                f"Workflow is **not complete**: {m_done}/{m_tot} applicable mandatory Definition of Done "
                "criteria satisfied. Completion requires all mandatory criteria to pass."
            )

        st.markdown("#### Pre-delivery approval criteria")
        pre_rows = [
            [
                f"<b>{html.escape(item['label'])}</b>",
                "Mandatory" if item["mandatory"] else "Advisory",
                _stage_status_pill_html(item["status"]),
                html.escape(item["evidence"]),
            ]
            for item in dod_eval["pre_delivery"]
        ]
        st.markdown(_styled_html_table(["Criterion", "Type", "Status", "Evidence"], pre_rows), unsafe_allow_html=True)

        st.markdown("#### Post-delivery PR & CI validation criteria")
        post_rows = [
            [
                f"<b>{html.escape(item['label'])}</b>",
                "Mandatory" if item["mandatory"] else "Advisory",
                _stage_status_pill_html(item["status"]),
                html.escape(item["evidence"]),
            ]
            for item in dod_eval["post_delivery"]
        ]
        st.markdown(_styled_html_table(["Criterion", "Type", "Status", "Evidence"], post_rows), unsafe_allow_html=True)

    with t_human:
        render_post_review_human_approval_panel(ctx, key_prefix="s8_hitl2")

    with t_gh:
        st.markdown("#### GitHub delivery, Pull Request & CI status")
        if pr.get("pr_url"):
            pr_c1, pr_c2 = st.columns([3, 1], vertical_alignment="center")
            pr_c1.success(
                f"**Pull Request #{pr.get('pr_number')}:** {pr.get('title', '')} "
                f"(`{pr.get('base_branch')}` ← `{pr.get('head_branch')}` | State: `{pr.get('status')}`)"
            )
            pr_c2.link_button(f"Open PR #{pr.get('pr_number')}", url=str(pr["pr_url"]), width="stretch")
        elif bw.get("feature_branch"):
            st.info(
                f"Feature branch `{bw['feature_branch']}` prepared locally; no remote Pull Request created without authorization."
            )
        else:
            st.info("No GitHub delivery artifacts created yet.")

        commits = run.get("commits") or []
        if commits:
            st.markdown("#### Recorded commits")
            st.markdown(
                rows_to_markdown_table(
                    [
                        {
                            "Attempt": c.get("attempt", 1),
                            "Commit SHA": str(c.get("commit_sha", ""))[:12],
                            "Branch": c.get("branch_name", ""),
                            "Files": len(c.get("changed_files") or []),
                            "Message": c.get("commit_message", ""),
                        }
                        for c in commits
                    ]
                )
            )

        if run:
            st.divider()
            render_ci_verification_panel(run, key_prefix="s8_ci")

        st.divider()
        st.markdown("#### Post-approval isolated DEV validation")
        if dev_val:
            st.markdown(
                f"**Result:** {render_status_pill_html('passed' if dev_val.get('passed') else ('skipped' if not dev_val.get('executed') else 'failed'))} "
                f"| **Environment:** `{dev_val.get('environment_type')}` | **Cleanup:** `{dev_val.get('cleanup_completed')}`",
                unsafe_allow_html=True,
            )
            st.write(dev_val.get("summary", ""))
        else:
            st.caption("DEV validation runs only after final human approval and explicit authorization.")

    with t_report:
        st.markdown("#### Consolidated SDLC report")
        if stages:
            st_headers = ["Backend Phase", "Status", "Attempt", "Duration", "Summary / Error"]
            st_rows = [
                [
                    f"<b>{html.escape(str(s.get('label', s.get('stage', ''))))}</b>",
                    render_status_pill_html(s.get("status", "pending")),
                    str(s.get("attempt", 0)),
                    format_duration_or_unavailable(s.get("duration_seconds")),
                    html.escape(str(s.get("error") or s.get("summary") or "-")[:160]),
                ]
                for s in stages
            ]
            with st.expander(f"Authoritative backend phase ledger ({len(stages)} phases)", expanded=False):
                st.markdown(_styled_html_table(st_headers, st_rows), unsafe_allow_html=True)

        if events:
            with st.expander(f"Backend execution journal logs ({len(events)} events)", expanded=False):
                render_agent_activity_timeline(events, key_prefix="s8_timeline", title=None)

        consolidated_payload = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "stage_statuses": ctx["stage_statuses"],
            "dod_evaluation": dod_eval,
            "planning_result": ctx["planning_result"],
            "execution_run": ctx["execution_run"],
            "execution_history": st.session_state.execution_history,
        }
        d1, d2 = st.columns(2)
        d1.download_button(
            label="Download consolidated SDLC report (JSON)",
            data=json.dumps(consolidated_payload, indent=2, ensure_ascii=False),
            file_name="consolidated_sdlc_report.json",
            mime="application/json",
            width="stretch",
            key="dl_consolidated_json",
        )
        if st.session_state.execution_history:
            d2.download_button(
                label="Download Execution Metrics (CSV)",
                data=rows_to_csv(st.session_state.execution_history),
                file_name="agent_execution_metrics.csv",
                mime="text/csv",
                width="stretch",
                key="dl_consolidated_csv",
            )


STAGE_RENDERERS = {
    "start": render_stage_start,
    "requirement": render_stage_requirement,
    "plan": render_stage_plan,
    "implementation": render_stage_implementation,
    "testing": render_stage_testing,
    "review": render_stage_review,
    "quality": render_stage_quality,
    "dod": render_stage_dod,
}


# --------------------------------------------------
# Mode 2: Independent Stage Development Workbench (Embedded)
# --------------------------------------------------


def _load_allowlisted_fixture(relative_path: str) -> dict:
    fixtures_root = (REPO_ROOT / "fixtures").resolve()
    target = (REPO_ROOT / relative_path).resolve()
    target.relative_to(fixtures_root)
    return json.loads(target.read_text(encoding="utf-8"))


def render_independent_stage_workbench() -> None:
    """Embedded Independent Stage Development Workbench (Mock / Real isolation preserved)."""
    registry = get_default_registry()
    artifact_manager = ArtifactManager()

    st.subheader("Independent Stage Development Workbench")
    st.caption(
        "Execute any registered SDLC stage independently using allowlisted CP-3 fixtures or persisted artifacts. "
        "Mock results are clearly marked and never satisfy production quality or delivery gates."
    )

    c_sel, c_mode, c_var, c_jira = st.columns([2, 1.4, 1.4, 1])
    selected_target = c_sel.selectbox(
        "Select stage or workflow",
        options=list(WORKBENCH_STAGE_LABELS.keys()),
        format_func=lambda key: WORKBENCH_STAGE_LABELS[key],
        key="wb_stage_select",
    )
    mode_str = (
        c_mode.segmented_control(
            "Workbench mode",
            options=[ExecutionMode.MOCK.value, ExecutionMode.REAL.value],
            default=ExecutionMode.MOCK.value,
            key="wb_exec_mode",
        )
        or ExecutionMode.MOCK.value
    )
    execution_mode = ExecutionMode(mode_str)

    if selected_target != "end_to_end_workflow":
        variants = registry.list_variants(selected_target)
        selected_variant = c_var.selectbox("Stage variant", options=variants, key="wb_variant_select")
    else:
        selected_variant = "default"
        c_var.text_input("Stage variant", value="default", disabled=True, key="wb_variant_disabled")

    wb_jira_key = c_jira.text_input("Jira key", value="CP-3", key="wb_jira_key").strip().upper() or None

    if selected_target != "end_to_end_workflow":
        registration = registry.get_registration(selected_target, variant=selected_variant)
        meta = registration.metadata()
        try:
            stage_instance = registration.resolve(execution_mode)
            readiness = stage_instance.readiness_check()
            readiness_ok = readiness.ready
            readiness_detail = readiness.details
        except SDLCFrameworkError as exc:
            readiness_ok = False
            readiness_detail = str(exc)

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Stage ID", meta.stage_id.value, border=True)
        m2.metric("Owner team", meta.owner_team, border=True)
        m3.metric("Schema version", meta.output_schema_version, border=True)
        m4.metric("Readiness", "Ready" if readiness_ok else "Unavailable", border=True)
        st.caption(f"{meta.description} — {readiness_detail}")

    fixtures_for_target = WORKBENCH_STAGE_FIXTURES.get(selected_target, [])
    fixture_names = [label for label, _ in fixtures_for_target]
    chosen_fixture_label = st.selectbox("Input fixture", options=fixture_names, key="wb_fixture_select")
    chosen_fixture_path = dict(fixtures_for_target)[chosen_fixture_label]
    loaded_payload = _load_allowlisted_fixture(chosen_fixture_path)

    col_schema, col_artifact = st.columns(2)
    with col_schema, st.expander("Inspect input schema & fixture payload"):
        if selected_target != "end_to_end_workflow":
            st.markdown("**Pydantic input schema**")
            st.json(registration.input_model.model_json_schema())
        st.markdown("**Selected fixture payload**")
        st.json(loaded_payload)

    with col_artifact, st.expander("Inspect generated run artifacts"):
        if st.session_state.workbench_run_ids:
            chosen_run = st.selectbox(
                "Select workbench run ID",
                options=list(reversed(st.session_state.workbench_run_ids)),
                key="wb_artifact_run_select",
            )
            refs = artifact_manager.list_artifacts(chosen_run)
            if refs:
                chosen_art = st.selectbox(
                    "Select artifact",
                    options=[ref.artifact_id for ref in refs],
                    key="wb_artifact_id_select",
                )
                ref_obj = artifact_manager.get_artifact_reference(chosen_run, chosen_art)
                st.json(ref_obj.model_dump(mode="json"))
            else:
                st.caption("No artifacts recorded for this run yet.")
        else:
            st.caption("Execute a stage to inspect generated artifacts here.")

    exec_label = (
        "Execute End-to-End Mock/Real Workflow"
        if selected_target == "end_to_end_workflow"
        else f"Execute {WORKBENCH_STAGE_LABELS[selected_target]} Stage ({execution_mode.value})"
    )
    if st.button(exec_label, type="primary", width="stretch", key="wb_execute_btn"):
        try:
            if selected_target == "end_to_end_workflow":
                req_data = loaded_payload.get("requirement", loaded_payload)
                wf_request = WorkflowRunRequest(
                    requirement=RequirementInput.model_validate(req_data),
                    jira_issue_key=wb_jira_key,
                    execution_mode=execution_mode,
                )
                wf_result = run_sdlc_workflow(wf_request)
                st.session_state.workbench_result = {"kind": "workflow", "data": wf_result.model_dump(mode="json")}
                if wf_result.run_id not in st.session_state.workbench_run_ids:
                    st.session_state.workbench_run_ids.append(wf_result.run_id)
            else:
                context = ExecutionContext(jira_issue_key=wb_jira_key, execution_mode=execution_mode)
                stage_impl = registry.get_stage(selected_target, mode=execution_mode, variant=selected_variant)
                stage_res = stage_impl.execute(loaded_payload, context)
                st.session_state.workbench_result = {"kind": "stage", "data": stage_res.model_dump(mode="json")}
                if stage_res.run_id not in st.session_state.workbench_run_ids:
                    st.session_state.workbench_run_ids.append(stage_res.run_id)
        except (SDLCFrameworkError, ValueError, OSError) as exc:
            st.error(f"Workbench execution failed: {exc}")

    bundle = st.session_state.workbench_result
    if bundle:
        data = bundle["data"]
        st.divider()
        is_mock = data.get("is_mock", False) or data.get("execution_mode") == ExecutionMode.MOCK.value
        if is_mock:
            st.warning(
                "Mock Mode Result: Generated by a deterministic mock implementation. "
                "Mock results cannot satisfy production quality or delivery gates."
            )
        r1, r2, r3, r4 = st.columns(4)
        r1.metric("Run ID", str(data.get("run_id", ""))[:12], border=True)
        r2.metric("Status", str(data.get("status", "unknown")), border=True)
        r3.metric("Execution mode", str(data.get("execution_mode", "mock")), border=True)
        dur = data.get("duration_seconds", data.get("total_execution_seconds", 0.0))
        r4.metric("Duration", f"{float(dur or 0):.3f}s", border=True)

        wt1, wt2, wt3 = st.tabs(["Structured output", "Execution metrics", "Raw JSON"])
        with wt1:
            st.json(data.get("output", data))
        with wt2:
            st.json(data.get("metrics", {"total_execution_seconds": dur}))
        with wt3:
            st.json(data)

        st.download_button(
            label="Download workbench output (JSON)",
            data=json.dumps(data, indent=2, ensure_ascii=False),
            file_name=f"workbench_{selected_target}_{str(data.get('run_id', 'out'))[:8]}.json",
            mime="application/json",
            key="dl_wb_json",
        )


# --------------------------------------------------
# Centralized Log Viewer (Preserves 8-Stage SDLC Dashboard)
# --------------------------------------------------

_LOG_LEVEL_BADGE_STYLE: dict[str, tuple[str, str]] = {
    "DEBUG": ("#64748b", "#f1f5f9"),
    "INFO": ("#1d4ed8", "#eff6ff"),
    "WARNING": ("#b45309", "#fffbeb"),
    "ERROR": ("#dc2626", "#fef2f2"),
    "CRITICAL": ("#ffffff", "#991b1b"),
}

_LOG_SOURCE_LABELS: dict[str, str] = {
    "application": "Application Log (Unified)",
    "backend": "Backend Log (FastAPI)",
    "frontend": "Frontend Log (Streamlit)",
    "orchestrator": "Orchestrator Log",
    "errors": "Errors Log (ERROR & CRITICAL)",
    "audit": "Audit Log (HITL Approvals & Governance)",
    "jira": "Service: Jira",
    "github": "Service: GitHub",
    "confluence": "Service: Confluence",
    "mcp": "Service: MCP",
    "llm": "Service: LLM Providers",
    "ci": "Service: CI Verification",
    "execution": "Jira Execution Log (Isolated per Issue & Run)",
}


def _render_log_level_pill_html(level: str) -> str:
    lvl = (level or "INFO").upper()
    fg, bg = _LOG_LEVEL_BADGE_STYLE.get(lvl, ("#334155", "#f1f5f9"))
    label = "CRITICAL" if lvl == "CRITICAL" else lvl
    border = "1px solid #7f1d1d" if lvl == "CRITICAL" else f"1px solid {fg}33"
    return (
        f"<span style='display:inline-block;padding:2px 8px;border-radius:999px;"
        f"font-size:0.75rem;font-weight:700;color:{fg};background:{bg};border:{border};'>"
        f"{html.escape(label)}</span>"
    )


def _format_entries_as_text(entries: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in entries:
        ts = item.get("timestamp", "")
        lvl = item.get("level", "INFO")
        svc = item.get("service", "-")
        jira = item.get("jira_issue_key") or "-"
        run_id = item.get("execution_id") or "-"
        phase = item.get("phase") or "-"
        msg = item.get("message", "")
        lines.append(f"{ts} | {lvl:<8} | {svc:<12} | {jira} | {run_id} | {phase} | {msg}")
        if item.get("stack_trace"):
            lines.append(str(item["stack_trace"]))
    return redact_secrets("\n".join(lines))


def _render_log_viewer_content(
    *,
    source: str,
    jira_issue_key: str | None,
    execution_id: str | None,
    phase: str | None,
    level: str | None,
    service_filter: str | None,
    agent_filter: str | None,
    search: str | None,
    limit: int,
) -> None:
    try:
        payload = query_log_entries(
            source=source,
            jira_key=jira_issue_key or None,
            execution_id=execution_id or None,
            phase=phase or None,
            level=None if not level or level == "ALL" else level,
            service=service_filter or None,
            agent=agent_filter or None,
            search=search or None,
            lines=limit,
        )
    except Exception as exc:  # noqa: BLE001
        st.error(f"Could not read logs: {exc}")
        return

    entries: list[dict[str, Any]] = payload.get("entries") or []
    warn_cnt = int(payload.get("warning_count", 0))
    err_cnt = int(payload.get("error_count", 0))
    crit_cnt = sum(1 for e in entries if str(e.get("level", "")).upper() == "CRITICAL")

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Displayed entries", len(entries), border=True)
    k2.metric("Warnings", warn_cnt, border=True)
    k3.metric("Errors / Critical", f"{err_cnt} ({crit_cnt} critical)", border=True)
    k4.metric("Total matched", int(payload.get("total_matched", len(entries))), border=True)

    st.caption(
        f"Log file: `{payload.get('file_path', '')}`"
        + (
            " — showing most recent bounded entries."
            if int(payload.get("total_matched", 0)) > len(entries)
            else ""
        )
    )

    if not entries:
        render_empty_state(
            "No Matching Log Entries",
            "No log entries match the current source and filter criteria. Try lowering the minimum level or clearing search filters.",
            icon="○",
        )
        return

    # Action bar: sanitized downloads
    sanitized_text = _format_entries_as_text(entries)
    sanitized_jsonl = redact_secrets(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in entries)
    )
    safe_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{source}_{jira_issue_key or 'all'}")
    dl1, dl2 = st.columns(2)
    dl1.download_button(
        label="Download sanitized logs (.log)",
        data=sanitized_text,
        file_name=f"capstone_{safe_tag}.log",
        mime="text/plain",
        width="stretch",
        key=f"dl_logs_txt_{safe_tag}",
    )
    dl2.download_button(
        label="Download structured logs (.jsonl)",
        data=sanitized_jsonl,
        file_name=f"capstone_{safe_tag}.jsonl",
        mime="application/x-ndjson",
        width="stretch",
        key=f"dl_logs_jsonl_{safe_tag}",
    )

    tab_stream, tab_raw = st.tabs(["Structured Log Stream", "Copyable Plain Text"])
    with tab_stream:
        rows_html: list[list[str]] = []
        trace_entries: list[dict[str, Any]] = []
        for idx, item in enumerate(reversed(entries), start=1):
            lvl = str(item.get("level", "INFO")).upper()
            ts = html.escape(str(item.get("timestamp", ""))[:23].replace("T", " "))
            svc = html.escape(str(item.get("service") or "-"))
            jira_lbl = html.escape(str(item.get("jira_issue_key") or "-"))
            phase_lbl = html.escape(str(item.get("phase") or item.get("agent") or "-"))
            msg = html.escape(str(item.get("message") or ""))
            rows_html.append([ts, _render_log_level_pill_html(lvl), svc, jira_lbl, phase_lbl, msg])
            if item.get("stack_trace"):
                trace_entries.append({"index": idx, **item})

        st.markdown(
            _styled_html_table(
                ["Timestamp (UTC)", "Level", "Service", "Jira", "Phase / Agent", "Message"],
                rows_html,
                monospace=True,
            ),
            unsafe_allow_html=True,
        )

        if trace_entries:
            st.markdown("#### Stack Traces & Exception Details")
            for tr in trace_entries[:25]:
                header = (
                    f"[{tr.get('level', 'ERROR')}] {str(tr.get('timestamp', ''))[:19]} — "
                    f"{str(tr.get('message', ''))[:90]}"
                )
                with st.expander(header, expanded=False):
                    st.code(redact_secrets(str(tr.get("stack_trace", ""))), language="text")

    with tab_raw:
        st.code(sanitized_text, language="text")


@st.fragment(run_every=3)
def _live_log_viewer_fragment(
    source: str,
    jira_issue_key: str | None,
    execution_id: str | None,
    phase: str | None,
    level: str | None,
    service_filter: str | None,
    agent_filter: str | None,
    search: str | None,
    limit: int,
) -> None:
    st.caption("Live log refresh active (every 3s). Click **Pause live refresh** to freeze the view.")
    _render_log_viewer_content(
        source=source,
        jira_issue_key=jira_issue_key,
        execution_id=execution_id,
        phase=phase,
        level=level,
        service_filter=service_filter,
        agent_filter=agent_filter,
        search=search,
        limit=limit,
    )


def render_centralized_log_viewer() -> None:
    st.title("Centralized Log Viewer", anchor=False)
    st.caption(
        "Inspect unified application, backend, frontend, orchestrator, service, audit, and isolated Jira execution logs."
    )

    sources_meta = list_log_sources()
    executions_map: dict[str, list[dict[str, Any]]] = {}
    for item in sources_meta.get("executions") or []:
        jk = str(item.get("jira_issue_key") or "")
        if jk:
            executions_map.setdefault(jk, []).append(item)
    active_run = st.session_state.active_execution_run or {}
    active_jira = str(active_run.get("jira_issue_key") or "")
    active_run_id = str(active_run.get("run_id") or "")

    with st.container(border=True):
        c_src, c_lvl, c_tail, c_live = st.columns([2.2, 1.1, 1.0, 1.2], vertical_alignment="bottom")
        source_keys = list(_LOG_SOURCE_LABELS.keys())
        selected_source = c_src.selectbox(
            "Log source",
            options=source_keys,
            format_func=lambda k: _LOG_SOURCE_LABELS.get(k, k),
            key="log_viewer_source",
        )
        selected_level = c_lvl.selectbox(
            "Minimum level",
            options=["ALL", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
            key="log_viewer_level",
        )
        tail_limit = c_tail.selectbox(
            "Tail entries",
            options=[50, 100, 200, 500, 1000],
            index=1,
            key="log_viewer_tail",
        )
        live_enabled = c_live.toggle(
            "Live auto-refresh",
            value=False,
            help="When enabled, polls the selected log stream every 3 seconds.",
            key="log_viewer_live_refresh",
        )

        selected_jira: str | None = None
        selected_run_id: str | None = None
        selected_phase: str | None = None

        if selected_source == "execution":
            jira_keys = sorted(executions_map.keys())
            if not jira_keys:
                st.info("No per-Jira execution logs have been created yet. Start an SDLC execution to populate them.")
                return
            default_jira_idx = jira_keys.index(active_jira) if active_jira in jira_keys else 0
            ec1, ec2, ec3 = st.columns(3)
            selected_jira = ec1.selectbox(
                "Jira issue",
                options=jira_keys,
                index=default_jira_idx,
                key="log_viewer_jira_key",
            )
            runs_for_jira = executions_map.get(selected_jira, [])
            run_ids = [r["execution_id"] for r in runs_for_jira]
            default_run_idx = run_ids.index(active_run_id) if active_run_id in run_ids else 0
            selected_run_id = ec2.selectbox(
                "Execution run ID",
                options=run_ids,
                index=default_run_idx,
                key="log_viewer_run_id",
            )
            chosen_run_meta = next((r for r in runs_for_jira if r["execution_id"] == selected_run_id), {})
            phase_options = ["(Full execution log)"] + list(chosen_run_meta.get("phases") or [])
            chosen_phase = ec3.selectbox(
                "Phase log",
                options=phase_options,
                key="log_viewer_phase_file",
            )
            selected_phase = None if chosen_phase == "(Full execution log)" else chosen_phase

        f1, f2, f3, f4 = st.columns([2.0, 1.0, 1.0, 0.9], vertical_alignment="bottom")
        search_text = f1.text_input(
            "Search logs",
            placeholder="Filter by message, Jira key, commit SHA, error...",
            key="log_viewer_search",
        )
        service_filter = f2.text_input(
            "Service filter",
            placeholder="e.g. backend, orchestrator",
            key="log_viewer_service_filter",
        )
        agent_filter = f3.text_input(
            "Agent filter",
            placeholder="e.g. coding_agent, testing_agent",
            key="log_viewer_agent_filter",
        )
        if f4.button("Refresh now", icon=":material/refresh:", width="stretch", key="log_viewer_manual_refresh"):
            st.rerun()

    if live_enabled:
        _live_log_viewer_fragment(
            source=selected_source,
            jira_issue_key=selected_jira,
            execution_id=selected_run_id,
            phase=selected_phase,
            level=selected_level,
            service_filter=service_filter.strip() or None,
            agent_filter=agent_filter.strip() or None,
            search=search_text.strip() or None,
            limit=int(tail_limit),
        )
    else:
        _render_log_viewer_content(
            source=selected_source,
            jira_issue_key=selected_jira,
            execution_id=selected_run_id,
            phase=selected_phase,
            level=selected_level,
            service_filter=service_filter.strip() or None,
            agent_filter=agent_filter.strip() or None,
            search=search_text.strip() or None,
            limit=int(tail_limit),
        )


# --------------------------------------------------
# Sidebar (Navigation Mode, Quick Actions & Governance Controls)
# --------------------------------------------------

jira_ready = bool(
    getattr(settings, "jira_base_url", "")
    and getattr(settings, "jira_email", "")
    and getattr(settings, "jira_api_token", "")
)
target_repo_display = (
    getattr(settings, "target_repo_path", "")
    or getattr(settings, "capstone_target_repo", "")
    or "repos/spring-petclinic"
)

def _render_execution_history_drawer() -> None:
    """Read-only Execution History explorer with filters; never mutates active_execution_run unless opened."""
    saved_runs = [r for r in (st.session_state.saved_execution_runs or []) if isinstance(r, dict)]
    if not saved_runs:
        render_empty_state(
            "No Persisted Executions Loaded",
            "Click 'Load Recent Executions' in the sidebar to inspect execution history from SQLite.",
            icon="◷",
        )
        return

    f1, f2, f3 = st.columns([1.4, 1.2, 1.2], vertical_alignment="bottom")
    jira_q = f1.text_input(
        "Filter by Jira issue",
        placeholder="e.g. CP-2",
        key="hist_filter_jira",
    ).strip().lower()
    all_statuses = sorted({str(r.get("status") or "unknown").lower() for r in saved_runs})
    status_q = f2.selectbox(
        "Filter by status",
        options=["All", *all_statuses],
        key="hist_filter_status",
    )
    date_q = f3.text_input(
        "Filter by date prefix",
        placeholder="YYYY-MM-DD",
        key="hist_filter_date",
    ).strip()

    filtered = []
    for r in saved_runs:
        jk = str(r.get("jira_issue_key") or "")
        st_v = str(r.get("status") or "unknown").lower()
        cr = str(r.get("created_at") or "")
        if jira_q and jira_q not in jk.lower():
            continue
        if status_q != "All" and st_v != status_q:
            continue
        if date_q and not cr.startswith(date_q):
            continue
        filtered.append(r)

    if not filtered:
        render_empty_state(
            "No Matching Historical Executions",
            "Clear or relax the Jira, status, or date filters to view persisted runs.",
            icon="○",
        )
        return

    headers = [
        "Execution ID",
        "Jira",
        "Repository",
        "Branch",
        "Status",
        "Testing Mode",
        "Started",
        "Duration",
        "Quality Score",
        "Corrections",
    ]
    rows_html: list[list[str]] = []
    for r in filtered[:40]:
        bw = r.get("branch_workspace") or {}
        metrics = r.get("metrics") or {}
        score = metrics.get("final_score")
        corr_cnt = len(r.get("correction_history") or [])
        rows_html.append(
            [
                f"<code>{html.escape(str(r.get('run_id') or '-'))}</code>",
                f"<b>{html.escape(str(r.get('jira_issue_key') or '-'))}</b>",
                f"<code>{html.escape(str((r.get('target_repo') or {}).get('local_path') or '-'))}</code>",
                f"<code>{html.escape(str(bw.get('feature_branch') or '-'))}</code>",
                status_pill_html(r.get("status")),
                f"<code>{html.escape(str(r.get('testing_mode') or 'basic').upper())}</code>",
                html.escape(str(r.get("created_at") or "-")[:19].replace("T", " ")),
                html.escape(format_duration_or_unavailable(metrics.get("automated_execution_seconds"))),
                html.escape(f"{float(score):.1f}" if score is not None else "Not Available"),
                str(corr_cnt),
            ]
        )
    st.markdown(_styled_html_table(headers, rows_html), unsafe_allow_html=True)

    run_map = {
        f"{r.get('jira_issue_key', '?')} · {r.get('run_id', '')} ({r.get('status', '')})": r
        for r in filtered[:40]
        if r.get("run_id")
    }
    if run_map:
        ic1, ic2, ic3 = st.columns([2.4, 1.0, 1.0], vertical_alignment="bottom")
        chosen_lbl = ic1.selectbox(
            "Select historical execution",
            options=list(run_map.keys()),
            key="hist_inspect_select",
        )
        if ic2.button("Inspect (Read-Only)", icon=":material/visibility:", width="stretch", key="hist_inspect_ro_btn"):
            st.session_state.inspected_execution_run = run_map[chosen_lbl]
        if ic3.button("Load as Active", type="primary", icon=":material/open_in_new:", width="stretch", key="hist_load_active_btn"):
            chosen_rec = run_map[chosen_lbl]
            rid = str(chosen_rec.get("run_id") or "")
            if rid:
                _open_execution_run(rid, fallback_record=chosen_rec)

    inspected = st.session_state.get("inspected_execution_run")
    if isinstance(inspected, dict) and inspected.get("run_id"):
        with st.container(border=True):
            st.markdown(
                f"**Read-Only Inspection:** `{inspected.get('run_id')}` "
                f"({inspected.get('jira_issue_key') or '-'}) &nbsp; {status_pill_html(inspected.get('status'))}",
                unsafe_allow_html=True,
            )
            st.caption("Inspecting a historical run does not alter your currently active execution.")
            im1, im2, im3, im4 = st.columns(4)
            im1.metric("Branch", str((inspected.get("branch_workspace") or {}).get("feature_branch") or "-"), border=True)
            im2.metric("Testing Mode", str(inspected.get("testing_mode") or "basic").upper(), border=True)
            im3.metric("Corrections", len(inspected.get("correction_history") or []), border=True)
            im4.metric("Events", len(inspected.get("events") or []), border=True)
            if inspected.get("failure_reason"):
                st.caption(f"Recorded notice: {inspected['failure_reason']}")
            if st.button("Close Read-Only Inspection", key="hist_close_ro_btn"):
                st.session_state.inspected_execution_run = None
                st.rerun()


execution_mode_choice = str(
    st.session_state.get("dashboard_execution_mode") or "Integrated SDLC Workflow"
)

with st.sidebar:
    st.markdown("### :material/hub: Agentic SDLC Control Centre")
    st.caption("Enterprise Software Engineering Platform")
    st.divider()

    with st.expander("Project Configuration", icon=":material/tune:", expanded=True):
        st.caption(
            f"**Repository:** `{target_repo_display}`  \n"
            f"**Base branch:** `{getattr(settings, 'target_repo_base_branch', 'main') or 'main'}`  \n"
            f"**Jira project:** `{getattr(settings, 'jira_project_key', 'CP') or 'CP'}`  \n"
            f"**LLM:** `{settings.llm_provider} / {settings.llm_model}`  \n"
            f"**Testing default:** `{str(getattr(settings, 'testing_mode', 'basic') or 'basic').upper()}`"
        )
        refresh_github_on_plan = st.checkbox(
            "Refresh live GitHub MCP during planning",
            value=False,
            help="When unchecked, planning uses the cached Knowledge Base and GitHub sidecar.",
            key="sidebar_refresh_gh_on_plan",
        )
        if st.button("Load Repo KB & GitHub Context", icon=":material/menu_book:", width="stretch", key="sb_load_kb"):
            fetch_repository_context(refresh_kb=False, refresh_github=False)
        if st.button("Refresh Live GitHub MCP", icon=":material/sync:", width="stretch", key="sb_refresh_gh"):
            fetch_repository_context(refresh_kb=False, refresh_github=True)

    with st.expander("Monitoring & Health", icon=":material/monitoring:", expanded=False):
        st.toggle(
            "Show Agent Activity Timeline",
            key="show_activity_drawer",
        )
        if st.button("Check Backend Health", icon=":material/health_and_safety:", width="stretch", key="sb_check_health"):
            try:
                h_resp = requests.get(f"{API_BASE_URL}/health", timeout=8)
                h_resp.raise_for_status()
                st.session_state.backend_health = {
                    "checked": True,
                    "ok": True,
                    "checked_at": datetime.now(UTC).strftime("%H:%M:%S UTC"),
                    "payload": h_resp.json() if h_resp.content else {},
                }
                st.success("Backend healthy and responsive.")
            except requests.RequestException as exc:
                st.session_state.backend_health = {
                    "checked": True,
                    "ok": False,
                    "checked_at": datetime.now(UTC).strftime("%H:%M:%S UTC"),
                    "error": extract_error_detail(exc),
                }
                st.error(f"Backend unreachable: {extract_error_detail(exc)}")

        bh = st.session_state.backend_health
        if isinstance(bh, dict) and bh.get("checked"):
            st.caption(
                f"Last check: `{bh.get('checked_at', '-')}` — "
                + ("Healthy" if bh.get("ok") else f"Unavailable ({bh.get('error', 'error')})")
            )

    with st.expander("Settings & About", icon=":material/settings:", expanded=False):
        st.caption(
            "**Light / Dark Mode:** Toggle anytime via the top-right Streamlit menu (**⋮ → Settings → Theme**)."
        )
        st.session_state.live_refresh_seconds = int(
            st.select_slider(
                "Live status refresh interval (s)",
                options=[3, 5, 10, 15],
                value=int(st.session_state.get("live_refresh_seconds") or 5),
                key="sb_refresh_interval",
            )
        )
        if st.button("Clear Current Results", icon=":material/delete_sweep:", width="stretch", key="sb_clear_results"):
            st.session_state.planning_result = None
            st.session_state.ui_duration = 0.0
            st.session_state.jira_preview = None
            st.session_state.repo_context_snapshot = None
            st.session_state.active_execution_run = None
            st.session_state.active_execution_id = None
            st.session_state.jira_overview_data = None
            st.session_state.selected_jira_history = []
            st.session_state.inspected_execution_run = None
            st.session_state.active_stage = None
            st.session_state.stage_user_selected = False
            if "run_id" in st.query_params:
                del st.query_params["run_id"]
            st.rerun()
        st.divider()
        st.caption(f"**Capstone Research:** *{CAPSTONE_RESEARCH_TITLE}*")


# Resume persisted run on browser refresh via query param without restarting the workflow
_query_run_id = st.query_params.get("run_id")
if (
    isinstance(_query_run_id, str)
    and _query_run_id.strip()
    and st.session_state.active_execution_run is None
):
    _restored = fetch_execution_run(_query_run_id.strip())
    if isinstance(_restored, dict) and st.session_state.planning_result is None:
        st.session_state.planning_result = _build_planning_result_from_run(_restored)


# --------------------------------------------------
# Main Application Body
# --------------------------------------------------


def _render_integrated_workflow_body() -> None:
    if st.session_state.get("dashboard_execution_mode") != "Integrated SDLC Workflow":
        return

    p_res = st.session_state.planning_result
    run = st.session_state.active_execution_run
    repo_ctx = (p_res or {}).get("repository_context") or st.session_state.repo_context_snapshot

    stage_statuses = compute_eight_stage_statuses(
        planning_result=p_res,
        repo_context_snapshot=st.session_state.repo_context_snapshot,
        jira_preview=st.session_state.jira_preview,
        execution_run=run,
        llm_configured=bool(settings.llm_provider and settings.llm_model),
    )
    overall_pct, completed_cnt, total_stages = compute_overall_dashboard_progress(stage_statuses)

    if not st.session_state.stage_user_selected or st.session_state.active_stage not in STAGE_BY_ID:
        active_stage_id = resolve_default_active_stage(planning_result=p_res, execution_run=run)
        st.session_state.active_stage = active_stage_id
    else:
        active_stage_id = st.session_state.active_stage

    active_spec = STAGE_BY_ID[active_stage_id]
    jira_ticket_key = (
        (run or {}).get("jira_issue_key")
        or ((p_res or {}).get("jira_ticket") or {}).get("key")
        or "Not linked"
    )
    jira_summary = (
        ((run or {}).get("requirement") or {}).get("title")
        or ((p_res or {}).get("requirement") or {}).get("title")
        or None
    )
    thread_id = (p_res or {}).get("thread_id") or "Not started"
    active_target = ((run or {}).get("target_repo") or {}).get("local_path") or target_repo_display
    env_label = os.getenv("SDLC_ENVIRONMENT", "Enterprise Local")

    # Top Control Centre Header & Executive Summary KPI Strip
    with st.container(border=True):
        def _refresh_cb(rid: str) -> None:
            fetch_execution_run(rid)
            st.rerun()

        render_control_centre_header(
            environment_label=env_label,
            backend_health=st.session_state.backend_health,
            execution_run=run,
            on_refresh_run=_refresh_cb,
        )
        render_executive_summary_strip(
            active_stage_label=f"{active_spec.order}. {active_spec.title}",
            overall_pct=overall_pct,
            completed_stages=completed_cnt,
            total_stages=total_stages,
            jira_ticket_key=str(jira_ticket_key),
            jira_summary=str(jira_summary) if jira_summary else None,
            target_repository=str(active_target),
            thread_id=str(thread_id),
            execution_run=run,
        )

    # Optional Jira Overview drawer when user explicitly loaded it
    if st.session_state.jira_overview_data is not None:
        with st.expander("Jira SDLC Overview Dashboard", expanded=True):
            render_jira_overview_dashboard(st.session_state.jira_overview_data)

    # Optional Read-Only Execution History Explorer
    if st.session_state.show_history_drawer:
        with st.expander("Execution History Explorer", expanded=True):
            _render_execution_history_drawer()

    # Optional Live Agent Activity Timeline Drawer
    if st.session_state.show_activity_drawer:
        with st.expander("Live Agent Activity Timeline", expanded=True):
            render_agent_activity_timeline(
                (run or {}).get("events") or [],
                key_prefix="global_timeline",
                title=None,
            )

    # Horizontal 8-Stage Progress Ribbon with connecting indicators & stage durations
    render_eight_stage_ribbon(
        stage_specs=EIGHT_STAGE_REGISTRY,
        stage_statuses=stage_statuses,
        active_stage_id=active_stage_id,
        planning_result=p_res,
        execution_run=run,
        on_select_stage=_select_stage,
        render_badge_fn=render_stage_status_badge,
    )

    st.divider()

    # Active Stage Header & Contextual Execution Notice
    render_stage_header_bar(
        stage_order=active_spec.order,
        stage_title=active_spec.title,
        stage_description=active_spec.description,
        stage_status=stage_statuses[active_stage_id],
        render_badge_fn=render_stage_status_badge,
    )

    if run and run.get("failure_reason"):
        reason_text = str(run["failure_reason"])
        st.error(f"**Execution Notice:** {reason_text}")
        conflict_match = re.search(r"belongs to another active execution ['\"]([A-Za-z0-9_-]+)['\"]", reason_text)
        if conflict_match:
            owner_run_id = conflict_match.group(1)
            branch_match = re.search(r"Branch ['\"]([^'\"]+)['\"]", reason_text)
            _render_recovery_action_panel(
                owner_run_id=owner_run_id,
                fallback_jira=str(jira_ticket_key),
                fallback_branch=branch_match.group(1) if branch_match else "-",
                fallback_reason=reason_text,
                planning_result=p_res,
                key_prefix="owner",
            )

    # Delegate cleanly to centralized stage renderer
    render_ctx = {
        "planning_result": p_res,
        "execution_run": run,
        "repo_ctx": repo_ctx,
        "stage_statuses": stage_statuses,
        "target_repo_display": target_repo_display,
        "jira_ready": jira_ready,
        "refresh_github_on_plan": refresh_github_on_plan,
    }
    STAGE_RENDERERS[active_stage_id](render_ctx)


def _format_live_elapsed(iso_ts: str | None) -> str:
    """Format elapsed wall-clock time since an ISO-8601 timestamp as 'Xm Ys' or 'Ys'."""
    if not iso_ts:
        return "0s"
    try:
        raw = str(iso_ts).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        elapsed_secs = max(0, int((datetime.now(UTC) - dt).total_seconds()))
        mins, secs = divmod(elapsed_secs, 60)
        return f"{mins}m {secs:02d}s" if mins else f"{secs}s"
    except (TypeError, ValueError):
        return "running"


def _render_live_wait_banner(run: dict[str, Any] | None) -> None:
    """Display a clear, calm live progress and wait banner while execution runs asynchronously."""
    if not isinstance(run, dict):
        return
    run_status = str(run.get("status") or "").lower()
    rem = run.get("ci_remediation") or {}
    rem_active = bool(rem.get("in_progress"))
    if run_status not in {"queued", "running", "retrying"} and not rem_active:
        return

    active_stage_rec: dict[str, Any] | None = None
    for st_rec in run.get("stages") or []:
        if str(st_rec.get("status") or "").lower() in {"running", "retrying"}:
            active_stage_rec = st_rec
            break

    jira_lbl = str(run.get("jira_issue_key") or "execution")
    elapsed_run = _format_live_elapsed(run.get("created_at"))
    if rem_active:
        stage_lbl = "CI Failure Remediation"
        activity = str(rem.get("current_phase") or "analysing failed CI job logs and applying remediation")
        attempt_txt = f" (attempt {int(rem.get('attempt_count') or 0) + 1}/{int(rem.get('max_attempts') or 3)})"
        elapsed_stage = _format_live_elapsed(rem.get("last_updated_at") or run.get("updated_at"))
    elif active_stage_rec:
        stage_lbl = str(active_stage_rec.get("label") or active_stage_rec.get("name") or "Execution")
        activity = str(active_stage_rec.get("current_activity") or active_stage_rec.get("summary") or "in progress")
        corr_used = len(run.get("correction_history") or [])
        max_corr = int(run.get("max_correction_attempts") or 3)
        attempt_txt = f" — auto-correction {corr_used}/{max_corr}" if corr_used else ""
        elapsed_stage = _format_live_elapsed(active_stage_rec.get("started_at"))
    else:
        stage_lbl = str(run.get("current_stage") or "Execution").replace("_", " ").title()
        activity = "preparing workflow stage"
        attempt_txt = ""
        elapsed_stage = elapsed_run

    st.info(
        f"**Current step:** {stage_lbl}{attempt_txt} (`{activity}`)  \n"
        f"**Elapsed:** {elapsed_run} total ({elapsed_stage} on current step)  \n"
        "Please wait — build, test execution, baseline verification, and automatic self-healing typically take "
        "**1–3 minutes** (up to 5 minutes on the first Maven/Gradle run). "
        "This dashboard refreshes automatically every **5 seconds**; no manual action or parameters are needed.",
        title=f"Running {jira_lbl} in background — please wait",
        icon=":material/hourglass_top:",
    )


@st.fragment(run_every=5)
def _live_integrated_fragment(run_id: str) -> None:
    """Auto-refresh active execution runs every 5s; exits polling cleanly once paused/terminal."""
    latest = fetch_execution_run(run_id, silent=True) or st.session_state.active_execution_run
    if isinstance(latest, dict):
        run_status = str(latest.get("status") or "")
        rem_active = bool((latest.get("ci_remediation") or {}).get("in_progress"))
        if not rem_active and (
            run_status in TERMINAL_RUN_STATUSES
            or run_status
            in {
                "awaiting_human_approval",
                "awaiting_authorization",
                "changes_requested",
            }
        ):
            st.session_state.active_execution_run = latest
            st.rerun()
    _render_live_wait_banner(latest if isinstance(latest, dict) else st.session_state.active_execution_run)
    _render_integrated_workflow_body()


def _render_top_workspace_nav(current_mode: str) -> None:
    """Compact one-click top workspace bar (Home · SDLC Workflow · Stage Workbench · Log Viewer)."""
    st.markdown(
        '<div style="font-size:2rem;line-height:1.2;font-weight:800;margin:0.25rem 0 0.75rem 0;letter-spacing:-0.02em;">Enterprise Agentic AI-SDLC</div>',
        unsafe_allow_html=True,
    )
    tabs = [
        ("Home", "Home", ":material/home:", "top_nav_home"),
        ("Integrated SDLC Workflow", "SDLC Workflow", ":material/account_tree:", "top_nav_workflow"),
        ("Metrics", "Metrics", ":material/analytics:", "top_nav_metrics"),
        ("Independent Stage Development Workbench", "Stage Workbench", ":material/science:", "top_nav_workbench"),
        ("Centralized Log Viewer", "Log Viewer", ":material/receipt_long:", "top_nav_logs"),
    ]
    cols = st.columns(len(tabs), gap="small")
    for col, (mode_val, label, icon, key) in zip(cols, tabs, strict=True):
        is_sel = current_mode == mode_val
        if col.button(
            label,
            icon=icon,
            type="primary" if is_sel else "secondary",
            width="stretch",
            key=key,
        ) and not is_sel:
            st.session_state["_pending_mode_switch"] = mode_val
            st.rerun()


_render_top_workspace_nav(execution_mode_choice)

if execution_mode_choice == "Home":
    if st.session_state.jira_overview_data is not None:
        with st.expander("Jira SDLC Overview Dashboard", expanded=True):
            render_jira_overview_dashboard(st.session_state.jira_overview_data)

    def _home_manage_environment() -> None:
        st.session_state.show_environment_editor = not st.session_state.show_environment_editor
        st.rerun()

    def _home_load_runs() -> None:
        loaded = _load_recent_executions(open_drawer_if_workflow=False)
        if loaded:
            st.session_state["_pending_toast"] = f"Loaded {len(loaded)} persisted execution(s)."
            st.rerun()

    def _home_open_run(rid: str) -> None:
        cached = next(
            (r for r in (st.session_state.saved_execution_runs or []) if isinstance(r, dict) and r.get("run_id") == rid),
            None,
        )
        _open_execution_run(rid, fallback_record=cached)

    def _home_view_logs(jira_k: str, rid: str) -> None:
        st.session_state["_pending_log_target"] = (jira_k, rid)
        st.session_state["_pending_mode_switch"] = "Centralized Log Viewer"
        st.rerun()

    def _home_new_req() -> None:
        st.session_state["_pending_stage"] = ("requirement", True)
        st.session_state["_pending_mode_switch"] = "Integrated SDLC Workflow"
        st.rerun()

    def _home_open_workflow() -> None:
        st.session_state["_pending_mode_switch"] = "Integrated SDLC Workflow"
        st.rerun()

    def _home_jira_overview(include_live: bool) -> None:
        fetch_jira_overview(include_live_jira=include_live)
        st.rerun()

    def _home_recover_abandoned() -> None:
        try:
            res = requests.post(f"{API_BASE_URL}/executions/recover", timeout=20)
            res.raise_for_status()
            info = res.json()
            st.session_state["_pending_toast"] = (
                f"Recovery check complete: {info.get('recovered_count', 0)} run(s) assessed."
            )
            st.rerun()
        except requests.RequestException as exc:
            st.error(f"Recovery failed: {extract_error_detail(exc)}")

    render_control_centre_home(
        saved_runs=st.session_state.saved_execution_runs,
        active_run=st.session_state.active_execution_run,
        target_repo_display=target_repo_display,
        base_branch=getattr(settings, "target_repo_base_branch", "main") or "main",
        llm_provider=settings.llm_provider or "Unset",
        llm_model=settings.llm_model or "Unset",
        default_testing_mode=str(getattr(settings, "testing_mode", "basic") or "basic"),
        jira_ready=jira_ready,
        on_load_runs=_home_load_runs,
        on_open_run=_home_open_run,
        on_view_run_logs=_home_view_logs,
        on_start_new_requirement=_home_new_req,
        on_open_workflow=_home_open_workflow,
        on_load_jira_overview=_home_jira_overview,
        on_recover_abandoned=_home_recover_abandoned,
    )
elif execution_mode_choice == "Independent Stage Development Workbench":
    with st.container(border=True):
        render_control_centre_header(
            environment_label=os.getenv("SDLC_ENVIRONMENT", "Enterprise Local"),
            backend_health=st.session_state.backend_health,
            execution_run=st.session_state.active_execution_run,
            on_refresh_run=None,
        )
    render_independent_stage_workbench()
elif execution_mode_choice == "Metrics":
    with st.container(border=True):
        render_control_centre_header(
            environment_label=os.getenv("SDLC_ENVIRONMENT", "Enterprise Local"),
            backend_health=st.session_state.backend_health,
            execution_run=st.session_state.active_execution_run,
            on_refresh_run=None,
        )

    def _metrics_upsert_run(updated_run: dict[str, Any]) -> None:
        rid = str(updated_run.get("run_id") or "")
        if not rid:
            return
        runs_list = list(st.session_state.saved_execution_runs or [])
        replaced = False
        for idx, item in enumerate(runs_list):
            if isinstance(item, dict) and str(item.get("run_id") or "") == rid:
                runs_list[idx] = updated_run
                replaced = True
                break
        if not replaced:
            runs_list.insert(0, updated_run)
        st.session_state.saved_execution_runs = runs_list
        if (
            isinstance(st.session_state.active_execution_run, dict)
            and str(st.session_state.active_execution_run.get("run_id") or "") == rid
        ):
            st.session_state.active_execution_run = updated_run

    def _metrics_load_runs() -> None:
        loaded = _load_recent_executions(open_drawer_if_workflow=False)
        if loaded:
            st.session_state["_pending_toast"] = f"Loaded {len(loaded)} executed task(s) for comparison."
            st.rerun()

    def _metrics_estimate_single(rid: str, force: bool) -> None:
        try:
            with st.spinner(f"Estimating manual SDLC effort via LLM for {rid}..."):
                resp = requests.post(
                    f"{API_BASE_URL}/executions/{requests.utils.quote(rid, safe='')}/estimate-manual-effort",
                    json={"force": bool(force)},
                    timeout=120,
                )
                resp.raise_for_status()
                updated = resp.json()
            if isinstance(updated, dict):
                _metrics_upsert_run(updated)
                est = updated.get("manual_effort_estimate") or {}
                mins = est.get("total_manual_minutes")
                jk = updated.get("jira_issue_key") or rid
                st.session_state["_pending_toast"] = (
                    f"Estimated manual effort for {jk}: {float(mins):.1f} min ({est.get('complexity_tier', '')})."
                    if mins is not None
                    else f"Updated manual effort estimate for {jk}."
                )
                st.rerun()
        except requests.RequestException as exc:
            st.error(f"Could not estimate manual effort for '{rid}': {extract_error_detail(exc)}")

    def _metrics_estimate_batch(run_ids: list[str]) -> None:
        succeeded = 0
        errors: list[str] = []
        with st.spinner(f"Estimating manual SDLC effort via LLM for {len(run_ids)} task(s)..."):
            for rid in run_ids:
                try:
                    resp = requests.post(
                        f"{API_BASE_URL}/executions/{requests.utils.quote(rid, safe='')}/estimate-manual-effort",
                        json={"force": False},
                        timeout=120,
                    )
                    resp.raise_for_status()
                    updated = resp.json()
                    if isinstance(updated, dict):
                        _metrics_upsert_run(updated)
                        succeeded += 1
                except requests.RequestException as exc:
                    errors.append(f"{rid}: {extract_error_detail(exc)}")
        if errors:
            st.error(f"Completed {succeeded}/{len(run_ids)} estimate(s). Errors:\n" + "\n".join(f"- {e}" for e in errors[:5]))
        if succeeded:
            st.session_state["_pending_toast"] = f"Generated LLM manual effort estimates for {succeeded} task(s)."
            st.rerun()

    def _metrics_open_run(rid: str) -> None:
        cached = next(
            (r for r in (st.session_state.saved_execution_runs or []) if isinstance(r, dict) and r.get("run_id") == rid),
            None,
        )
        _open_execution_run(rid, fallback_record=cached)

    render_metrics_comparison_dashboard(
        saved_runs=st.session_state.saved_execution_runs,
        active_run=st.session_state.active_execution_run,
        on_load_runs=_metrics_load_runs,
        on_estimate_run=_metrics_estimate_single,
        on_estimate_batch=_metrics_estimate_batch,
        on_open_run=_metrics_open_run,
    )

elif execution_mode_choice == "Centralized Log Viewer":
    with st.container(border=True):
        render_control_centre_header(
            environment_label=os.getenv("SDLC_ENVIRONMENT", "Enterprise Local"),
            backend_health=st.session_state.backend_health,
            execution_run=st.session_state.active_execution_run,
            on_refresh_run=None,
        )
    render_centralized_log_viewer()
else:
    _active_run = st.session_state.active_execution_run
    if (
        isinstance(_active_run, dict)
        and _active_run.get("run_id")
        and (
            str(_active_run.get("status") or "") in {"queued", "running", "retrying"}
            or bool((_active_run.get("ci_remediation") or {}).get("in_progress"))
        )
    ):
        _live_integrated_fragment(str(_active_run["run_id"]))
    else:
        _render_integrated_workflow_body()
