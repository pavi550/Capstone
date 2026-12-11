"""Horizontal 8-Stage SDLC Progress Ribbon with status connectors and stage durations."""

from __future__ import annotations

import html
from collections.abc import Callable, Sequence
from typing import Any

import streamlit as st

from ui.components.status_cards import status_pill_html

# Mapping from canonical 8 primary UI stage IDs to backend execution_run stage IDs for duration roll-up
_STAGE_BACKEND_MAPPING: dict[str, tuple[str, ...]] = {
    "start": ("branch_setup",),
    "requirement": (),
    "plan": (),
    "implementation": ("coding_agent", "test_case_agent", "code_integration"),
    "testing": ("testing_agent",),
    "review": ("review_agent", "pr_publish", "ci_verification"),
    "quality": ("validation_agent", "scoring_reporting"),
    "dod": ("human_approval", "dev_validation"),
}


def _segment_variant(status_label: str) -> str:
    norm = str(status_label or "").strip().lower()
    if norm in {"completed", "passed"}:
        return "completed"
    if norm in {"in progress", "running", "retrying"}:
        return "running"
    if norm in {"awaiting approval", "degraded"}:
        return "approval"
    if norm in {"failed", "blocked"}:
        return "failed"
    if norm == "cancelled":
        return "cancelled"
    return "pending"


def _compute_stage_duration_label(
    stage_id: str,
    planning_result: dict[str, Any] | None,
    execution_run: dict[str, Any] | None,
) -> str:
    if stage_id == "requirement" and isinstance(planning_result, dict):
        secs = (planning_result.get("execution_metrics") or {}).get("requirement_analysis_seconds")
        if isinstance(secs, (int, float)) and secs > 0:
            return f"{secs:.1f}s"
    if stage_id == "plan" and isinstance(planning_result, dict):
        pm = planning_result.get("execution_metrics") or {}
        tot = sum(
            float(pm.get(k) or 0.0)
            for k in ("repository_context_seconds", "task_breakdown_seconds", "implementation_planning_seconds")
        )
        if tot > 0:
            return f"{tot:.1f}s"
    if isinstance(execution_run, dict):
        backend_keys = _STAGE_BACKEND_MAPPING.get(stage_id, ())
        if backend_keys:
            total_secs = 0.0
            found = False
            for s_rec in execution_run.get("stages") or []:
                if str(s_rec.get("stage") or "") in backend_keys:
                    dur = s_rec.get("duration_seconds")
                    if isinstance(dur, (int, float)) and dur >= 0:
                        total_secs += float(dur)
                        found = True
            if found:
                if total_secs >= 60:
                    mins, rem = divmod(round(total_secs), 60)
                    return f"{mins}m {rem:02d}s"
                return f"{total_secs:.1f}s"
    return ""


def render_eight_stage_ribbon(
    *,
    stage_specs: Sequence[Any],
    stage_statuses: dict[str, Any],
    active_stage_id: str,
    planning_result: dict[str, Any] | None,
    execution_run: dict[str, Any] | None,
    on_select_stage: Callable[[str], None],
    render_badge_fn: Callable[[Any], None],
) -> None:
    """Render the horizontal 8-stage progress ribbon with connecting indicators.

    Preserves exact button keys ``nav_stage_{spec.stage_id}`` and zero backend calls on click.
    """
    # Visual connecting progress track above the 8 stage buttons
    seg_html_parts: list[str] = []
    for spec in stage_specs:
        s_status = stage_statuses[spec.stage_id]
        variant = _segment_variant(str(s_status))
        active_cls = " sdlc-ribbon-seg-active" if spec.stage_id == active_stage_id else ""
        title_attr = html.escape(f"{spec.order}. {spec.title}: {s_status}")
        seg_html_parts.append(
            f'<div class="sdlc-ribbon-seg sdlc-ribbon-seg-{variant}{active_cls}" title="{title_attr}"></div>'
        )
    with st.container(border=True, key="fixed_stage_ribbon"):
        st.markdown(
            f'<div class="sdlc-ribbon-track" role="presentation">{"".join(seg_html_parts)}</div>',
            unsafe_allow_html=True,
        )

        nav_cols = st.columns(len(stage_specs), gap="small", wrap=False)
        for col, spec in zip(nav_cols, stage_specs, strict=True):
            s_status = stage_statuses[spec.stage_id]
            is_active = spec.stage_id == active_stage_id
            dur_lbl = _compute_stage_duration_label(spec.stage_id, planning_result, execution_run)
            with col:
                st.button(
                    f"{spec.order}. {spec.short_title}",
                    icon=spec.icon,
                    type="primary" if is_active else "secondary",
                    width="stretch",
                    key=f"nav_stage_{spec.stage_id}",
                    on_click=on_select_stage,
                    args=(spec.stage_id,),
                )
                render_badge_fn(s_status)
                if dur_lbl:
                    st.markdown(
                        f'<div class="sdlc-stage-meta"><span>Duration</span><span>{html.escape(dur_lbl)}</span></div>',
                        unsafe_allow_html=True,
                    )


def render_stage_header_bar(
    *,
    stage_order: int,
    stage_title: str,
    stage_description: str,
    stage_status: Any,
    render_badge_fn: Callable[[Any], None],
) -> None:
    """Render a consistent, scannable active-stage header with accessible status badge."""
    with st.container(horizontal=True, vertical_alignment="center"):
        st.subheader(f"Stage {stage_order}: {stage_title}", anchor=False)
        render_badge_fn(stage_status)
    st.caption(stage_description)
    _ = status_pill_html  # keep consistent import availability
