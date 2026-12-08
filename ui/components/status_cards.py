"""Status pills, connection cards, error panels, empty states, and theme-aware tables."""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any

import streamlit as st

_CSS_PATH = Path(__file__).resolve().parent.parent / "styles" / "theme.css"

# Canonical status visual semantics (icon + label + CSS pill variant + hex color)
# Always pairs text + icon + color so status never relies on color alone.
STATUS_SPEC: dict[str, tuple[str, str, str, str]] = {
    "completed": ("✓", "Completed", "completed", "#16A34A"),
    "passed": ("✓", "Passed", "passed", "#16A34A"),
    "success": ("✓", "Passed", "passed", "#16A34A"),
    "approved": ("✓", "Approved", "passed", "#16A34A"),
    "approve": ("✓", "Approved", "passed", "#16A34A"),
    "connected": ("●", "Connected", "passed", "#16A34A"),
    "verified": ("✓", "Verified", "passed", "#16A34A"),
    "ready": ("✓", "Ready", "passed", "#16A34A"),
    "configured": ("●", "Configured", "running", "#2563EB"),
    "running": ("↻", "Running", "running", "#2563EB"),
    "in_progress": ("↻", "In Progress", "running", "#2563EB"),
    "retrying": ("↻", "Retrying", "running", "#2563EB"),
    "queued": ("◷", "Queued", "running", "#2563EB"),
    "awaiting_approval": ("◷", "Awaiting Approval", "approval", "#D97706"),
    "awaiting_human_approval": ("◷", "Awaiting Approval", "approval", "#D97706"),
    "awaiting_authorization": ("◷", "Awaiting Auth", "approval", "#D97706"),
    "changes_requested": ("✎", "Changes Requested", "approval", "#D97706"),
    "request_changes": ("✎", "Changes Requested", "approval", "#D97706"),
    "revision_requested": ("✎", "Revision Requested", "approval", "#D97706"),
    "degraded": ("▲", "Degraded", "warning", "#D97706"),
    "warning": ("▲", "Warning", "warning", "#D97706"),
    "failed": ("✕", "Failed", "failed", "#DC2626"),
    "failure": ("✕", "Failed", "failed", "#DC2626"),
    "rejected": ("✕", "Rejected", "failed", "#DC2626"),
    "reject": ("✕", "Rejected", "failed", "#DC2626"),
    "error": ("✕", "Error", "failed", "#DC2626"),
    "blocked": ("⛔", "Blocked", "blocked", "#DC2626"),
    "interrupted": ("❚❚", "Interrupted", "blocked", "#DC2626"),
    "critical": ("!", "Critical", "critical", "#991B1B"),
    "cancelled": ("⊘", "Cancelled", "cancelled", "#9333EA"),
    "canceled": ("⊘", "Cancelled", "cancelled", "#9333EA"),
    "pending": ("○", "Pending", "pending", "#94A3B8"),
    "not_started": ("○", "Not Started", "pending", "#94A3B8"),
    "not started": ("○", "Not Started", "pending", "#94A3B8"),
    "skipped": ("↷", "Skipped", "skipped", "#64748B"),
    "not_executed": ("○", "Not Executed", "skipped", "#64748B"),
    "not_implemented": ("◌", "Not Implemented", "skipped", "#64748B"),
    "not implemented": ("◌", "Not Implemented", "skipped", "#64748B"),
    "unavailable": ("–", "Unavailable", "pending", "#94A3B8"),
    "not_configured": ("○", "Not Configured", "pending", "#94A3B8"),
}


def load_control_centre_css() -> str:
    """Read and inject the minimal theme-aware Control Centre CSS."""
    if not _CSS_PATH.exists():
        return ""
    css_text = _CSS_PATH.read_text(encoding="utf-8")
    st.html(f"<style>{css_text}</style>")
    return css_text


def status_pill_html(raw_status: str | None, *, custom_label: str | None = None) -> str:
    """Return an accessible, HTML-escaped status pill combining icon, label, and semantic color."""
    norm = str(raw_status or "pending").strip().lower().replace("-", "_")
    spec = STATUS_SPEC.get(norm)
    if spec is None:
        norm_space = norm.replace("_", " ")
        spec = STATUS_SPEC.get(norm_space)
    if spec is None:
        label = custom_label or str(raw_status or "Pending").replace("_", " ").title()
        icon, variant = "•", "pending"
    else:
        icon, default_label, variant, _ = spec
        label = custom_label or default_label
    return (
        f'<span class="sdlc-pill sdlc-pill-{html.escape(variant)}">'
        f'<span aria-hidden="true">{html.escape(icon)}</span>'
        f"<span>{html.escape(label)}</span>"
        f"</span>"
    )


def render_styled_table(
    headers: list[str],
    rows_html: list[list[str]],
    *,
    monospace: bool = False,
) -> str:
    """Render a light/dark theme-aware responsive HTML table.

    Callers are responsible for HTML-escaping any dynamic cell values before passing
    HTML fragments (such as ``status_pill_html(...)`` or escaped ``<code>`` elements).
    """
    th = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    trs = []
    for row in rows_html:
        tds = "".join(f"<td>{cell}</td>" for cell in row)
        trs.append(f"<tr>{tds}</tr>")
    cls = "sdlc-table sdlc-log-table" if monospace else "sdlc-table"
    return (
        '<div class="sdlc-table-wrap">'
        f'<table class="{cls}">'
        f"<thead><tr>{th}</tr></thead>"
        f"<tbody>{''.join(trs)}</tbody>"
        "</table></div>"
    )


def render_connection_card(
    name: str,
    status: str,
    *,
    endpoint_or_detail: str = "",
    last_verified: str | None = None,
    error_message: str | None = None,
) -> None:
    """Render a compact truthful integration / MCP connection card.

    Never claims 'Connected' unless verified; callers pass actual state such as
    'Verified', 'Configured', 'Unavailable', or 'Not Configured'.
    """
    with st.container(border=True):
        st.markdown(
            f'<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">'
            f'<span style="font-weight:600;font-size:0.9rem;">{html.escape(name)}</span>'
            f"{status_pill_html(status)}"
            f"</div>",
            unsafe_allow_html=True,
        )
        if endpoint_or_detail:
            st.caption(endpoint_or_detail)
        if last_verified:
            st.caption(f"Last verified: `{last_verified}`")
        if error_message:
            st.caption(f"Notice: {error_message}")


def render_empty_state(
    title: str,
    message: str,
    *,
    icon: str = "○",
) -> None:
    """Render a calm, helpful empty-state card."""
    st.markdown(
        '<div class="sdlc-empty-state">'
        f'<div class="sdlc-empty-title">{html.escape(icon)} &nbsp;{html.escape(title)}</div>'
        f'<div class="sdlc-empty-msg">{html.escape(message)}</div>'
        "</div>",
        unsafe_allow_html=True,
    )


def render_error_panel(
    summary: str,
    *,
    stage: str | None = None,
    reason: str | None = None,
    suggestion: str | None = None,
    technical_details: Any = None,
) -> None:
    """Render a structured enterprise error panel with optional expandable technical details."""
    lines: list[str] = []
    if stage:
        lines.append(f"<strong>Affected stage:</strong> {html.escape(stage)}")
    if reason:
        lines.append(f"<strong>Reason:</strong> {html.escape(reason)}")
    if suggestion:
        lines.append(f"<strong>Recommended action:</strong> {html.escape(suggestion)}")
    body_html = "<br/>".join(lines)
    st.markdown(
        '<div class="sdlc-error-card">'
        f'<div class="sdlc-error-title">✕ &nbsp;{html.escape(summary)}</div>'
        f'<div class="sdlc-error-meta">{body_html}</div>'
        "</div>",
        unsafe_allow_html=True,
    )
    if technical_details:
        with st.expander("Technical details", expanded=False):
            if isinstance(technical_details, (dict, list)):
                st.json(technical_details)
            else:
                st.code(str(technical_details), language="text")
