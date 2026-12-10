from __future__ import annotations

import html
from typing import Any

from coding_agent.schemas.execution import (
    CONDITIONAL_STAGES,
    ExecutionRunRecord,
    ExecutionRunStatus,
    ExecutionStageStatus,
    WorkflowProgressSnapshot,
)

# Standard status colour convention (Section 5)
STATUS_COLOR_MAP: dict[str, tuple[str, str]] = {
    "completed": ("#16A34A", "COMPLETED"),
    "passed": ("#16A34A", "PASSED"),
    "approved": ("#16A34A", "APPROVED"),
    "approve": ("#16A34A", "APPROVED"),
    "success": ("#16A34A", "PASSED"),
    "local_verified": ("#16A34A", "LOCAL VERIFIED"),
    "running": ("#2563EB", "RUNNING"),
    "in_progress": ("#2563EB", "RUNNING"),
    "queued": ("#64748B", "QUEUED"),
    "waiting_for_approval": ("#D97706", "WAITING FOR APPROVAL"),
    "awaiting_human_approval": ("#D97706", "WAITING FOR APPROVAL"),
    "awaiting_authorization": ("#D97706", "AWAITING AUTHORIZATION"),
    "retrying": ("#D97706", "RETRYING"),
    "interrupted": ("#D97706", "INTERRUPTED"),
    "changes_requested": ("#D97706", "CHANGES REQUESTED"),
    "request_changes": ("#D97706", "REQUEST CHANGES"),
    "failed": ("#DC2626", "FAILED"),
    "failure": ("#DC2626", "FAILED"),
    "timed_out": ("#DC2626", "TIMED OUT"),
    "action_required": ("#DC2626", "ACTION REQUIRED"),
    "blocked": ("#DC2626", "BLOCKED"),
    "block": ("#DC2626", "BLOCKED"),
    "rejected": ("#DC2626", "REJECTED"),
    "reject": ("#DC2626", "REJECTED"),
    "missing": ("#DC2626", "MISSING"),
    "cancelled": ("#9333EA", "CANCELLED"),
    "pending": ("#9CA3AF", "PENDING"),
    "not_started": ("#9CA3AF", "NOT STARTED"),
    "skipped": ("#6B7280", "SKIPPED"),
    "not_applicable": ("#6B7280", "NOT APPLICABLE"),
    "neutral": ("#6B7280", "NEUTRAL"),
    "comment": ("#2563EB", "COMMENT"),
    "unavailable": ("#6B7280", "UNAVAILABLE"),
}


def status_style(raw_status: str | None) -> tuple[str, str]:
    """Return (hex_color, readable_label) for any SDLC, CI, or review status."""
    key = str(raw_status or "pending").strip().lower()
    if key in STATUS_COLOR_MAP:
        return STATUS_COLOR_MAP[key]
    return "#9CA3AF", key.replace("_", " ").upper()


def render_status_pill_html(raw_status: str | None, *, custom_label: str | None = None) -> str:
    """Render an accessible HTML status badge with both colour and readable status text."""
    color, default_label = status_style(raw_status)
    label = html.escape(custom_label or default_label)
    return (
        f'<span style="display:inline-block;padding:2px 8px;border-radius:999px;'
        f'background-color:{color};color:#FFFFFF;font-weight:600;font-size:0.78rem;'
        f'letter-spacing:0.02em;white-space:nowrap;">{label}</span>'
    )


def format_duration_or_unavailable(value: float | None) -> str:
    """Display unavailable measurements explicitly as 'Unavailable', never fabricated zero."""
    if value is None:
        return "Unavailable"
    return f"{float(value):.2f}s"


def format_int_or_unavailable(value: int | None) -> str:
    if value is None:
        return "Unavailable"
    return str(int(value))


def format_cost_or_unavailable(value: float | None) -> str:
    if value is None:
        return "Unavailable"
    return f"${float(value):.4f}"


def compute_workflow_progress(run: ExecutionRunRecord) -> WorkflowProgressSnapshot:
    """Calculate progress strictly from completed applicable mandatory phases.

    Rules (Section 7):
    - Progress = completed_mandatory / total_applicable_mandatory * 100
    - Conditional / not_applicable phases do not reduce final completion percentage
    - Invalidated phases are NOT counted as completed
    - Never reports 100% until mandatory workflow completion conditions are satisfied
    """
    applicable_mandatory = 0
    completed_mandatory = 0
    invalidated: list[str] = []

    for st in run.stages:
        is_conditional = (not st.mandatory) or (st.stage in CONDITIONAL_STAGES)
        if st.invalidated:
            invalidated.append(st.stage.value)
        if st.status == ExecutionStageStatus.NOT_APPLICABLE:
            continue
        if is_conditional and st.status in {
            ExecutionStageStatus.PENDING,
            ExecutionStageStatus.SKIPPED,
            ExecutionStageStatus.NOT_APPLICABLE,
        }:
            continue
        # Skipped optional remote push/PR/DEV when policy disabled does not count as completed unless applicable
        if not st.mandatory and st.status == ExecutionStageStatus.SKIPPED:
            continue

        applicable_mandatory += 1
        if st.status == ExecutionStageStatus.COMPLETED and not st.invalidated:
            completed_mandatory += 1

    if applicable_mandatory <= 0:
        pct = 0.0
    else:
        pct = round((completed_mandatory / applicable_mandatory) * 100.0, 1)

    # Never report 100% until the run itself is COMPLETED with no invalidated mandatory phases
    if pct >= 100.0 and (run.status != ExecutionRunStatus.COMPLETED or bool(invalidated)):
        pct = 99.0

    return WorkflowProgressSnapshot(
        completed_mandatory_phases=completed_mandatory,
        total_applicable_mandatory_phases=applicable_mandatory,
        progress_percent=pct,
        invalidated_phases=invalidated,
        correction_attempts=len(run.correction_history),
    )


def evaluate_final_approval_prerequisites(run: ExecutionRunRecord | dict[str, Any]) -> tuple[bool, list[str]]:
    """Return (can_approve, unmet_prerequisites) for the Final Human PR Approval gate (HITL 2)."""
    data = run.model_dump(mode="json") if isinstance(run, ExecutionRunRecord) else run
    reasons: list[str] = []

    status = str(data.get("status") or "")
    if status != ExecutionRunStatus.AWAITING_HUMAN_APPROVAL.value:
        reasons.append(f"Run is currently '{status}', not awaiting human approval.")

    head_sha = str(data.get("current_commit_sha") or "")
    human_app = data.get("human_approval") or {}
    bound_sha = str(human_app.get("bound_commit_sha") or "")
    if not head_sha:
        reasons.append("No verified head commit SHA is recorded.")
    elif bound_sha and bound_sha != head_sha:
        reasons.append("PR head revision has changed since approval was requested.")
    if human_app.get("stale"):
        reasons.append("Current approval request is stale; fresh verification is required.")

    # Integration & artifact integrity binding
    integ = data.get("integration_result") or {}
    if integ and not integ.get("succeeded"):
        reasons.append("Code and test integration did not succeed.")
    integ_digest = str(integ.get("artifact_digest") or "")
    bound_art = str(human_app.get("bound_artifact_digest") or "")
    if integ_digest and bound_art and integ_digest != bound_art:
        reasons.append("Integrated artifact digest changed since approval was requested.")

    # PR head revision binding when PR exists
    pr = data.get("pull_request") or {}
    pr_head = str(pr.get("head_commit_sha") or "")
    if pr.get("created") and pr_head and head_sha and pr_head != head_sha:
        reasons.append("Pull Request head commit SHA does not match the reviewed commit revision.")

    skip_local_tv = bool(data.get("skip_testing_and_validation"))
    skip_testing = bool(data.get("skip_testing")) if "skip_testing" in data else skip_local_tv
    skip_validation = bool(data.get("skip_validation")) if "skip_validation" in data else skip_local_tv
    if skip_local_tv and not skip_testing and not skip_validation:
        skip_testing = True
        skip_validation = True
    continue_on_fail = bool(data.get("continue_on_test_validation_failure"))

    # Mandatory CI must pass on exact PR head commit; AI review alone NEVER unlocks approval!
    ci = data.get("ci_record") or {}
    if not ci or not ci.get("mandatory_passed") or ci.get("stale"):
        reasons.append(
            f"Mandatory CI checks have not passed for current commit (status='{ci.get('status', 'not_started')}'). "
            "AI review evidence alone cannot enable final human approval."
        )
    elif ci.get("commit_sha") and head_sha and ci.get("commit_sha") != head_sha:
        reasons.append("CI evidence belongs to an older commit revision.")

    remote_ci_verified = (
        ci.get("mode") == "github_actions"
        and bool(ci.get("mandatory_passed"))
        and not ci.get("stale")
        and (not ci.get("commit_sha") or not head_sha or ci.get("commit_sha") == head_sha)
    )

    # Testing evidence verification (when local testing was not diagnostically skipped)
    test_ev = data.get("testing_evidence") or {}
    if not skip_testing and not continue_on_fail and test_ev:
        if test_ev.get("execution_status") != "passed" or not test_ev.get("evidence_verified"):
            reasons.append(
                f"Mandatory automated testing has not passed with verified evidence "
                f"(status='{test_ev.get('execution_status', 'not_executed')}')."
            )
        elif test_ev.get("artifact_digest") and integ_digest and test_ev.get("artifact_digest") != integ_digest:
            reasons.append("Testing evidence belongs to an older artifact digest.")

    # Validation & mandatory quality gates (independent of weighted score)
    val = data.get("validation_evidence") or {}
    if val.get("secret_findings") or val.get("protected_file_violations"):
        reasons.append("Secret or protected-file security violations cannot be bypassed.")
    elif (
        not val.get("mandatory_gates_passed")
        and not (skip_validation and remote_ci_verified)
        and not continue_on_fail
    ):
        reasons.append(
            "Local validation was skipped or failed and no independently verified GitHub CI pass "
            "is present for this commit revision."
        )

    review = data.get("latest_review") or {}
    if not review or review.get("stale"):
        reasons.append("Current commit revision is missing fresh AI Review evidence.")
    else:
        if review.get("reviewed_commit_sha") and head_sha and review.get("reviewed_commit_sha") != head_sha:
            reasons.append("Review evidence belongs to an older commit revision.")
        unresolved = [
            f
            for f in (review.get("findings") or [])
            if f.get("actionable") and f.get("severity") in {"critical", "high"}
        ]
        if unresolved:
            reasons.append(f"{len(unresolved)} unresolved critical/high review finding(s) require correction.")

    return len(reasons) == 0, reasons
