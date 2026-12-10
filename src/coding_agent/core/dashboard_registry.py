"""Centralized eight-stage SDLC dashboard registry, status derivation, and DoD evaluator.

Pure Python module (no Streamlit or pandas imports) so both ``ui/app.py`` and unit/UI tests
can inspect the canonical eight-stage model, derive truthful stage statuses from backend state,
and evaluate Definition of Done criteria deterministically.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from coding_agent.core.ui_status import evaluate_final_approval_prerequisites

StageStatusLabel = Literal[
    "Not Started",
    "Ready",
    "Running",
    "Awaiting Approval",
    "Completed",
    "Failed",
    "Blocked",
    "Degraded",
    "Not Implemented",
]

VALID_STAGE_STATUSES: tuple[StageStatusLabel, ...] = (
    "Not Started",
    "Ready",
    "Running",
    "Awaiting Approval",
    "Completed",
    "Failed",
    "Blocked",
    "Degraded",
    "Not Implemented",
)

# Canonical color & Streamlit badge color mapping for the 9 dashboard status indicators
STAGE_STATUS_META: dict[StageStatusLabel, tuple[str, str, str]] = {
    # status: (hex_color, streamlit_badge_color, material_icon)
    "Not Started": ("#6B7280", "gray", ":material/radio_button_unchecked:"),
    "Ready": ("#0284C7", "blue", ":material/play_circle:"),
    "Running": ("#2563EB", "blue", ":material/sync:"),
    "Awaiting Approval": ("#D97706", "orange", ":material/hourglass_top:"),
    "Completed": ("#16A34A", "green", ":material/check_circle:"),
    "Failed": ("#DC2626", "red", ":material/cancel:"),
    "Blocked": ("#9333EA", "violet", ":material/block:"),
    "Degraded": ("#EA580C", "orange", ":material/warning:"),
    "Not Implemented": ("#64748B", "gray", ":material/construction:"),
}


@dataclass(frozen=True)
class DashboardStageSpec:
    stage_id: str
    order: int
    title: str
    short_title: str
    icon: str
    description: str
    sub_tabs: tuple[str, ...]
    backend_phases: tuple[str, ...] = ()


EIGHT_STAGE_REGISTRY: tuple[DashboardStageSpec, ...] = (
    DashboardStageSpec(
        stage_id="start",
        order=1,
        title="Start",
        short_title="Start",
        icon=":material/rocket_launch:",
        description="Project setup, repository knowledge base, MCP connections, and LLM configuration.",
        sub_tabs=(
            "Project Setup",
            "Repository Knowledge Base",
            "MCP Connections",
            "LLM Configuration",
        ),
        backend_phases=(),
    ),
    DashboardStageSpec(
        stage_id="requirement",
        order=2,
        title="Requirement",
        short_title="Requirement",
        icon=":material/assignment:",
        description="Jira ticket intake, requirement analysis, acceptance criteria, and testing criteria.",
        sub_tabs=(
            "Jira Ticket",
            "Requirement Analysis",
            "Acceptance Criteria",
            "Testing Criteria",
        ),
        backend_phases=("requirement_analysis",),
    ),
    DashboardStageSpec(
        stage_id="plan",
        order=3,
        title="Plan",
        short_title="Plan",
        icon=":material/architecture:",
        description="Task breakdown, implementation plan, repository-aware validation, and human GO/NO GO approval.",
        sub_tabs=(
            "Task Breakdown",
            "Implementation Plan",
            "Repository-Aware Validation",
            "Human Approval",
        ),
        backend_phases=(
            "implementation_plan",
            "plan_approval",
            "go_initiation",
        ),
    ),
    DashboardStageSpec(
        stage_id="implementation",
        order=4,
        title="Implementation",
        short_title="Implementation",
        icon=":material/code:",
        description="Isolated feature branch, repository context, code generation, changed files, Git diff, and metrics.",
        sub_tabs=(
            "Repository Context",
            "Code Generation",
            "Modified Files",
            "Git Diff",
            "Execution Metrics",
        ),
        backend_phases=(
            "branch_creation",
            "coding_agent",
            "code_test_integration",
        ),
    ),
    DashboardStageSpec(
        stage_id="testing",
        order=5,
        title="Testing",
        short_title="Testing",
        icon=":material/science:",
        description="Generated test cases, deterministic test execution, regression results, coverage, and logs.",
        sub_tabs=(
            "Test Cases",
            "Test Execution",
            "Regression Testing",
            "Coverage",
            "Execution Logs",
        ),
        backend_phases=(
            "test_case_agent",
            "testing_agent",
        ),
    ),
    DashboardStageSpec(
        stage_id="review",
        order=6,
        title="Review",
        short_title="Review",
        icon=":material/rate_review:",
        description="Deterministic tools, risk classification, independent LLM reviews, REAV fusion, findings, and post-review Human Approval.",
        sub_tabs=(
            "Deterministic Tool Review",
            "Risk Classification",
            "Independent LLM Reviews",
            "Ensemble Fusion",
            "Adversarial Verification",
            "Consolidated Findings",
            "Review Metrics",
            "Human Approval",
        ),
        backend_phases=(
            "review_agent",
            "review_correction",
            "human_approval",
        ),
    ),
    DashboardStageSpec(
        stage_id="quality",
        order=7,
        title="Quality",
        short_title="Quality",
        icon=":material/verified:",
        description="Quality score, mandatory quality gates, SE benchmarks, productivity metrics, and cost analysis.",
        sub_tabs=(
            "Quality Score",
            "Quality Gates",
            "Software Engineering Benchmarks",
            "Productivity Metrics",
            "Cost Analysis",
        ),
        backend_phases=(
            "validation_agent",
            "scoring_reporting",
        ),
    ),
    DashboardStageSpec(
        stage_id="dod",
        order=8,
        title="DoD Criteria",
        short_title="DoD Criteria",
        icon=":material/fact_check:",
        description="Definition of Done checklist, final human approval, GitHub delivery, and consolidated report.",
        sub_tabs=(
            "Definition of Done Checklist",
            "Final Human Approval",
            "GitHub Delivery",
            "Consolidated Report",
        ),
        backend_phases=(
            "git_commit",
            "git_push",
            "pr_creation",
            "ci_verification",
            "human_approval",
            "dev_validation",
        ),
    ),
)

STAGE_BY_ID: dict[str, DashboardStageSpec] = {
    spec.stage_id: spec for spec in EIGHT_STAGE_REGISTRY
}


def _phase_status_map(run: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(run, dict):
        return {}
    out: dict[str, str] = {}
    for item in run.get("stages") or []:
        if isinstance(item, dict) and item.get("stage"):
            out[str(item["stage"])] = str(item.get("status") or "pending").lower()
    return out


def evaluate_dod_checklist(
    *,
    planning_result: dict[str, Any] | None,
    execution_run: dict[str, Any] | None,
) -> dict[str, Any]:
    """Deterministically evaluate Definition of Done criteria split into pre-delivery vs post-delivery.

    Never fabricates passing evidence and never marks the workflow complete unless every
    applicable mandatory criterion is satisfied.
    """
    req = (planning_result or {}).get("requirement") or {}
    plan = (planning_result or {}).get("plan") or {}
    plan_approval = (planning_result or {}).get("approval") or {}
    run = execution_run or {}
    integ = run.get("integration_result") or {}
    test_ev = run.get("testing_evidence") or {}
    val_ev = run.get("validation_evidence") or {}
    latest_review = run.get("latest_review") or {}
    human_app = run.get("human_approval") or {}
    pr = run.get("pull_request") or {}
    ci = run.get("ci_record") or {}
    dev_val = run.get("dev_validation") or {}
    commits = run.get("commits") or []
    skip_local = bool(run.get("skip_testing_and_validation"))
    skip_testing = bool(run.get("skip_testing")) if "skip_testing" in run else skip_local
    skip_validation = bool(run.get("skip_validation")) if "skip_validation" in run else skip_local
    if skip_local and not skip_testing and not skip_validation:
        skip_testing = True
        skip_validation = True

    def _item(
        criterion_id: str,
        category: Literal["pre_delivery", "post_delivery"],
        label: str,
        mandatory: bool,
        status: StageStatusLabel,
        evidence: str,
    ) -> dict[str, Any]:
        return {
            "id": criterion_id,
            "category": category,
            "label": label,
            "mandatory": mandatory,
            "status": status,
            "evidence": evidence,
        }

    # --- Pre-Delivery Approval Criteria ---
    req_ok = bool(req.get("title") and req.get("description"))
    ac_list = req.get("acceptance_criteria") or []
    tc_list = req.get("testing_criteria") or []

    plan_status_raw = str(plan_approval.get("status") or "not_requested").lower()
    if plan_status_raw == "approved":
        plan_dod_status: StageStatusLabel = "Completed"
        plan_dod_ev = f"Approved by {plan_approval.get('reviewer') or 'reviewer'}."
    elif plan_status_raw == "pending":
        plan_dod_status = "Awaiting Approval"
        plan_dod_ev = "Implementation plan is awaiting human GO/NO GO decision."
    elif plan_status_raw == "rejected":
        plan_dod_status = "Failed"
        plan_dod_ev = "Implementation plan was rejected (NO GO)."
    elif plan_status_raw == "revision_requested":
        plan_dod_status = "Blocked"
        plan_dod_ev = "Plan revision requested before implementation can proceed."
    elif plan:
        plan_dod_status = "Ready"
        plan_dod_ev = "Plan generated; approval checkpoint not recorded."
    else:
        plan_dod_status = "Not Started"
        plan_dod_ev = "No implementation plan generated yet."

    if integ.get("succeeded") and (integ.get("integrated_files") or []):
        impl_status: StageStatusLabel = "Completed"
        impl_ev = f"{len(integ.get('integrated_files') or [])} file(s) integrated cleanly."
    elif run:
        p_map = _phase_status_map(run)
        if p_map.get("coding_agent") in {"failed"} or p_map.get("code_test_integration") in {"failed"}:
            impl_status = "Failed"
            impl_ev = "Coding or integration phase failed."
        elif (
            p_map.get("branch_creation") == "blocked"
            or p_map.get("git_branch_creation") == "blocked"
        ):
            impl_status = "Blocked"
            impl_ev = str(run.get("failure_reason") or "Feature branch creation blocked.")
        elif p_map.get("coding_agent") in {"running", "retrying"}:
            impl_status = "Running"
            impl_ev = "Coding Agent is currently running."
        else:
            impl_status = "Not Started"
            impl_ev = "Implementation changes not yet integrated."
    else:
        impl_status = "Not Started"
        impl_ev = "Execution workflow has not been triggered."

    if skip_testing:
        test_dod_status: StageStatusLabel = "Degraded"
        test_dod_ev = "Local Testing Agent was skipped (diagnostic mode); verification deferred to CI."
    elif test_ev.get("execution_status") == "passed" and test_ev.get("evidence_verified"):
        test_dod_status = "Completed"
        test_dod_ev = (
            f"{int(test_ev.get('passed_tests') or 0)}/{int(test_ev.get('total_tests') or 0)} "
            f"tests passed ({test_ev.get('adapter') or 'verified'})."
        )
    elif test_ev.get("execution_status") == "blocked":
        test_dod_status = "Blocked"
        test_dod_ev = f"Testing blocked ({test_ev.get('failure_classification') or 'infrastructure_error'})."
    elif test_ev.get("execution_status") in {"failed", "timed_out", "no_tests_discovered"}:
        test_dod_status = "Failed"
        test_dod_ev = (
            f"Testing failed ({test_ev.get('failure_classification') or test_ev.get('execution_status')}, "
            f"failed={int(test_ev.get('failed_tests') or 0)})."
        )
    else:
        test_dod_status = "Not Started"
        test_dod_ev = "No verified test execution evidence recorded yet."

    sec_findings = val_ev.get("security_findings") or []
    secret_findings = val_ev.get("secret_findings") or []
    crit_sec = [f for f in sec_findings if isinstance(f, dict) and str(f.get("severity", "")).lower() == "critical"]
    if secret_findings or crit_sec:
        sec_dod_status: StageStatusLabel = "Blocked"
        sec_dod_ev = f"{len(secret_findings)} secret finding(s) and {len(crit_sec)} critical security finding(s)."
    elif skip_validation:
        sec_dod_status = "Degraded"
        sec_dod_ev = "Local Validation Agent skipped; secret scanning & protected-file guards active on commit."
    elif val_ev.get("status") == "passed" or val_ev.get("mandatory_gates_passed"):
        sec_dod_status = "Completed"
        sec_dod_ev = "Secret scanning, security guardrails, and protected-file integrity passed."
    elif val_ev.get("status") in {"failed", "blocked"}:
        sec_dod_status = "Blocked" if val_ev.get("status") == "blocked" else "Failed"
        sec_dod_ev = str(val_ev.get("summary") or "Mandatory validation gate failed.")
    else:
        sec_dod_status = "Not Started"
        sec_dod_ev = "Validation security gates not yet executed."

    review_findings = latest_review.get("findings") or []
    unresolved_critical = [
        f
        for f in review_findings
        if isinstance(f, dict)
        and str(f.get("severity", "")).lower() in {"critical", "high"}
        and f.get("confirmed", True)
    ]
    if latest_review and not latest_review.get("stale"):
        if unresolved_critical:
            rev_dod_status: StageStatusLabel = "Failed"
            rev_dod_ev = f"{len(unresolved_critical)} unresolved critical/high review finding(s)."
        else:
            rev_dod_status = "Completed"
            rev_dod_ev = f"Review verdict: {latest_review.get('verdict', 'comment')} (0 critical/high confirmed findings)."
    elif latest_review and latest_review.get("stale"):
        rev_dod_status = "Degraded"
        rev_dod_ev = "Previous review is stale after a newer commit; fresh review required."
    else:
        rev_dod_status = "Not Started"
        rev_dod_ev = "Automated code review has not completed yet."

    traceability = val_ev.get("requirement_traceability") or {}
    if traceability:
        doc_dod_status: StageStatusLabel = "Completed"
        doc_dod_ev = f"Requirement traceability recorded for {len(traceability)} criterion(a)."
    elif plan and req_ok:
        doc_dod_status = "Ready"
        doc_dod_ev = "Plan documentation generated; runtime traceability pending validation."
    else:
        doc_dod_status = "Not Started"
        doc_dod_ev = "Documentation and traceability evidence not yet available."

    human_decision = str(human_app.get("decision") or "pending").lower()
    head_sha = str(run.get("current_commit_sha") or "")
    bound_sha = str(human_app.get("bound_commit_sha") or "")
    approval_stale = bool(human_app.get("stale")) or (bool(head_sha) and bool(bound_sha) and head_sha != bound_sha)
    if human_decision == "approve" and bound_sha and not approval_stale:
        final_human_status: StageStatusLabel = "Completed"
        id_note = (
            "verified"
            if human_app.get("reviewer_identity_type") == "authenticated"
            else "self-reported"
        )
        final_human_ev = (
            f"Approved by {human_app.get('reviewer') or 'reviewer'} ({id_note}) "
            f"for commit {bound_sha[:10]}."
        )
    elif approval_stale and human_decision == "approve":
        final_human_status = "Degraded"
        final_human_ev = (
            str(human_app.get("invalidation_reason") or "Previous approval was invalidated by a newer commit; fresh approval required.")
        )
    elif run.get("status") == "awaiting_human_approval":
        final_human_status = "Awaiting Approval"
        final_human_ev = "Awaiting post-review human approval before final delivery."
    elif human_decision == "reject" or run.get("status") == "rejected":
        final_human_status = "Failed"
        final_human_ev = f"Rejected by {human_app.get('reviewer') or 'reviewer'}: {human_app.get('comments') or 'No reason recorded.'}"
    elif human_decision == "request_changes" or run.get("status") == "changes_requested":
        final_human_status = "Awaiting Approval"
        final_human_ev = f"Changes requested by {human_app.get('reviewer') or 'reviewer'}: {human_app.get('comments') or ''}"
    else:
        final_human_status = "Not Started"
        final_human_ev = "Post-review human approval has not been reached yet."

    # --- Post-Delivery PR & CI Validation Criteria ---
    if commits:
        commit_status: StageStatusLabel = "Completed"
        commit_ev = f"{len(commits)} commit(s) recorded (head {str(run.get('current_commit_sha') or '-')[:10]})."
    elif run.get("status") == "awaiting_authorization":
        commit_status = "Awaiting Approval"
        commit_ev = "Paused awaiting explicit authorization before remote push/PR."
    else:
        commit_status = "Not Started"
        commit_ev = "No feature branch commit recorded yet."

    if pr.get("created") or pr.get("pr_number"):
        pr_status: StageStatusLabel = "Completed"
        pr_ev = f"PR #{pr.get('pr_number')} ({pr.get('status') or 'open'}) on {pr.get('head_branch') or '-'}."
    elif run.get("status") == "awaiting_authorization":
        pr_status = "Awaiting Approval"
        pr_ev = "Awaiting explicit PR creation authorization."
    else:
        pr_status = "Not Started"
        pr_ev = "Pull Request has not been created."

    ci_raw = str(ci.get("status") or "not_started").lower()
    if ci.get("mandatory_passed") and not ci.get("stale"):
        ci_dod_status: StageStatusLabel = "Completed"
        ci_dod_ev = (
            f"CI passed ({int(ci.get('passed_checks') or 0)}/{int(ci.get('total_checks') or 0)} checks) "
            f"for commit {str(ci.get('commit_sha') or '-')[:10]}."
        )
    elif ci.get("stale"):
        ci_dod_status = "Degraded"
        ci_dod_ev = "CI evidence is stale for the current head commit."
    elif ci_raw in {"running", "queued", "pending", "in_progress"}:
        ci_dod_status = "Running"
        ci_dod_ev = f"CI checks in progress ({ci_raw})."
    elif ci_raw in {"failed", "failure"}:
        ci_dod_status = "Failed"
        ci_dod_ev = str(ci.get("summary") or "One or more mandatory CI checks failed.")
    elif ci_raw in {"blocked", "cancelled"}:
        ci_dod_status = "Blocked"
        ci_dod_ev = str(ci.get("summary") or f"CI gate {ci_raw}.")
    else:
        ci_dod_status = "Not Started"
        ci_dod_ev = "PR CI checks have not run yet."

    if dev_val.get("executed") and dev_val.get("passed"):
        dev_dod_status: StageStatusLabel = "Completed"
        dev_dod_ev = str(dev_val.get("summary") or "Isolated DEV validation passed.")
    elif dev_val.get("executed") and not dev_val.get("passed"):
        dev_dod_status = "Failed"
        dev_dod_ev = str(dev_val.get("summary") or "DEV validation failed.")
    elif dev_val and not dev_val.get("executed"):
        dev_dod_status = "Degraded"
        dev_dod_ev = str(dev_val.get("summary") or "DEV validation skipped/not authorized.")
    else:
        dev_dod_status = "Not Started"
        dev_dod_ev = "DEV validation runs after final human approval."

    pre_delivery = [
        _item(
            "dod_requirements",
            "pre_delivery",
            "Requirements, Acceptance Criteria & Testing Criteria Defined",
            True,
            "Completed" if (req_ok and (ac_list or tc_list)) else ("Ready" if req_ok else "Not Started"),
            (
                f"Title + {len(ac_list)} acceptance & {len(tc_list)} testing criterion(a)."
                if req_ok
                else "Requirement input not submitted."
            ),
        ),
        _item(
            "dod_plan_approval",
            "pre_delivery",
            "Implementation Plan Approved (Human GO Gate)",
            True,
            plan_dod_status,
            plan_dod_ev,
        ),
        _item(
            "dod_implementation",
            "pre_delivery",
            "Isolated Implementation & Code/Test Integration",
            True,
            impl_status,
            impl_ev,
        ),
        _item(
            "dod_testing",
            "pre_delivery",
            "Mandatory Automated Testing Evidence Verified",
            True,
            test_dod_status,
            test_dod_ev,
        ),
        _item(
            "dod_security_gates",
            "pre_delivery",
            "Security Guardrails, Secret Scanning & Protected Files",
            True,
            sec_dod_status,
            sec_dod_ev,
        ),
        _item(
            "dod_review_findings",
            "pre_delivery",
            "No Unresolved Critical/High Review Findings",
            True,
            rev_dod_status,
            rev_dod_ev,
        ),
        _item(
            "dod_documentation",
            "pre_delivery",
            "Documentation & Requirement Traceability",
            False,
            doc_dod_status,
            doc_dod_ev,
        ),
        _item(
            "dod_final_human_approval",
            "pre_delivery",
            "Final Commit-Bound Human PR Approval",
            True,
            final_human_status,
            final_human_ev,
        ),
    ]

    post_delivery = [
        _item(
            "dod_git_commit",
            "post_delivery",
            "Authorized Feature Branch Commit",
            True,
            commit_status,
            commit_ev,
        ),
        _item(
            "dod_pr_created",
            "post_delivery",
            "GitHub Pull Request Created / Updated",
            bool(pr.get("created") or pr.get("pr_number")),
            pr_status,
            pr_ev,
        ),
        _item(
            "dod_ci_validation",
            "post_delivery",
            "Mandatory PR CI Checks Verified Against Exact Head Commit",
            bool(ci.get("checks") or pr.get("created") or skip_testing or skip_validation),
            ci_dod_status,
            ci_dod_ev,
        ),
        _item(
            "dod_dev_validation",
            "post_delivery",
            "Post-Approval Isolated DEV Validation",
            False,
            dev_dod_status,
            dev_dod_ev,
        ),
    ]

    all_items = [*pre_delivery, *post_delivery]
    mandatory_items = [i for i in all_items if i["mandatory"]]
    mandatory_passed = [i for i in mandatory_items if i["status"] == "Completed"]
    can_approve_now, unmet_approval = (
        evaluate_final_approval_prerequisites(run) if run else (False, ["No execution run active."])
    )
    workflow_complete = bool(mandatory_items) and len(mandatory_passed) == len(mandatory_items) and not skip_local

    return {
        "pre_delivery": pre_delivery,
        "post_delivery": post_delivery,
        "mandatory_completed": len(mandatory_passed),
        "mandatory_total": len(mandatory_items),
        "workflow_complete": workflow_complete,
        "can_approve_final": can_approve_now,
        "unmet_approval_prerequisites": unmet_approval,
    }


def compute_eight_stage_statuses(
    *,
    planning_result: dict[str, Any] | None = None,
    repo_context_snapshot: dict[str, Any] | None = None,
    jira_preview: dict[str, Any] | None = None,
    execution_run: dict[str, Any] | None = None,
    llm_configured: bool = True,
) -> dict[str, StageStatusLabel]:
    """Derive truthful statuses for all eight primary dashboard stages from real state."""
    p_res = planning_result or {}
    repo_ctx = p_res.get("repository_context") or repo_context_snapshot
    run = execution_run or {}
    p_map = _phase_status_map(run)
    approval = p_res.get("approval") if isinstance(p_res.get("approval"), dict) else {}
    approval_status = str(approval.get("status") or "not_requested").lower()

    # 1. Start
    if isinstance(repo_ctx, dict) and repo_ctx:
        gh = repo_ctx.get("github_context") if isinstance(repo_ctx.get("github_context"), dict) else {}
        if repo_ctx.get("warnings") or gh.get("errors"):
            start_status: StageStatusLabel = "Degraded"
        else:
            start_status = "Completed"
    elif llm_configured:
        start_status = "Ready"
    else:
        start_status = "Not Started"

    # 2. Requirement
    if p_res.get("requirement") and p_res.get("analysis"):
        req_status: StageStatusLabel = "Completed"
    elif jira_preview or p_res.get("requirement"):
        req_status = "Ready"
    else:
        req_status = "Not Started"

    # 3. Plan
    if p_res.get("plan"):
        if approval_status == "approved":
            plan_status: StageStatusLabel = "Completed"
        elif approval_status == "pending":
            plan_status = "Awaiting Approval"
        elif approval_status == "rejected":
            plan_status = "Failed"
        elif approval_status == "revision_requested":
            plan_status = "Blocked"
        else:
            plan_status = "Ready"
    elif req_status == "Completed":
        plan_status = "Ready"
    else:
        plan_status = "Not Started"

    # 4. Implementation
    branch_st = p_map.get("branch_creation") or p_map.get("git_branch_creation")
    impl_phases = [branch_st, p_map.get("coding_agent"), p_map.get("code_test_integration")]
    if any(s == "failed" for s in impl_phases):
        impl_status: StageStatusLabel = "Failed"
    elif any(s == "blocked" for s in impl_phases):
        impl_status = "Blocked"
    elif any(s in {"running", "retrying"} for s in impl_phases):
        impl_status = "Running"
    elif (
        p_map.get("coding_agent") == "completed"
        and p_map.get("code_test_integration") == "completed"
    ) or (run.get("integration_result") or {}).get("succeeded"):
        impl_status = "Completed"
    elif approval_status == "approved":
        impl_status = "Ready"
    else:
        impl_status = "Not Started"

    # 5. Testing
    test_ev = run.get("testing_evidence") or {}
    skip_testing_run = bool(
        run.get("skip_testing")
        if "skip_testing" in run
        else run.get("skip_testing_and_validation")
    )
    skip_validation_run = bool(
        run.get("skip_validation")
        if "skip_validation" in run
        else run.get("skip_testing_and_validation")
    )
    testing_reached = bool(test_ev) or p_map.get("testing_agent") not in {None, "pending"} or p_map.get("test_case_agent") not in {None, "pending"}
    if not testing_reached and impl_status in {"Blocked", "Failed", "Not Started", "Ready"}:
        test_status: StageStatusLabel = "Not Started"
    elif p_map.get("testing_agent") == "skipped" or (skip_testing_run and impl_status == "Completed"):
        test_status = "Degraded"
    elif p_map.get("testing_agent") in {"running", "retrying"} or p_map.get("test_case_agent") in {"running", "retrying"}:
        test_status = "Running"
    elif p_map.get("testing_agent") == "blocked" or test_ev.get("execution_status") == "blocked":
        test_status = "Blocked"
    elif p_map.get("testing_agent") == "failed" or test_ev.get("execution_status") in {
        "failed",
        "timed_out",
        "no_tests_discovered",
    }:
        test_status = "Failed"
    elif (
        test_ev.get("execution_status") == "passed" and test_ev.get("evidence_verified")
    ) or p_map.get("testing_agent") == "completed":
        test_status = "Completed"
    elif impl_status == "Completed":
        test_status = "Ready"
    else:
        test_status = "Not Started"

    # 6. Review (distinguishes AI Review completion from post-review Human Approval completion!)
    latest_review = run.get("latest_review") or {}
    human_app = run.get("human_approval") or {}
    human_decision = str(human_app.get("decision") or "pending").lower()
    head_sha = str(run.get("current_commit_sha") or "")
    bound_sha = str(human_app.get("bound_commit_sha") or "")
    approval_valid = (
        human_decision == "approve"
        and bool(bound_sha)
        and not human_app.get("stale")
        and (not head_sha or bound_sha == head_sha)
    )
    run_status_str = str(run.get("status") or "").lower()
    corr_st = p_map.get("review_correction") or p_map.get("correction_cycle")
    if p_map.get("review_agent") in {"running", "retrying"} or corr_st in {"running", "retrying"}:
        review_status: StageStatusLabel = "Running"
    elif p_map.get("review_agent") == "blocked":
        review_status = "Blocked"
    elif p_map.get("review_agent") == "failed" or human_decision == "reject" or run_status_str == "rejected":
        review_status = "Failed"
    elif (
        run_status_str in {"awaiting_human_approval", "changes_requested"}
        or human_decision == "request_changes"
        or (latest_review and not latest_review.get("stale") and not approval_valid)
    ):
        review_status = "Awaiting Approval"
    elif latest_review and latest_review.get("stale"):
        review_status = "Degraded"
    elif approval_valid and (latest_review or p_map.get("review_agent") == "completed"):
        review_status = "Completed"
    elif impl_status == "Completed" and test_status in {"Completed", "Degraded"}:
        review_status = "Ready"
    else:
        review_status = "Not Started"

    # 7. Quality
    val_ev = run.get("validation_evidence") or {}
    scoring_rep = (run.get("metrics") or {}).get("scoring_report") or {}
    scoring_st = p_map.get("scoring_reporting") or p_map.get("scoring_and_reporting")
    val_reached = bool(val_ev) or bool(scoring_rep) or p_map.get("validation_agent") not in {None, "pending"}
    if not val_reached and impl_status in {"Blocked", "Failed", "Not Started", "Ready"}:
        quality_status: StageStatusLabel = "Not Started"
    elif p_map.get("validation_agent") == "blocked" or val_ev.get("status") == "blocked":
        quality_status = "Blocked"
    elif p_map.get("validation_agent") == "failed" or val_ev.get("status") == "failed":
        quality_status = "Failed"
    elif p_map.get("validation_agent") in {"running", "retrying"} or scoring_st == "running":
        quality_status = "Running"
    elif p_map.get("validation_agent") == "skipped" or (
        (skip_validation_run or run.get("unevaluated_criteria")) and val_reached
    ):
        quality_status = "Degraded"
    elif (val_ev.get("status") == "passed" or val_ev.get("passed")) and (
        scoring_rep or p_map.get("validation_agent") == "completed"
    ):
        quality_status = "Completed"
    elif review_status == "Completed" or test_status == "Completed":
        quality_status = "Ready"
    else:
        quality_status = "Not Started"

    # 8. DoD Criteria
    dod_eval = evaluate_dod_checklist(planning_result=planning_result, execution_run=execution_run)
    run_status = str(run.get("status") or "").lower()
    if run_status in {"awaiting_human_approval", "awaiting_authorization"}:
        dod_status: StageStatusLabel = "Awaiting Approval"
    elif run_status in {"failed", "rejected"}:
        dod_status = "Failed"
    elif run_status in {"blocked", "cancelled", "interrupted"}:
        dod_status = "Blocked"
    elif run_status in {"queued", "running", "retrying"}:
        dod_status = "Running"
    elif dod_eval["workflow_complete"]:
        dod_status = "Completed"
    elif run_status == "completed":
        dod_status = "Degraded"
    elif quality_status in {"Completed", "Degraded"}:
        dod_status = "Ready"
    else:
        dod_status = "Not Started"

    return {
        "start": start_status,
        "requirement": req_status,
        "plan": plan_status,
        "implementation": impl_status,
        "testing": test_status,
        "review": review_status,
        "quality": quality_status,
        "dod": dod_status,
    }


def compute_overall_dashboard_progress(statuses: dict[str, StageStatusLabel]) -> tuple[float, int, int]:
    """Compute overall completion percentage across the eight primary stages."""
    total = len(EIGHT_STAGE_REGISTRY)
    completed = sum(1 for spec in EIGHT_STAGE_REGISTRY if statuses.get(spec.stage_id) == "Completed")
    pct = round((completed / total) * 100.0, 1) if total else 0.0
    return pct, completed, total


def resolve_default_active_stage(
    *,
    planning_result: dict[str, Any] | None,
    execution_run: dict[str, Any] | None,
) -> str:
    """Choose the most relevant primary stage when the user has not explicitly navigated."""
    if isinstance(execution_run, dict) and execution_run:
        run_status = str(execution_run.get("status") or "").lower()
        if run_status in {"awaiting_human_approval", "changes_requested"}:
            return "review"
        if run_status in {"awaiting_authorization", "completed"}:
            return "dod"
        p_map = _phase_status_map(execution_run)
        if p_map.get("review_agent") in {"running", "retrying", "failed", "blocked"}:
            return "review"
        if p_map.get("testing_agent") in {"running", "retrying", "failed", "blocked"}:
            return "testing"
        if p_map.get("validation_agent") in {"running", "retrying", "failed", "blocked"}:
            return "quality"
        return "implementation"
    if isinstance(planning_result, dict) and planning_result:
        return "plan"
    return "start"
