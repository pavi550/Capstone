"""Reusable Live Agent Activity Timeline driven strictly by persisted execution events."""

from __future__ import annotations

import html
from typing import Any

import streamlit as st

from ui.components.status_cards import render_empty_state, status_pill_html


def _normalize_severity(raw_level: str | None) -> str:
    lvl = str(raw_level or "info").strip().lower()
    if lvl in {"critical", "fatal"}:
        return "critical"
    if lvl in {"error", "failed"}:
        return "error"
    if lvl in {"warn", "warning"}:
        return "warning"
    if lvl in {"success", "passed", "completed"}:
        return "success"
    return "info"


def render_agent_activity_timeline(
    events: list[dict[str, Any]] | None,
    *,
    key_prefix: str = "activity",
    max_items: int = 80,
    title: str | None = "Live Agent Activity Timeline",
) -> None:
    """Render a filterable timeline of actual persisted execution events.

    Never fabricates artificial events when none exist.
    """
    if title:
        st.markdown(f"#### {title}")

    real_events = [e for e in (events or []) if isinstance(e, dict)]
    if not real_events:
        render_empty_state(
            "No Agent Activity Recorded Yet",
            "Execution events from agents, testing, CI verification, and approvals will appear here automatically.",
            icon="◷",
        )
        return

    agents = sorted({str(e.get("stage") or e.get("agent") or "orchestrator") for e in real_events})
    f1, f2, f3 = st.columns([1.4, 1.2, 1.4], vertical_alignment="bottom")
    selected_agent = f1.selectbox(
        "Filter by agent / stage",
        options=["All", *agents],
        key=f"{key_prefix}_agent_filter",
    )
    selected_sev = f2.selectbox(
        "Filter by severity",
        options=["All", "INFO", "WARNING", "ERROR", "CRITICAL"],
        key=f"{key_prefix}_sev_filter",
    )
    search_q = (
        f3.text_input(
            "Search timeline",
            placeholder="Search event message...",
            key=f"{key_prefix}_search",
        )
        .strip()
        .lower()
    )

    filtered: list[dict[str, Any]] = []
    for ev in reversed(real_events):
        agent_name = str(ev.get("stage") or ev.get("agent") or "orchestrator")
        sev = _normalize_severity(ev.get("level"))
        msg = str(ev.get("message") or "")
        if selected_agent != "All" and agent_name != selected_agent:
            continue
        if selected_sev != "All" and sev.upper() != selected_sev:
            continue
        if search_q and search_q not in f"{agent_name} {msg}".lower():
            continue
        filtered.append(ev)
        if len(filtered) >= max_items:
            break

    if not filtered:
        render_empty_state(
            "No Matching Activity Events",
            "Adjust the agent, severity, or search filters to view recorded timeline events.",
            icon="○",
        )
        return

    st.caption(f"Showing {len(filtered)} of {len(real_events)} recorded execution event(s) (newest first).")

    items_html: list[str] = []
    for ev in filtered:
        ts_raw = str(ev.get("timestamp") or "")[:19].replace("T", " ")
        agent_name = str(ev.get("stage") or ev.get("agent") or "orchestrator").replace("_", " ").title()
        sev = _normalize_severity(ev.get("level"))
        msg = str(ev.get("message") or "")
        dur = ev.get("duration_seconds")
        dur_suffix = f" <code>({float(dur):.2f}s)</code>" if isinstance(dur, (int, float)) else ""
        pill_status = {
            "critical": "critical",
            "error": "failed",
            "warning": "warning",
            "success": "completed",
            "info": "running",
        }.get(sev, "pending")
        pill_label = sev.upper()
        items_html.append(
            f'<div class="sdlc-timeline-item sev-{html.escape(sev)}">'
            f'<div class="sdlc-timeline-ts">{html.escape(ts_raw or "-")}</div>'
            f'<div class="sdlc-timeline-agent">{html.escape(agent_name)}</div>'
            f"<div>{status_pill_html(pill_status, custom_label=pill_label)}</div>"
            f"<div>{html.escape(msg)}{dur_suffix}</div>"
            f"</div>"
        )

    st.markdown(f'<div class="sdlc-timeline">{"".join(items_html)}</div>', unsafe_allow_html=True)
