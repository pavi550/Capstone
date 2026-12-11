"""Refined Control Centre Home Tab with interactive, clickable execution cards and details."""

from __future__ import annotations

import html
from collections.abc import Callable
from typing import Any

import streamlit as st

from coding_agent.config import REPO_ROOT
from ui.components.environment_editor import render_environment_editor
from ui.components.header import CAPSTONE_RESEARCH_TITLE
from ui.components.status_cards import (
    render_empty_state,
    render_styled_table,
    status_pill_html,
)


def _short_duration(seconds_val: Any) -> str:
    if seconds_val is None:
        return "—"
    try:
        secs = float(seconds_val)
    except (TypeError, ValueError):
        return "—"
    if secs < 0:
        return "—"
    if secs >= 60:
        mins, rem = divmod(round(secs), 60)
        return f"{mins}m {rem:02d}s"
    return f"{secs:.1f}s"


def _status_bucket(raw_status: str | None) -> str:
    s = str(raw_status or "").strip().lower()
    if s == "completed":
        return "Completed"
    if s in {"queued", "running", "retrying"}:
        return "Running"
    if s in {"awaiting_human_approval", "awaiting_authorization", "changes_requested"}:
        return "Awaiting Approval"
    if s in {"blocked", "failed", "rejected", "interrupted"}:
        return "Blocked / Failed"
    if s in {"cancelled", "canceled"}:
        return "Cancelled"
    return "Other"


def _render_inline_execution_details(run: dict[str, Any]) -> None:
    """Render concise stage-by-stage, testing, CI, and commit details inside a Home card."""
    stages = run.get("stages") or []
    test_ev = run.get("testing_evidence") or {}
    val_ev = run.get("validation_evidence") or {}
    ci = run.get("ci_record") or {}
    pr = run.get("pull_request") or {}
    bw = run.get("branch_workspace") or {}
    metrics = run.get("metrics") or {}

    d1, d2, d3, d4 = st.columns(4)
    d1.metric(
        "Tests passed",
        (
            f"{int(test_ev.get('passed_tests') or 0)}/{int(test_ev.get('total_tests') or 0)}"
            if test_ev
            else "Not Run"
        ),
        border=True,
    )
    d2.metric(
        "Validation",
        str(val_ev.get("status") or "not_run").replace("_", " ").title(),
        border=True,
    )
    d3.metric(
        "CI status",
        str(ci.get("status") or "not_started").replace("_", " ").title(),
        border=True,
    )
    score = metrics.get("final_score")
    d4.metric(
        "Quality score",
        f"{float(score):.1f}" if score is not None else "Not Available",
        border=True,
    )

    if bw.get("feature_branch") or run.get("current_commit_sha") or pr.get("pr_url"):
        parts: list[str] = []
        if bw.get("feature_branch"):
            parts.append(f"**Branch:** `{bw['feature_branch']}`")
        if run.get("current_commit_sha"):
            parts.append(f"**Head SHA:** `{str(run['current_commit_sha'])[:12]}`")
        if pr.get("pr_number") and pr.get("pr_url"):
            parts.append(f"**PR:** [#{pr['pr_number']}]({pr['pr_url']})")
        st.caption(" · ".join(parts))

    if stages:
        stage_rows = [
            [
                f"<b>{html.escape(str(s.get('label') or s.get('stage') or '-'))}</b>",
                status_pill_html(s.get("status")),
                str(s.get("attempt", 0)),
                html.escape(_short_duration(s.get("duration_seconds"))),
                html.escape(str(s.get("error") or s.get("summary") or "—")[:130]),
            ]
            for s in stages
        ]
        st.markdown(
            render_styled_table(["Phase", "Status", "Attempt", "Duration", "Summary / Error"], stage_rows),
            unsafe_allow_html=True,
        )


def render_control_centre_home(
    *,
    saved_runs: list[dict[str, Any]],
    active_run: dict[str, Any] | None,
    target_repo_display: str,
    base_branch: str,
    llm_provider: str,
    llm_model: str,
    default_testing_mode: str,
    jira_ready: bool,
    on_load_runs: Callable[[], None],
    on_open_run: Callable[[str], None],
    on_view_run_logs: Callable[[str, str], None],
    on_start_new_requirement: Callable[[], None],
    on_open_workflow: Callable[[], None],
    on_load_jira_overview: Callable[[bool], None],
    on_recover_abandoned: Callable[[], None],
) -> None:
    """Render the refined Home landing dashboard with clickable execution cards and details."""
    # 1. Execution Control & Quick-Action Command Bar (Single Home for Execution Management)
    with st.container(border=True):
        hdr_c1, hdr_c2 = st.columns([2.4, 1.4], vertical_alignment="center")
        with hdr_c1:
            st.markdown("#### Execution Control & Quick Actions")
        with hdr_c2:
            include_live_jira = st.checkbox(
                "Include live Jira ticket statuses",
                value=False,
                key="home_live_jira_overview",
            )
        qa1, qa2, qa3, qa4, qa5, qa6 = st.columns(6, gap="small")
        if qa1.button(
            "New Requirement",
            type="primary",
            icon=":material/add_task:",
            width="stretch",
            key="home_act_new_req",
        ):
            on_start_new_requirement()
        if qa2.button(
            "Active Workflow",
            icon=":material/account_tree:",
            width="stretch",
            key="home_act_workflow",
        ):
            on_open_workflow()
        if qa3.button(
            "Refresh Executions" if saved_runs else "Load Executions",
            icon=":material/history:",
            width="stretch",
            key="home_act_load_runs",
        ):
            on_load_runs()
        if qa4.button(
            "Jira Overview",
            icon=":material/dashboard:",
            width="stretch",
            key="home_act_jira_overview",
        ):
            on_load_jira_overview(bool(include_live_jira))
        if qa5.button(
            "Recover Abandoned",
            icon=":material/healing:",
            width="stretch",
            key="home_act_recover_runs",
        ):
            on_recover_abandoned()
        if qa6.button(
            "Environment",
            icon=":material/settings:",
            width="stretch",
            key="home_act_environment",
        ):
            st.session_state.show_environment_editor = not st.session_state.show_environment_editor
            st.rerun()

    if st.session_state.show_environment_editor:
        render_environment_editor(repo_root=REPO_ROOT)

    # 2. Active Run Spotlight (if a run is currently loaded in session)
    if isinstance(active_run, dict) and active_run.get("run_id"):
        act_id = str(active_run["run_id"])
        act_jira = str(active_run.get("jira_issue_key") or "Unlinked")
        act_title = str((active_run.get("requirement") or {}).get("title") or "Active SDLC Execution")
        act_status = str(active_run.get("status") or "pending")
        act_stage = str(active_run.get("current_stage") or "start").replace("_", " ").title()
        with st.container(border=True):
            sp_left, sp_right = st.columns([3.2, 1.0], vertical_alignment="center")
            with sp_left:
                st.markdown(
                    f'<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
                    f'<span style="font-size:0.74rem;font-weight:700;text-transform:uppercase;opacity:0.65;">Current Session Run</span>'
                    f"{status_pill_html(act_status)}"
                    f"</div>"
                    f'<div style="font-size:1.02rem;font-weight:700;margin-top:3px;">'
                    f"{html.escape(act_jira)} — {html.escape(act_title)}</div>"
                    f'<div style="font-size:0.8rem;opacity:0.78;margin-top:2px;">'
                    f"Execution <code>{html.escape(act_id)}</code> · Phase: <strong>{html.escape(act_stage)}</strong>"
                    f"</div>",
                    unsafe_allow_html=True,
                )
            with sp_right:
                if st.button(
                    "Continue Workflow →",
                    type="primary",
                    width="stretch",
                    key="home_continue_active",
                ):
                    on_open_workflow()

    # 3. Portfolio Execution Summary & Clickable Executions Directory
    valid_runs = [r for r in (saved_runs or []) if isinstance(r, dict) and r.get("run_id")]
    total_runs = len(valid_runs)
    completed_cnt = sum(1 for r in valid_runs if _status_bucket(r.get("status")) == "Completed")
    running_cnt = sum(1 for r in valid_runs if _status_bucket(r.get("status")) == "Running")
    approval_cnt = sum(1 for r in valid_runs if _status_bucket(r.get("status")) == "Awaiting Approval")
    blocked_cnt = sum(1 for r in valid_runs if _status_bucket(r.get("status")) == "Blocked / Failed")

    st.markdown("#### Execution Portfolio Overview")
    k1, k2, k3, k4, k5 = st.columns(5, gap="small")
    k1.metric("Loaded executions", total_runs if valid_runs else "Not Loaded", border=True)
    k2.metric("Completed", completed_cnt if valid_runs else "—", border=True)
    k3.metric("Running", running_cnt if valid_runs else "—", border=True)
    k4.metric("Awaiting approval", approval_cnt if valid_runs else "—", border=True)
    k5.metric("Blocked / Failed", blocked_cnt if valid_runs else "—", border=True)

    if not valid_runs:
        render_empty_state(
            "Load Persisted Executions to Browse & Click Into Any Run",
            "Click 'Load Executions' above to display clickable execution cards with Jira tickets, "
            "branches, testing results, inline details, and direct workflow navigation.",
            icon="◷",
        )
    else:
        st.markdown("#### Clickable Executions")
        status_filter = (
            st.segmented_control(
                "Filter executions by status",
                options=["All", "Completed", "Running", "Awaiting Approval", "Blocked / Failed", "Cancelled"],
                default="All",
                key="home_exec_status_filter",
            )
            or "All"
        )
        fc1, fc2 = st.columns([2.2, 1.2], vertical_alignment="bottom")
        search_q = (
            fc1.text_input(
                "Search executions",
                placeholder="Search by Jira key, execution ID, branch, or title...",
                key="home_exec_search",
            )
            .strip()
            .lower()
        )
        jira_keys = sorted({str(r.get("jira_issue_key") or "Unlinked") for r in valid_runs})
        jira_filter = fc2.selectbox(
            "Filter by Jira issue",
            options=["All", *jira_keys],
            key="home_exec_jira_filter",
        )

        filtered: list[dict[str, Any]] = []
        for r in valid_runs:
            bucket = _status_bucket(r.get("status"))
            if status_filter != "All" and bucket != status_filter:
                continue
            jk = str(r.get("jira_issue_key") or "Unlinked")
            if jira_filter != "All" and jk != jira_filter:
                continue
            if search_q:
                haystack = " ".join(
                    [
                        jk,
                        str(r.get("run_id") or ""),
                        str((r.get("requirement") or {}).get("title") or ""),
                        str((r.get("branch_workspace") or {}).get("feature_branch") or ""),
                        str(r.get("status") or ""),
                    ]
                ).lower()
                if search_q not in haystack:
                    continue
            filtered.append(r)

        if not filtered:
            render_empty_state(
                "No Executions Match Your Filters",
                "Try switching the status pill to 'All' or clearing the search field.",
                icon="○",
            )
        else:
            st.caption(f"Showing {min(len(filtered), 20)} of {len(filtered)} matching execution(s). Click **Open Execution** to jump straight into its 8-stage workflow.")
            for run in filtered[:20]:
                rid = str(run.get("run_id") or "")
                jk = str(run.get("jira_issue_key") or "Unlinked")
                req_title = str((run.get("requirement") or {}).get("title") or "Untitled requirement")
                status_str = str(run.get("status") or "pending")
                bw = run.get("branch_workspace") or {}
                branch = str(bw.get("feature_branch") or "Not created")
                repo_path = str((run.get("target_repo") or {}).get("local_path") or target_repo_display)
                t_mode = str(run.get("testing_mode") or "basic").upper()
                cur_stage = str(run.get("current_stage") or "start").replace("_", " ").title()
                prog_pct = float((run.get("progress") or {}).get("progress_percent") or 0.0)
                created = str(run.get("created_at") or "-")[:19].replace("T", " ")
                dur_str = _short_duration((run.get("metrics") or {}).get("automated_execution_seconds"))
                corr_cnt = len(run.get("correction_history") or [])
                pr_info = run.get("pull_request") or {}
                is_current = isinstance(active_run, dict) and str(active_run.get("run_id") or "") == rid

                with st.container(border=True):
                    c_info, c_btns = st.columns([3.2, 1.3], vertical_alignment="center")
                    with c_info:
                        active_tag = (
                            f"&nbsp; {status_pill_html('running', custom_label='Active in View')}"
                            if is_current
                            else ""
                        )
                        pr_html = (
                            f' · <a href="{html.escape(str(pr_info["pr_url"]))}" target="_blank">'
                            f"PR #{html.escape(str(pr_info['pr_number']))}</a>"
                            if pr_info.get("pr_number") and pr_info.get("pr_url")
                            else ""
                        )
                        st.markdown(
                            f'<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
                            f'<span style="font-size:0.98rem;font-weight:700;">{html.escape(jk)}</span>'
                            f'<span style="font-size:0.93rem;font-weight:600;opacity:0.92;">{html.escape(req_title[:95])}</span>'
                            f"{status_pill_html(status_str)}"
                            f"{active_tag}"
                            f"</div>"
                            f'<div style="font-size:0.79rem;opacity:0.78;margin-top:4px;line-height:1.55;">'
                            f"<code>{html.escape(rid)}</code> · Repo: <code>{html.escape(repo_path)}</code> · "
                            f"Branch: <code>{html.escape(branch)}</code> · Mode: <code>{html.escape(t_mode)}</code> · "
                            f"Phase: <strong>{html.escape(cur_stage)}</strong> · "
                            f"Started: {html.escape(created)} · Duration: {html.escape(dur_str)} · "
                            f"Corrections: {corr_cnt}{pr_html}"
                            f"</div>",
                            unsafe_allow_html=True,
                        )
                        st.progress(
                            min(max(prog_pct / 100.0, 0.0), 1.0),
                            text=f"Workflow completion: {prog_pct:.0f}%",
                        )
                        if run.get("failure_reason"):
                            st.caption(f"Notice: {str(run['failure_reason'])[:180]}")

                    with c_btns:
                        if st.button(
                            "Open Execution",
                            type="primary",
                            icon=":material/open_in_new:",
                            width="stretch",
                            key=f"home_open_{rid}",
                        ):
                            on_open_run(rid)
                        if st.button(
                            "Execution Logs",
                            icon=":material/article:",
                            width="stretch",
                            key=f"home_logs_{rid}",
                        ):
                            on_view_run_logs(jk, rid)

                    with st.expander(f"Inspect Details — {jk} ({rid})", expanded=False):
                        _render_inline_execution_details(run)

    # 4. Compact Platform Configuration & Capstone Context Strip
    st.divider()
    with st.container(border=True):
        st.markdown("#### Platform Environment")
        e1, e2, e3, e4 = st.columns(4, gap="small")
        e1.metric("Target repository", target_repo_display, border=True)
        e2.metric("Base branch", base_branch, border=True)
        e3.metric("Configured LLM", f"{llm_provider} / {llm_model}", border=True)
        e4.metric("Jira / Testing", f"{'Configured' if jira_ready else 'Not set'} · {default_testing_mode.upper()}", border=True)
        st.caption(f"Capstone Research: *{CAPSTONE_RESEARCH_TITLE}*")
