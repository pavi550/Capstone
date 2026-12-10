"""Testing Dashboard visual charts, searchable test table, and automatic correction stepper."""

from __future__ import annotations

import html
from typing import Any

import streamlit as st

from ui.components.status_cards import render_empty_state, render_styled_table, status_pill_html


def build_test_results_chart_option(
    *,
    passed: int,
    failed: int,
    skipped: int,
    not_executed: int,
) -> dict[str, Any]:
    """Return an ECharts option visualizing Passed, Failed, Skipped, and Not Executed test counts."""
    data = [
        {"value": max(0, int(passed)), "name": "Passed", "itemStyle": {"color": "#16A34A"}},
        {"value": max(0, int(failed)), "name": "Failed", "itemStyle": {"color": "#DC2626"}},
        {"value": max(0, int(not_executed)), "name": "Not Executed", "itemStyle": {"color": "#D97706"}},
        {"value": max(0, int(skipped)), "name": "Skipped", "itemStyle": {"color": "#64748B"}},
    ]
    return {
        "tooltip": {"trigger": "item", "formatter": "{b}: {c} ({d}%)"},
        "legend": {"bottom": 0, "left": "center"},
        "series": [
            {
                "name": "Test Execution Breakdown",
                "type": "pie",
                "radius": ["46%", "72%"],
                "avoidLabelOverlap": True,
                "itemStyle": {"borderRadius": 6, "borderWidth": 2},
                "label": {"show": True, "formatter": "{b}: {c}"},
                "data": data,
            }
        ],
    }


def render_correction_pipeline_stepper(
    test_ev: dict[str, Any],
    run: dict[str, Any],
    stage_rec: dict[str, Any] | None = None,
) -> None:
    """Render a 6-step visual recovery flow from persisted testing and correction evidence."""
    corr_history = run.get("correction_history") or []
    t_status = str(test_ev.get("execution_status") or (stage_rec or {}).get("status") or "").lower()
    failure_cls = str(test_ev.get("failure_classification") or "none").lower()
    if not corr_history and t_status not in {"failed", "blocked", "retrying"}:
        return

    latest_corr = corr_history[-1] if corr_history else {}
    responsible = str(latest_corr.get("responsible_agent") or "Pending")
    activity = str((stage_rec or {}).get("current_activity") or test_ev.get("testing_activity_status") or "").lower()

    step1 = "done" if (corr_history or failure_cls != "none" or t_status in {"failed", "blocked"}) else "pending"
    step2 = "done" if (failure_cls != "none" or bool(latest_corr)) else ("active" if "analys" in activity else "pending")
    step3 = "done" if bool(latest_corr.get("responsible_agent")) else ("active" if "agent" in activity else "pending")
    step4 = "done" if bool(latest_corr.get("modified_files") or latest_corr.get("summary")) else ("active" if "fix" in activity or "correct" in activity else "pending")
    step5 = (
        "active"
        if t_status == "retrying" or "retest" in activity
        else ("done" if bool(corr_history) and t_status in {"passed", "failed", "blocked"} else "pending")
    )
    step6 = (
        "done"
        if t_status == "passed"
        else ("failed" if t_status in {"failed", "blocked"} else "pending")
    )

    steps = [
        ("1. Failure Detected", failure_cls if failure_cls != "none" else "Detected", step1),
        ("2. Failure Analysis", "Root cause parsed" if step2 == "done" else "Analysing logs", step2),
        ("3. Responsible Agent", responsible, step3),
        ("4. Correction Applied", f"{len(corr_history)} attempt(s)" if corr_history else "Pending", step4),
        ("5. Retesting", "Running" if step5 == "active" else ("Executed" if step5 == "done" else "Pending"), step5),
        ("6. Final Result", t_status.title() if t_status else "Pending", step6),
    ]

    cards = []
    for title, sub, state in steps:
        cls = f"sdlc-step sdlc-step-{state}" if state != "pending" else "sdlc-step"
        cards.append(
            f'<div class="{cls}">'
            f"<div><strong>{html.escape(title)}</strong></div>"
            f'<div style="opacity:0.78;margin-top:2px;">{html.escape(str(sub)[:36])}</div>'
            f"</div>"
        )
    st.markdown(f'<div class="sdlc-stepper">{"".join(cards)}</div>', unsafe_allow_html=True)


def render_searchable_test_results_table(
    test_ev: dict[str, Any],
    *,
    key_prefix: str = "s5_tests",
) -> None:
    """Render a searchable, status-filterable test results table (zero pandas)."""
    rows: list[dict[str, Any]] = []
    gen_results = test_ev.get("generated_test_results") or []
    for item in gen_results:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "name": str(item.get("id") or item.get("name") or "-"),
                "category": "Generated",
                "status": str(item.get("status") or "unknown").lower(),
                "duration": f"{float(item.get('duration_seconds') or 0.0):.3f}s",
                "error": str(item.get("error_message") or item.get("failure_message") or "-"),
            }
        )

    # Include build-failed not-executed entries from selection manifest when tests couldn't run
    manifest = test_ev.get("selection_manifest") or {}
    if not rows and manifest.get("selected_tests"):
        fallback_status = "not_executed" if test_ev.get("build_failed_before_tests") else str(test_ev.get("execution_status") or "pending").lower()
        for entry in manifest["selected_tests"][:50]:
            if not isinstance(entry, dict):
                continue
            rows.append(
                {
                    "name": str(entry.get("test_id") or "-"),
                    "category": str(entry.get("category") or "Selected").replace("_", " ").title(),
                    "status": fallback_status,
                    "duration": "—",
                    "error": str(entry.get("reason") or "-"),
                }
            )

    if not rows:
        render_empty_state(
            "No Individual Test Case Rows Recorded",
            "Per-test results populate once JUnit/pytest XML reports or test selection manifests are produced.",
            icon="○",
        )
        return

    c_search, c_status = st.columns([2.2, 1.2], vertical_alignment="bottom")
    query = (
        c_search.text_input(
            "Search test cases",
            placeholder="Filter by test name, class, or error...",
            key=f"{key_prefix}_search",
        )
        .strip()
        .lower()
    )
    statuses = sorted({r["status"] for r in rows})
    chosen_status = c_status.selectbox(
        "Filter by test status",
        options=["All", *statuses],
        key=f"{key_prefix}_status",
    )

    filtered = [
        r
        for r in rows
        if (chosen_status == "All" or r["status"] == chosen_status)
        and (not query or query in f"{r['name']} {r['category']} {r['error']}".lower())
    ]

    if not filtered:
        render_empty_state("No Matching Tests", "No test cases match the active search or status filter.", icon="○")
        return

    table_rows = [
        [
            f"<code>{html.escape(r['name'])}</code>",
            html.escape(r["category"]),
            status_pill_html(r["status"]),
            html.escape(r["duration"]),
            html.escape(r["error"][:140]),
        ]
        for r in filtered[:60]
    ]
    st.markdown(
        render_styled_table(
            ["Test Name", "Category", "Status", "Duration", "Details / Error Summary"],
            table_rows,
        ),
        unsafe_allow_html=True,
    )
    if len(filtered) > 60:
        st.caption(f"Showing first 60 of {len(filtered)} matching test cases.")
