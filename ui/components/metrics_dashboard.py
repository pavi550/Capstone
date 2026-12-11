"""Dedicated Metrics Tab: LLM-Estimated Manual Effort vs. Measured Agentic SDLC Comparison."""

from __future__ import annotations

import csv
import html
import io
import json
from collections.abc import Callable
from typing import Any

import streamlit as st

from coding_agent.agents.effort_estimator import compute_effort_comparison
from ui.components.status_cards import (
    render_empty_state,
    render_styled_table,
    status_pill_html,
)


def _fmt_minutes(val: Any) -> str:
    if val is None:
        return "Not Available"
    try:
        mins = float(val)
    except (TypeError, ValueError):
        return "Not Available"
    if mins >= 60.0:
        return f"{mins / 60.0:.2f} hrs ({mins:.0f} min)"
    return f"{mins:.1f} min"


def _fmt_short_min(val: Any) -> str:
    if val is None:
        return "—"
    try:
        return f"{float(val):.1f}m"
    except (TypeError, ValueError):
        return "—"


def _comparisons_to_csv(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    fields = [
        "jira_issue_key",
        "run_id",
        "title",
        "status",
        "repository",
        "testing_mode",
        "complexity_tier",
        "confidence",
        "estimated_by",
        "manual_total_min",
        "agentic_automated_min",
        "agentic_ci_min",
        "human_review_min",
        "human_rework_min",
        "human_active_total_min",
        "agentic_active_total_min",
        "net_time_saved_min",
        "net_time_saved_pct",
        "human_effort_saved_min",
        "human_effort_saved_pct",
        "speedup_factor",
        "correction_cycles",
        "total_tokens",
        "provider_cost_usd",
        "final_score",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


def build_phase_effort_bar_option(comp: dict[str, Any]) -> dict[str, Any]:
    """Grouped bar chart comparing LLM-Estimated Manual vs. Measured Agentic effort by SDLC phase."""
    categories = ["Req & Plan", "Implementation", "Testing & Validation", "Review & Rework"]
    manual_vals = [
        round(float(comp.get("manual_req_plan_min") or 0.0), 1),
        round(float(comp.get("manual_impl_min") or 0.0), 1),
        round(float(comp.get("manual_test_min") or 0.0), 1),
        round(float(comp.get("manual_review_rework_min") or 0.0), 1),
    ]
    agentic_vals = [
        round(float(comp.get("agentic_req_plan_min") or 0.0), 1),
        round(float(comp.get("agentic_impl_min") or 0.0), 1),
        round(float(comp.get("agentic_test_min") or 0.0), 1),
        round(float(comp.get("agentic_review_rework_min") or 0.0), 1),
    ]
    return {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"top": 0},
        "grid": {"left": 56, "right": 20, "top": 40, "bottom": 36},
        "xAxis": {"type": "category", "data": categories},
        "yAxis": {"type": "value", "name": "Minutes"},
        "series": [
            {
                "name": "Manual (LLM-Est.)",
                "type": "bar",
                "barGap": "14%",
                "itemStyle": {"color": "#64748B", "borderRadius": [4, 4, 0, 0]},
                "label": {"show": True, "position": "top", "formatter": "{c}m", "fontSize": 11},
                "data": manual_vals,
            },
            {
                "name": "Agentic SDLC (Measured)",
                "type": "bar",
                "itemStyle": {"color": "#2563EB", "borderRadius": [4, 4, 0, 0]},
                "label": {"show": True, "position": "top", "formatter": "{c}m", "fontSize": 11},
                "data": agentic_vals,
            },
        ],
    }


def build_effort_composition_stacked_option(comp: dict[str, Any]) -> dict[str, Any]:
    """Horizontal stacked bar separating Manual vs. Agentic (Automated, CI, Human Review, Rework)."""
    manual_tot = round(float(comp.get("manual_total_min") or 0.0), 1)
    auto_m = round(float(comp.get("agentic_automated_min") or 0.0), 1)
    ci_m = round(float(comp.get("agentic_ci_min") or 0.0), 1)
    rev_m = round(float(comp.get("human_review_min") or 0.0), 1)
    rew_m = round(float(comp.get("human_rework_min") or 0.0), 1)
    return {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"bottom": 0},
        "grid": {"left": 140, "right": 32, "top": 20, "bottom": 48},
        "xAxis": {"type": "value", "name": "Minutes"},
        "yAxis": {"type": "category", "data": ["Agentic SDLC (Measured)", "Manual (LLM-Est.)"]},
        "series": [
            {
                "name": "Manual Engineering (LLM-Est.)",
                "type": "bar",
                "stack": "total",
                "barWidth": 26,
                "itemStyle": {"color": "#64748B"},
                "data": [0, manual_tot],
            },
            {
                "name": "Automated Agent",
                "type": "bar",
                "stack": "total",
                "barWidth": 26,
                "itemStyle": {"color": "#2563EB"},
                "data": [auto_m, 0],
            },
            {
                "name": "CI Verification",
                "type": "bar",
                "stack": "total",
                "barWidth": 26,
                "itemStyle": {"color": "#0891B2"},
                "data": [ci_m, 0],
            },
            {
                "name": "Human Active Review",
                "type": "bar",
                "stack": "total",
                "barWidth": 26,
                "itemStyle": {"color": "#D97706"},
                "data": [rev_m, 0],
            },
            {
                "name": "Human Rework",
                "type": "bar",
                "stack": "total",
                "barWidth": 26,
                "itemStyle": {"color": "#DC2626"},
                "data": [rew_m, 0],
            },
        ],
    }


def build_portfolio_comparison_bar_option(comparisons: list[dict[str, Any]]) -> dict[str, Any]:
    """Multi-task grouped bar chart comparing Manual (LLM-Est.), Agentic Total, and Human-Only effort."""
    estimated = [c for c in comparisons if c.get("has_estimate")][:12]
    labels = [f"{c['jira_issue_key']} ({c['run_id'][-6:]})" for c in estimated]
    return {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"top": 0},
        "grid": {"left": 56, "right": 20, "top": 40, "bottom": 48},
        "xAxis": {"type": "category", "data": labels, "axisLabel": {"interval": 0, "rotate": 15}},
        "yAxis": {"type": "value", "name": "Minutes"},
        "series": [
            {
                "name": "Manual (LLM-Est.)",
                "type": "bar",
                "itemStyle": {"color": "#64748B", "borderRadius": [4, 4, 0, 0]},
                "data": [round(float(c.get("manual_total_min") or 0.0), 1) for c in estimated],
            },
            {
                "name": "Agentic Total (Auto+CI+Human)",
                "type": "bar",
                "itemStyle": {"color": "#2563EB", "borderRadius": [4, 4, 0, 0]},
                "data": [round(float(c.get("agentic_active_total_min") or 0.0), 1) for c in estimated],
            },
            {
                "name": "Human Effort Only (Review+Rework)",
                "type": "bar",
                "itemStyle": {"color": "#16A34A", "borderRadius": [4, 4, 0, 0]},
                "data": [round(float(c.get("human_active_total_min") or 0.0), 1) for c in estimated],
            },
        ],
    }


def render_metrics_comparison_dashboard(
    *,
    saved_runs: list[dict[str, Any]],
    active_run: dict[str, Any] | None,
    on_load_runs: Callable[[], None],
    on_estimate_run: Callable[[str, bool], None],
    on_estimate_batch: Callable[[list[str]], None],
    on_open_run: Callable[[str], None],
) -> None:
    """Render the Metrics tab comparing LLM-estimated Manual Effort vs. Measured Agentic Effort."""
    st.subheader("Metrics — Manual vs. Agentic SDLC Effort Comparison", anchor=False)
    st.info(
        "Manual engineering baselines are generated **on-demand by the configured LLM** strictly from each task's "
        "Jira requirement, acceptance/testing criteria, implementation plan, and code diff footprint (blind to agent "
        "runtime to avoid anchoring bias), and compared against **measured Agentic SDLC execution, CI, and HITL review/rework metrics**.",
        title="Estimation Methodology & Provenance",
        icon=":material/analytics:",
    )

    # Combine active run + saved runs deduplicated by run_id (active run takes precedence for freshness)
    by_id: dict[str, dict[str, Any]] = {}
    for r in saved_runs or []:
        if isinstance(r, dict) and r.get("run_id"):
            by_id[str(r["run_id"])] = r
    if isinstance(active_run, dict) and active_run.get("run_id"):
        by_id[str(active_run["run_id"])] = active_run
    all_runs = list(by_id.values())

    # Top Action Bar
    with st.container(border=True):
        tb1, tb2, tb3 = st.columns([1.4, 2.4, 1.4], vertical_alignment="bottom")
        if tb1.button(
            "Refresh Executions" if all_runs else "Load Executed Tasks",
            icon=":material/refresh:",
            width="stretch",
            key="metrics_load_runs_btn",
        ):
            on_load_runs()

        unestimated_ids = [
            str(r["run_id"])
            for r in all_runs
            if not (isinstance(r.get("manual_effort_estimate"), dict) and r["manual_effort_estimate"].get("total_manual_minutes"))
        ]
        if all_runs:
            run_labels = {
                f"{r.get('jira_issue_key', '?')} · {str(r['run_id'])[:13]} · {str(r.get('status', '')).replace('_', ' ')} "
                f"({'Estimated' if isinstance(r.get('manual_effort_estimate'), dict) else 'Not Estimated'})": str(r["run_id"])
                for r in all_runs
            }
            chosen_label = tb2.selectbox(
                "Select executed task for detailed comparison",
                options=list(run_labels.keys()),
                key="metrics_run_selector",
            )
            chosen_run_id = run_labels[chosen_label]
        else:
            chosen_run_id = ""
            tb2.caption("Click **Load Executed Tasks** to inspect persisted Jira executions.")

        if tb3.button(
            f"Estimate Missing ({min(len(unestimated_ids), 10)})",
            icon=":material/auto_awesome:",
            disabled=len(unestimated_ids) == 0,
            width="stretch",
            key="metrics_estimate_batch_btn",
        ):
            on_estimate_batch(unestimated_ids[:10])

    if not all_runs:
        render_empty_state(
            "No Executed Tasks Loaded Yet",
            "Click 'Load Executed Tasks' above to load persisted runs from SQLite and generate LLM manual effort estimates.",
            icon="◷",
        )
        return

    comparisons = [compute_effort_comparison(r) for r in all_runs]
    comp_by_id = {c["run_id"]: c for c in comparisons}
    selected_comp = comp_by_id.get(chosen_run_id) or comparisons[0]

    # ------------------------------------------------------------------
    # Section 1: Selected Task Deep-Dive Comparison
    # ------------------------------------------------------------------
    with st.container(border=True):
        sh1, sh2, sh3 = st.columns([2.6, 1.3, 1.1], vertical_alignment="center")
        with sh1:
            st.markdown(
                f'<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
                f'<span style="font-size:1.05rem;font-weight:700;">{html.escape(selected_comp["jira_issue_key"])} — '
                f'{html.escape(selected_comp["title"][:90])}</span>'
                f"{status_pill_html(selected_comp['status'])}"
                f"</div>"
                f'<div style="font-size:0.8rem;opacity:0.78;margin-top:2px;">'
                f"Run <code>{html.escape(selected_comp['run_id'])}</code> · "
                f"Repo: <code>{html.escape(selected_comp['repository'])}</code> · "
                f"Testing mode: <code>{html.escape(selected_comp['testing_mode'])}</code>"
                f"</div>",
                unsafe_allow_html=True,
            )
        with sh2:
            if selected_comp["has_estimate"]:
                if st.button(
                    "Re-estimate (LLM)",
                    icon=":material/psychology:",
                    width="stretch",
                    key=f"metrics_reest_{selected_comp['run_id']}",
                ):
                    on_estimate_run(selected_comp["run_id"], True)
            else:
                if st.button(
                    "Estimate Manual Effort (LLM)",
                    type="primary",
                    icon=":material/psychology:",
                    width="stretch",
                    key=f"metrics_est_{selected_comp['run_id']}",
                ):
                    on_estimate_run(selected_comp["run_id"], False)
        with sh3:
            if st.button(
                "Open Workflow →",
                icon=":material/open_in_new:",
                width="stretch",
                key=f"metrics_open_{selected_comp['run_id']}",
            ):
                on_open_run(selected_comp["run_id"])

        if not selected_comp["has_estimate"]:
            render_empty_state(
                "Manual Effort Estimate Not Yet Generated for This Task",
                "Click 'Estimate Manual Effort (LLM)' above to have the configured LLM estimate realistic "
                "manual engineering effort across all six SDLC phases and compare it with actual Agentic measurements.",
                icon="✦",
            )
        else:
            # Primary 5 Executive Comparison KPIs
            k1, k2, k3, k4, k5 = st.columns(5, gap="small")
            k1.metric(
                "Est. manual effort (LLM)",
                _fmt_minutes(selected_comp.get("manual_total_min")),
                f"{selected_comp.get('complexity_tier', 'Medium')} complexity",
                delta_color="off",
                border=True,
            )
            k2.metric(
                "Measured agentic effort",
                _fmt_minutes(selected_comp.get("agentic_active_total_min")),
                f"Auto {_fmt_short_min(selected_comp['agentic_automated_min'])} + Human {_fmt_short_min(selected_comp['human_active_total_min'])}",
                delta_color="off",
                border=True,
            )
            net_pct = selected_comp.get("net_time_saved_pct")
            k3.metric(
                "Net time saved",
                f"{net_pct:.1f}%" if net_pct is not None else "Not Available",
                _fmt_minutes(selected_comp.get("net_time_saved_min")),
                border=True,
            )
            hum_pct = selected_comp.get("human_effort_saved_pct")
            k4.metric(
                "Human effort saved",
                f"{hum_pct:.1f}%" if hum_pct is not None else "Not Available",
                f"Human active: {_fmt_short_min(selected_comp['human_active_total_min'])}",
                border=True,
            )
            sp = selected_comp.get("speedup_factor")
            k5.metric(
                "End-to-end speedup",
                f"{sp:.1f}×" if sp is not None else "Not Available",
                f"Corrections: {selected_comp['correction_cycles']}",
                delta_color="off",
                border=True,
            )

            # Secondary Measured Agentic Telemetry Strip
            s1, s2, s3, s4, s5 = st.columns(5, gap="small")
            s1.metric("Automated agent time", _fmt_minutes(selected_comp["agentic_automated_min"]), border=True)
            s2.metric("CI verification time", _fmt_minutes(selected_comp["agentic_ci_min"]), border=True)
            s3.metric("Human active review", _fmt_minutes(selected_comp["human_review_min"]), border=True)
            s4.metric("Human rework time", _fmt_minutes(selected_comp["human_rework_min"]), border=True)
            tok = selected_comp.get("total_tokens")
            cost = selected_comp.get("provider_cost_usd")
            tok_txt = f"{int(tok):,}" if tok is not None else "Not Available"
            cost_txt = f"${float(cost):.4f}" if cost is not None else "Cost N/A"
            s5.metric("LLM tokens", tok_txt, cost_txt, delta_color="off", border=True)

            # Visual Charts Row
            ch1, ch2 = st.columns(2, gap="medium")
            with ch1, st.container(border=True):
                st.markdown("##### Phase-by-Phase Effort: Manual (LLM-Est.) vs. Agentic (Measured)")
                st.echarts_chart(
                    build_phase_effort_bar_option(selected_comp),
                    height=300,
                    key=f"metrics_phase_bar_{selected_comp['run_id']}",
                    alt=(
                        f"Grouped bar chart comparing LLM-estimated manual minutes against measured agentic minutes "
                        f"across Req & Plan, Implementation, Testing, and Review for {selected_comp['jira_issue_key']}"
                    ),
                )
            with ch2, st.container(border=True):
                st.markdown("##### Effort Composition: Automated vs. CI vs. Human Review & Rework")
                st.echarts_chart(
                    build_effort_composition_stacked_option(selected_comp),
                    height=300,
                    key=f"metrics_comp_stack_{selected_comp['run_id']}",
                    alt=(
                        f"Stacked horizontal bar comparing total LLM-estimated manual effort against measured "
                        f"Agentic effort broken down by Automated Agent, CI, Human Review, and Rework for {selected_comp['jira_issue_key']}"
                    ),
                )

            with st.expander(
                f"LLM Estimation Rationale & Assumptions ({selected_comp.get('estimated_by', '-')} · confidence: {selected_comp.get('confidence', '-')})",
                expanded=True,
            ):
                st.markdown(f"**Rationale:** {selected_comp.get('rationale') or 'Not provided.'}")
                assumptions = selected_comp.get("assumptions") or []
                if assumptions:
                    st.markdown("**Estimation Assumptions:**")
                    for a in assumptions:
                        st.markdown(f"- {a}")
                st.caption(
                    f"Estimated at: `{selected_comp.get('estimated_at') or '-'}` · "
                    f"Complexity: `{selected_comp.get('complexity_tier')}` · "
                    f"Confidence: `{selected_comp.get('confidence')}` · "
                    f"Methodology: `LLM-Estimated Manual Baseline (blind to agent runtime)`"
                )

    # ------------------------------------------------------------------
    # Section 2: Portfolio Comparison Across All Executed Tasks
    # ------------------------------------------------------------------
    st.divider()
    st.markdown("#### Portfolio Summary — All Executed Tasks")

    estimated_list = [c for c in comparisons if c.get("has_estimate")]
    if estimated_list:
        tot_manual = round(sum(float(c.get("manual_total_min") or 0.0) for c in estimated_list), 2)
        tot_agentic = round(sum(float(c.get("agentic_active_total_min") or 0.0) for c in estimated_list), 2)
        tot_human = round(sum(float(c.get("human_active_total_min") or 0.0) for c in estimated_list), 2)
        agg_net_pct = round(((tot_manual - tot_agentic) / tot_manual) * 100.0, 1) if tot_manual > 0 else 0.0
        agg_hum_pct = round(((tot_manual - tot_human) / tot_manual) * 100.0, 1) if tot_manual > 0 else 0.0

        pk1, pk2, pk3, pk4, pk5 = st.columns(5, gap="small")
        pk1.metric("Estimated tasks", f"{len(estimated_list)}/{len(comparisons)}", border=True)
        pk2.metric("Total est. manual", _fmt_minutes(tot_manual), border=True)
        pk3.metric("Total measured agentic", _fmt_minutes(tot_agentic), border=True)
        pk4.metric("Aggregate net savings", f"{agg_net_pct:.1f}%", border=True)
        pk5.metric("Aggregate human saved", f"{agg_hum_pct:.1f}%", border=True)

        if len(estimated_list) >= 2:
            with st.container(border=True):
                st.markdown("##### Multi-Task Comparison (Manual vs. Agentic Total vs. Human Only)")
                st.echarts_chart(
                    build_portfolio_comparison_bar_option(estimated_list),
                    height=310,
                    key="metrics_portfolio_bar",
                    alt="Grouped bar chart comparing LLM-estimated manual effort, total agentic effort, and human-only effort across executed Jira tasks",
                )

    # Detailed Comparison Table (all loaded runs)
    headers = [
        "Jira",
        "Run ID",
        "Status",
        "Complexity",
        "Est. Manual",
        "Agentic Auto",
        "CI",
        "Human (Rev+Rew)",
        "Net Saved",
        "Human Saved",
        "Speedup",
        "Corrections",
    ]
    rows_html: list[list[str]] = []
    for c in comparisons[:40]:
        if c["has_estimate"]:
            man_cell = f"<b>{html.escape(_fmt_short_min(c['manual_total_min']))}</b>"
            net_cell = f"<b>{float(c['net_time_saved_pct']):.1f}%</b>" if c.get("net_time_saved_pct") is not None else "—"
            hum_cell = f"<b>{float(c['human_effort_saved_pct']):.1f}%</b>" if c.get("human_effort_saved_pct") is not None else "—"
            sp_cell = f"{float(c['speedup_factor']):.1f}×" if c.get("speedup_factor") is not None else "—"
            cx_cell = html.escape(str(c.get("complexity_tier") or "-"))
        else:
            man_cell = "<i>Not Estimated</i>"
            net_cell = "—"
            hum_cell = "—"
            sp_cell = "—"
            cx_cell = "—"
        rows_html.append(
            [
                f"<b>{html.escape(c['jira_issue_key'])}</b>",
                f"<code>{html.escape(c['run_id'][:13])}</code>",
                status_pill_html(c["status"]),
                cx_cell,
                man_cell,
                html.escape(_fmt_short_min(c["agentic_automated_min"])),
                html.escape(_fmt_short_min(c["agentic_ci_min"])),
                html.escape(_fmt_short_min(c["human_active_total_min"])),
                net_cell,
                hum_cell,
                sp_cell,
                str(c["correction_cycles"]),
            ]
        )
    st.markdown(render_styled_table(headers, rows_html), unsafe_allow_html=True)

    # Export Controls for Capstone Research Analysis
    dl1, dl2 = st.columns(2)
    dl1.download_button(
        label="Export Effort Comparison Metrics (CSV)",
        data=_comparisons_to_csv(comparisons),
        file_name="manual_vs_agentic_effort_metrics.csv",
        mime="text/csv",
        icon=":material/download:",
        width="stretch",
        key="metrics_dl_csv",
    )
    dl2.download_button(
        label="Export Effort Comparison Metrics (JSON)",
        data=json.dumps(comparisons, indent=2, ensure_ascii=False),
        file_name="manual_vs_agentic_effort_metrics.json",
        mime="application/json",
        icon=":material/download:",
        width="stretch",
        key="metrics_dl_json",
    )
