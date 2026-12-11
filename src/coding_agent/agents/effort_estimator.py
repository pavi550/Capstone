"""LLM-powered manual engineering effort estimator and Manual vs. Agentic comparison helpers.

Strictly estimates realistic human-led manual SDLC effort using ONLY task scope, acceptance/testing
criteria, plan structure, and produced diff/file scope — intentionally blind to agent runtime to
avoid anchoring bias.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from coding_agent.config import settings
from coding_agent.core.logging_config import get_logger, log_event
from coding_agent.llm.provider import get_structured_llm
from coding_agent.schemas.execution import (
    ExecutionRunRecord,
    ManualEffortEstimateRecord,
    utc_now_iso,
)

logger = get_logger("coding_agent.agent.effort_estimator")


class _StructuredManualEffortResponse(BaseModel):
    complexity_tier: Literal["Low", "Medium", "High", "Very High"] = "Medium"
    confidence: Literal["low", "medium", "high"] = "medium"
    requirement_analysis_minutes: float = Field(..., ge=1.0, le=2400.0)
    design_and_planning_minutes: float = Field(..., ge=1.0, le=2400.0)
    implementation_minutes: float = Field(..., ge=1.0, le=4800.0)
    test_authoring_minutes: float = Field(..., ge=1.0, le=3600.0)
    local_testing_and_debugging_minutes: float = Field(..., ge=1.0, le=2400.0)
    code_review_and_rework_minutes: float = Field(..., ge=1.0, le=2400.0)
    assumptions: list[str] = Field(default_factory=list)
    rationale: str = Field(..., min_length=10)


def _count_diff_lines(unified_diff: str) -> tuple[int, int]:
    added = 0
    removed = 0
    for line in (unified_diff or "").splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


def estimate_manual_effort_with_llm(run: ExecutionRunRecord) -> ManualEffortEstimateRecord:
    """Invoke the configured LLM to estimate manual human-led SDLC effort for ``run``."""
    req = run.requirement
    plan = run.approved_plan
    tasks = (run.task_breakdown.tasks if run.task_breakdown else []) or []

    coding_files = list(
        (run.coding_output.modified_files if run.coding_output else [])
        + (run.coding_output.created_files if run.coding_output else [])
    )
    test_files = list(
        (run.testcase_output.modified_files if run.testcase_output else [])
        + (run.testcase_output.created_files if run.testcase_output else [])
    )
    integrated_files = list(run.integration_result.integrated_files) if run.integration_result else []
    diff_text = (
        (run.integration_result.unified_diff if run.integration_result else "")
        or (run.coding_output.unified_diff if run.coding_output else "")
    )
    lines_added, lines_removed = _count_diff_lines(diff_text)

    gen_tests_count = (
        int(run.testing_evidence.generated_tests_executed or 0) if run.testing_evidence else 0
    )
    ac_block = "\n".join(f"- AC{i}: {ac}" for i, ac in enumerate(req.acceptance_criteria, start=1)) or "- None specified"
    tc_block = "\n".join(f"- TC{i}: {tc}" for i, tc in enumerate(req.testing_criteria, start=1)) or "- None specified"
    steps_block = "\n".join(f"- {s}" for s in (plan.implementation_steps or [])[:12]) or "- Not specified"
    files_list = sorted(set(integrated_files or [*coding_files, *test_files]))
    files_block = "\n".join(f"- {f}" for f in files_list[:20]) or "- Not yet recorded"

    # Intentionally omit agent runtime & metrics to prevent anchoring bias in the LLM estimate.
    prompt = f"""You are a senior Enterprise Software Engineering Estimation Expert.
Estimate the realistic **manual human-led SDLC engineering effort (in minutes)** required by a competent mid-level software engineer (familiar with the repository) to complete the task below end-to-end WITHOUT coding agents.

Provide realistic, well-calibrated estimates across six engineering phases:
1. `requirement_analysis_minutes`: Reading Jira ticket, clarifying acceptance/testing criteria, checking existing domain models & conventions.
2. `design_and_planning_minutes`: Inspecting codebase files, designing changes, schema/validation/i18n impact analysis, planning tests.
3. `implementation_minutes`: Writing production code changes, templates/views, validation, localization/i18n, formatting.
4. `test_authoring_minutes`: Writing thorough unit/integration tests covering all acceptance and testing criteria.
5. `local_testing_and_debugging_minutes`: Running Maven/Gradle/pytest builds, diagnosing compile/assertion/regression/style issues, iterating until green.
6. `code_review_and_rework_minutes`: Self-review, preparing PR, addressing peer review feedback and final verification.

STRICT RULES:
- Base your estimate strictly on the task scope, repository stack, acceptance/testing criteria, and file/diff footprint below.
- Do NOT inflate estimates unrealistically (a small focused validation change is typically 45–120 minutes total; a medium entity + UI + i18n + test feature is typically 120–300 minutes; a large multi-module feature is 300–600+ minutes).
- List 2–4 concise engineering assumptions and a clear rationale grounded in the task details.

=== TASK SCOPE ===
Jira Issue: {run.jira_issue_key}
Title: {req.title}
Repository: {run.target_repo.local_path}
Description:
{req.description[:2500]}

Acceptance Criteria ({len(req.acceptance_criteria)}):
{ac_block}

Testing Criteria ({len(req.testing_criteria)}):
{tc_block}

Technical Approach:
{plan.technical_approach[:1500]}

Planned Tasks Count: {len(tasks)}
Implementation Steps:
{steps_block}

Observed Code Footprint:
- Changed / Created Files ({len(files_list)}):
{files_block}
- Code Diff Size: +{lines_added} lines added / -{lines_removed} lines removed
- Generated Test Cases Count: {gen_tests_count}
"""

    llm = get_structured_llm(_StructuredManualEffortResponse)
    parsed = llm.invoke(prompt)
    if not isinstance(parsed, _StructuredManualEffortResponse):
        parsed = _StructuredManualEffortResponse.model_validate(parsed)

    total_mins = round(
        parsed.requirement_analysis_minutes
        + parsed.design_and_planning_minutes
        + parsed.implementation_minutes
        + parsed.test_authoring_minutes
        + parsed.local_testing_and_debugging_minutes
        + parsed.code_review_and_rework_minutes,
        2,
    )
    record = ManualEffortEstimateRecord(
        methodology_label="LLM-Estimated Manual Baseline",
        estimated_by_provider=str(settings.llm_provider or "configured"),
        estimated_by_model=str(settings.llm_model or "configured"),
        estimated_at=utc_now_iso(),
        complexity_tier=parsed.complexity_tier,
        confidence=parsed.confidence,
        requirement_analysis_minutes=round(float(parsed.requirement_analysis_minutes), 2),
        design_and_planning_minutes=round(float(parsed.design_and_planning_minutes), 2),
        implementation_minutes=round(float(parsed.implementation_minutes), 2),
        test_authoring_minutes=round(float(parsed.test_authoring_minutes), 2),
        local_testing_and_debugging_minutes=round(float(parsed.local_testing_and_debugging_minutes), 2),
        code_review_and_rework_minutes=round(float(parsed.code_review_and_rework_minutes), 2),
        total_manual_minutes=total_mins,
        assumptions=[str(a).strip() for a in parsed.assumptions if str(a).strip()][:6],
        rationale=str(parsed.rationale).strip(),
    )
    log_event(
        logger,
        logging.INFO,
        (
            f"Estimated manual effort for {run.jira_issue_key} ({run.run_id}): "
            f"{total_mins:.1f} min ({record.complexity_tier}, confidence={record.confidence}, "
            f"model={record.estimated_by_provider}/{record.estimated_by_model})."
        ),
        service="backend",
        jira_issue_key=run.jira_issue_key,
        execution_id=run.run_id,
        phase="metrics",
        agent="effort_estimator",
    )
    return record


def _safe_float(val: Any) -> float:
    try:
        return max(0.0, float(val or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _compute_wall_seconds(run_dict: dict[str, Any]) -> float:
    metrics = run_dict.get("metrics") or {}
    auto = _safe_float(metrics.get("automated_execution_seconds"))
    if auto > 0:
        return auto
    # Fall back to sum of recorded stage durations when automated_execution_seconds wasn't finalized
    stages = run_dict.get("stages") or []
    stage_sum = sum(_safe_float(s.get("duration_seconds")) for s in stages if isinstance(s, dict))
    if stage_sum > 0:
        return stage_sum
    created = run_dict.get("created_at")
    ended = run_dict.get("completed_at") or run_dict.get("updated_at")
    if created and ended:
        try:
            s_dt = datetime.fromisoformat(str(created))
            e_dt = datetime.fromisoformat(str(ended))
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=UTC)
            if e_dt.tzinfo is None:
                e_dt = e_dt.replace(tzinfo=UTC)
            return max(0.0, (e_dt - s_dt).total_seconds())
        except ValueError:
            return 0.0
    return 0.0


def compute_effort_comparison(run_obj: ExecutionRunRecord | dict[str, Any]) -> dict[str, Any]:
    """Deterministically compare LLM-estimated manual effort against measured Agentic SDLC metrics."""
    run = run_obj.model_dump(mode="json") if isinstance(run_obj, ExecutionRunRecord) else dict(run_obj or {})
    metrics = run.get("metrics") or {}
    est = run.get("manual_effort_estimate")
    human_app = run.get("human_approval") or {}
    stages = run.get("stages") or []

    def _stage_secs(*names: str) -> float:
        return sum(
            _safe_float(s.get("duration_seconds"))
            for s in stages
            if isinstance(s, dict) and str(s.get("stage") or "") in names
        )

    req_plan_secs = (
        _safe_float(metrics.get("requirement_analysis_seconds"))
        + _safe_float(metrics.get("plan_generation_seconds"))
    )
    impl_secs = (
        _safe_float(metrics.get("branch_creation_seconds"))
        + _safe_float(metrics.get("coding_agent_seconds"))
        + _safe_float(metrics.get("integration_seconds"))
    ) or _stage_secs("branch_creation", "coding_agent", "code_test_integration")
    test_secs = (
        _safe_float(metrics.get("test_case_agent_seconds"))
        + _safe_float(metrics.get("testing_seconds"))
        + _safe_float(metrics.get("correction_testing_seconds"))
        + _safe_float(metrics.get("validation_seconds"))
    ) or _stage_secs("test_case_agent", "testing_agent", "validation_agent")
    ci_secs = _safe_float(metrics.get("ci_execution_seconds")) + _safe_float(
        metrics.get("ci_remediation_total_seconds")
    )
    ai_rev_secs = _safe_float(metrics.get("ai_review_seconds")) or _stage_secs("review_agent")
    human_review_secs = max(
        _safe_float(metrics.get("human_active_review_seconds")),
        _safe_float(human_app.get("active_review_seconds")),
    )
    human_rework_secs = max(
        _safe_float(metrics.get("human_modification_seconds")),
        _safe_float(human_app.get("human_modification_seconds")),
    )
    human_wait_secs = max(
        _safe_float(metrics.get("human_approval_waiting_seconds")),
        _safe_float(human_app.get("waiting_seconds")),
    )

    automated_secs = _compute_wall_seconds(run)
    agentic_automated_min = round(automated_secs / 60.0, 2)
    agentic_ci_min = round(ci_secs / 60.0, 2)
    human_review_min = round(human_review_secs / 60.0, 2)
    human_rework_min = round(human_rework_secs / 60.0, 2)
    human_wait_min = round(human_wait_secs / 60.0, 2)
    human_active_total_min = round(human_review_min + human_rework_min, 2)
    agentic_active_total_min = round(agentic_automated_min + agentic_ci_min + human_active_total_min, 2)

    out: dict[str, Any] = {
        "run_id": str(run.get("run_id") or ""),
        "jira_issue_key": str(run.get("jira_issue_key") or "-"),
        "title": str((run.get("requirement") or {}).get("title") or "Untitled"),
        "status": str(run.get("status") or "unknown"),
        "repository": str((run.get("target_repo") or {}).get("local_path") or "-"),
        "testing_mode": str(run.get("testing_mode") or "basic").upper(),
        "correction_cycles": len(run.get("correction_history") or []),
        "total_tokens": metrics.get("total_tokens"),
        "provider_cost_usd": metrics.get("provider_cost_usd"),
        "final_score": metrics.get("final_score"),
        "has_estimate": isinstance(est, dict) and _safe_float(est.get("total_manual_minutes")) > 0,
        "agentic_req_plan_min": round(req_plan_secs / 60.0, 2),
        "agentic_impl_min": round(impl_secs / 60.0, 2),
        "agentic_test_min": round(test_secs / 60.0, 2),
        "agentic_review_rework_min": round((ai_rev_secs + human_review_secs + human_rework_secs) / 60.0, 2),
        "agentic_automated_min": agentic_automated_min,
        "agentic_ci_min": agentic_ci_min,
        "human_review_min": human_review_min,
        "human_rework_min": human_rework_min,
        "human_wait_min": human_wait_min,
        "human_active_total_min": human_active_total_min,
        "agentic_active_total_min": agentic_active_total_min,
    }

    if out["has_estimate"] and isinstance(est, dict):
        manual_total = _safe_float(est.get("total_manual_minutes"))
        manual_req_plan = _safe_float(est.get("requirement_analysis_minutes")) + _safe_float(
            est.get("design_and_planning_minutes")
        )
        manual_impl = _safe_float(est.get("implementation_minutes"))
        manual_test = _safe_float(est.get("test_authoring_minutes")) + _safe_float(
            est.get("local_testing_and_debugging_minutes")
        )
        manual_rev = _safe_float(est.get("code_review_and_rework_minutes"))

        net_saved_min = round(manual_total - agentic_active_total_min, 2)
        net_saved_pct = round((net_saved_min / manual_total) * 100.0, 1) if manual_total > 0 else None
        human_saved_min = round(manual_total - human_active_total_min, 2)
        human_saved_pct = round((human_saved_min / manual_total) * 100.0, 1) if manual_total > 0 else None
        speedup = round(manual_total / agentic_active_total_min, 2) if agentic_active_total_min > 0 else None

        out.update(
            {
                "complexity_tier": str(est.get("complexity_tier") or "Medium"),
                "confidence": str(est.get("confidence") or "medium"),
                "estimated_by": f"{est.get('estimated_by_provider') or '-'} / {est.get('estimated_by_model') or '-'}",
                "estimated_at": str(est.get("estimated_at") or ""),
                "manual_total_min": round(manual_total, 2),
                "manual_req_plan_min": round(manual_req_plan, 2),
                "manual_impl_min": round(manual_impl, 2),
                "manual_test_min": round(manual_test, 2),
                "manual_review_rework_min": round(manual_rev, 2),
                "net_time_saved_min": net_saved_min,
                "net_time_saved_pct": net_saved_pct,
                "human_effort_saved_min": human_saved_min,
                "human_effort_saved_pct": human_saved_pct,
                "speedup_factor": speedup,
                "assumptions": list(est.get("assumptions") or []),
                "rationale": str(est.get("rationale") or ""),
            }
        )
    return out
