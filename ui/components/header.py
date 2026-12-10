"""Enterprise Control Centre top header and Executive Summary KPI strip."""

from __future__ import annotations

import html
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import streamlit as st

from ui.components.status_cards import status_pill_html

CAPSTONE_RESEARCH_TITLE = (
    "Coding Agents in Enterprise SDLC: Guardrails, Review Load, and Real Productivity on Private Repositories."
)


def _format_elapsed(run: dict[str, Any] | None) -> str:
    if not isinstance(run, dict):
        return "Not Available"
    metrics = run.get("metrics") or {}
    auto_secs = metrics.get("automated_execution_seconds")
    if isinstance(auto_secs, (int, float)) and auto_secs > 0:
        secs_int = round(auto_secs)
        mins, secs = divmod(secs_int, 60)
        return f"{mins}m {secs:02d}s" if mins else f"{secs}s"
    created = run.get("created_at")
    if not created:
        return "Not Available"
    try:
        raw = str(created).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        start_dt = datetime.fromisoformat(raw)
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=UTC)
        end_raw = run.get("completed_at") or run.get("updated_at")
        status = str(run.get("status") or "").lower()
        if end_raw and status not in {"queued", "running", "retrying"}:
            er = str(end_raw).strip()
            if er.endswith("Z"):
                er = er[:-1] + "+00:00"
            end_dt = datetime.fromisoformat(er)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=UTC)
        else:
            end_dt = datetime.now(UTC)
        secs_int = max(0, int((end_dt - start_dt).total_seconds()))
        mins, secs = divmod(secs_int, 60)
        return f"{mins}m {secs:02d}s" if mins else f"{secs}s"
    except (TypeError, ValueError):
        return "Not Available"


def _agent_progress_summary(run: dict[str, Any] | None) -> str:
    if not isinstance(run, dict):
        return "Not Available"
    stages = run.get("stages") or []
    if not stages:
        return "Not Available"
    completed = sum(1 for s in stages if str(s.get("status") or "").lower() in {"completed", "passed"})
    running = sum(1 for s in stages if str(s.get("status") or "").lower() in {"running", "retrying"})
    if running:
        return f"{running} active · {completed}/{len(stages)} done"
    return f"{completed}/{len(stages)} completed"


def _format_tokens_summary(run: dict[str, Any] | None) -> str:
    if not isinstance(run, dict):
        return "Not Available"
    metrics = run.get("metrics") or {}
    tok = metrics.get("total_tokens")
    if tok is None:
        return "Not Available"
    try:
        return f"{int(tok):,}"
    except (TypeError, ValueError):
        return "Not Available"


def _format_cost_summary(run: dict[str, Any] | None) -> tuple[str, str]:
    """Return (label, value) distinguishing actual vs estimated LLM cost; never fabricates."""
    if not isinstance(run, dict):
        return ("LLM cost", "Not Available")
    metrics = run.get("metrics") or {}
    actual_cost = metrics.get("provider_cost_usd")
    if actual_cost is not None:
        try:
            return ("LLM cost (measured)", f"${float(actual_cost):.4f}")
        except (TypeError, ValueError):
            pass
    est_cost = metrics.get("estimated_cost_usd")
    if est_cost is not None:
        try:
            return ("LLM cost (estimated)", f"~${float(est_cost):.4f}")
        except (TypeError, ValueError):
            pass
    return ("LLM cost", "Not Available")


def render_control_centre_header(
    *,
    environment_label: str,
    backend_health: dict[str, Any] | None,
    execution_run: dict[str, Any] | None,
    on_refresh_run: Callable[[str], None] | None = None,
    show_about: bool = True,
) -> None:
    """Render the clean enterprise header bar without making passive network calls."""
    run = execution_run if isinstance(execution_run, dict) else {}
    run_id = str(run.get("run_id") or "")
    run_status = str(run.get("status") or ("idle" if not run else "pending"))

    # Passive backend status indicator (only shows Verified if user checked health or loaded backend state)
    if isinstance(backend_health, dict) and backend_health.get("checked"):
        be_status = "connected" if backend_health.get("ok") else "failed"
        be_label = "Backend Healthy" if backend_health.get("ok") else "Backend Unreachable"
    elif run_id:
        be_status = "verified"
        be_label = "Backend Active"
    else:
        be_status = "configured"
        be_label = "Backend Configured"

    run_pill_label = f"Run: {run_status.replace('_', ' ').title()}" if run_id else "No Active Run"
    run_pill_html = status_pill_html(run_status if run_id else "not_started", custom_label=run_pill_label)

    h_left, h_right = st.columns([3.4, 1.4], vertical_alignment="center")
    with h_left:
        st.markdown(
            '<div class="sdlc-brand-row">'
            "<div>"
            '<div class="sdlc-brand-title">Agentic SDLC Control Centre</div>'
            '<div class="sdlc-brand-subtitle">Enterprise Software Engineering Platform · '
            "Start → Requirement → Plan → Implementation → Testing → Review → Quality → DoD Criteria</div>"
            "</div>"
            "</div>"
            '<div class="sdlc-meta-strip">'
            f'<span class="sdlc-env-tag">{html.escape(environment_label)}</span>'
            f"{status_pill_html(be_status, custom_label=be_label)}"
            f"{run_pill_html}"
            "</div>",
            unsafe_allow_html=True,
        )

    with h_right:
        act_cols = st.columns([1.3, 1.0], gap="small") if show_about else [st.container()]
        with act_cols[0]:
            if (
                run_id
                and on_refresh_run is not None
                and st.button(
                    "Refresh live run",
                    icon=":material/refresh:",
                    width="stretch",
                    key="hdr_refresh_run",
                )
            ):
                on_refresh_run(run_id)
        if show_about:
            with act_cols[1], st.popover("About", icon=":material/info:", width="stretch"):
                    st.markdown("#### Agentic SDLC Control Centre")
                    st.caption("Enterprise Software Engineering Platform")
                    st.markdown(f"**Capstone Research Project:**  \n*{CAPSTONE_RESEARCH_TITLE}*")
                    st.markdown(
                        "**Architecture:** Eight-stage controlled agentic workflow with deterministic "
                        "testing & validation guardrails, mandatory GitHub CI verification, REAV-ready "
                        "code review, and two explicit Human-in-the-Loop approval gates (HITL 1 & HITL 2)."
                    )
                    st.caption(
                        "Theme Tip: Switch between Light and Dark mode anytime via the top-right "
                        "Streamlit menu (**⋮ → Settings → Choose app theme**)."
                    )


def render_executive_summary_strip(
    *,
    active_stage_label: str,
    overall_pct: float,
    completed_stages: int,
    total_stages: int,
    jira_ticket_key: str,
    jira_summary: str | None,
    target_repository: str,
    thread_id: str,
    execution_run: dict[str, Any] | None,
) -> None:
    """Render the compact Executive Summary KPI strip and overall progress bar."""
    run = execution_run if isinstance(execution_run, dict) else {}
    run_id = str(run.get("run_id") or "None")
    bw = run.get("branch_workspace") or {}
    branch_name = str(bw.get("feature_branch") or "Not created")
    pr = run.get("pull_request") or {}
    pr_num = pr.get("pr_number")
    pr_url = pr.get("pr_url")

    progress_clamped = min(max(float(overall_pct) / 100.0, 0.0), 1.0)
    st.progress(
        progress_clamped,
        text=(
            f"Overall SDLC Progress: {overall_pct:.0f}% "
            f"({completed_stages}/{total_stages} primary stages completed)"
            + (f" · {jira_ticket_key}: {jira_summary[:72]}" if jira_summary else "")
        ),
    )

    # Row 1: Core workflow identity & context (preserves exact metric labels used by tests)
    r1 = st.columns(5, gap="small")
    r1[0].metric("Active stage", active_stage_label, border=True)
    r1[1].metric("Jira ticket", str(jira_ticket_key), border=True)
    r1[2].metric("Target repository", str(target_repository), border=True)
    r1[3].metric("Workflow thread ID", str(thread_id)[:14], border=True)
    r1[4].metric("Execution run ID", str(run_id)[:14], border=True)

    # Row 2: Live execution telemetry (only shows real values or 'Not Available')
    cost_label, cost_val = _format_cost_summary(run if run else None)
    r2 = st.columns(5, gap="small")
    r2[0].metric("Feature branch", branch_name if len(branch_name) <= 22 else f"{branch_name[:19]}...", border=True)
    r2[1].metric("Elapsed time", _format_elapsed(run if run else None), border=True)
    r2[2].metric("Agent phases", _agent_progress_summary(run if run else None), border=True)
    r2[3].metric("LLM tokens", _format_tokens_summary(run if run else None), border=True)
    r2[4].metric(cost_label, cost_val, border=True)

    if pr_num and pr_url:
        st.caption(f"Linked Pull Request: [PR #{pr_num}]({pr_url}) · Branch `{branch_name}`")
