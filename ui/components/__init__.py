"""Reusable presentation components for the Agentic SDLC Control Centre."""

from ui.components.agent_activity import render_agent_activity_timeline
from ui.components.diff_viewer import count_diff_line_changes, render_enhanced_git_diff_viewer
from ui.components.environment_editor import render_environment_editor
from ui.components.header import (
    CAPSTONE_RESEARCH_TITLE,
    render_control_centre_header,
    render_executive_summary_strip,
)
from ui.components.home_dashboard import render_control_centre_home
from ui.components.metrics_dashboard import (
    build_effort_composition_stacked_option,
    build_phase_effort_bar_option,
    build_portfolio_comparison_bar_option,
    render_metrics_comparison_dashboard,
)
from ui.components.stage_ribbon import render_eight_stage_ribbon
from ui.components.status_cards import (
    STATUS_SPEC,
    load_control_centre_css,
    render_connection_card,
    render_empty_state,
    render_error_panel,
    render_styled_table,
    status_pill_html,
)
from ui.components.testing_dashboard import (
    build_test_results_chart_option,
    render_correction_pipeline_stepper,
    render_searchable_test_results_table,
)

__all__ = [
    "CAPSTONE_RESEARCH_TITLE",
    "STATUS_SPEC",
    "build_effort_composition_stacked_option",
    "build_phase_effort_bar_option",
    "build_portfolio_comparison_bar_option",
    "build_test_results_chart_option",
    "count_diff_line_changes",
    "load_control_centre_css",
    "render_agent_activity_timeline",
    "render_connection_card",
    "render_control_centre_header",
    "render_control_centre_home",
    "render_correction_pipeline_stepper",
    "render_eight_stage_ribbon",
    "render_empty_state",
    "render_enhanced_git_diff_viewer",
    "render_environment_editor",
    "render_error_panel",
    "render_executive_summary_strip",
    "render_metrics_comparison_dashboard",
    "render_searchable_test_results_table",
    "render_styled_table",
    "status_pill_html",
]
