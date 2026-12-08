"""Tests for the centralized eight-stage SDLC dashboard registry, DoD evaluator, and Streamlit UI."""

from __future__ import annotations

from pathlib import Path

import pytest
import requests
from streamlit.testing.v1 import AppTest

from coding_agent.core.dashboard_registry import (
    EIGHT_STAGE_REGISTRY,
    STAGE_BY_ID,
    VALID_STAGE_STATUSES,
    compute_eight_stage_statuses,
    compute_overall_dashboard_progress,
    evaluate_dod_checklist,
)

APP_PATH = Path(__file__).resolve().parents[1] / "ui" / "app.py"


def _sample_planning_result(approval_status: str = "approved") -> dict:
    return {
        "requirement": {
            "title": "CP-2: Add Pet Breed and Weight",
            "description": "Allow optional breed and weight fields on Pet.",
            "acceptance_criteria": ["Breed persists", "Weight validates non-negative"],
            "testing_criteria": ["TC-PET-01: PetValidator accepts null weight"],
        },
        "jira_ticket": {
            "key": "CP-2",
            "url": "https://example.atlassian.net/browse/CP-2",
            "created": False,
        },
        "repository_context": {
            "status": "ready",
            "summary": "Spring PetClinic KB loaded.",
            "total_files_indexed": 115,
            "source_files_indexed": 50,
            "test_files_indexed": 20,
            "test_methods_indexed": 86,
            "cache_hit": True,
            "baseline_commit": "238df0e0fd1234",
            "relevant_source_files": ["src/main/java/org/springframework/samples/petclinic/owner/Pet.java"],
            "relevant_test_files": ["src/test/java/org/springframework/samples/petclinic/owner/PetValidatorTests.java"],
        },
        "analysis": {
            "summary": "Add breed and weight fields.",
            "functional_requirements": ["Persist breed and weight"],
            "non_functional_requirements": ["Maintain backward compatibility"],
            "ambiguities": [],
            "assumptions": ["Existing rows remain valid"],
            "clarification_questions": [],
            "testing_requirements": ["Unit tests for PetValidator"],
            "testing_gaps": [],
        },
        "breakdown": {
            "tasks": [
                {
                    "task_id": "T1",
                    "title": "Update Pet entity",
                    "description": "Add breed and weight properties.",
                    "dependencies": [],
                }
            ]
        },
        "plan": {
            "technical_approach": "Extend Pet entity and PetValidator.",
            "architecture_changes": ["Update Pet.java"],
            "implementation_steps": ["Add fields", "Update validator"],
            "testing_strategy": ["Add unit tests"],
            "security_considerations": ["Validate numeric bounds"],
            "risks": ["Null handling for legacy records"],
        },
        "execution_metrics": {
            "total_execution_seconds": 3.5,
            "requirement_analysis_seconds": 1.0,
            "repository_context_seconds": 0.4,
            "task_breakdown_seconds": 1.0,
            "implementation_planning_seconds": 1.1,
        },
        "thread_id": "thread-eight-stage-1",
        "approval": {
            "status": approval_status,
            "reviewer": "praveen",
            "feedback": "Approved for execution.",
            "requested_at": "2026-12-06T08:00:00+00:00",
            "decided_at": "2026-12-06T08:01:00+00:00",
            "revision_count": 0,
        },
    }


def _sample_execution_run(*, skip_local: bool = False) -> dict:
    return {
        "run_id": "exec-8stage-001",
        "jira_issue_key": "CP-2",
        "status": "completed",
        "skip_testing_and_validation": skip_local,
        "current_commit_sha": "abc1234567890",
        "target_repo": {"local_path": "repos/petclinic-python", "base_branch": "main"},
        "branch_workspace": {
            "feature_branch": "feature/CP-2",
            "base_branch": "main",
            "base_commit_sha": "base00001111",
            "feature_worktree_path": "workspace/exec-8stage-001/feature",
        },
        "coding_output": {
            "provider": "gemini",
            "model": "gemini-3.5-flash-lite",
            "modified_files": ["petclinic/models.py"],
            "created_files": [],
            "deleted_files": [],
            "decisions": ["Added optional breed and weight fields"],
        },
        "testcase_output": {
            "test_framework": "pytest",
            "created_files": ["tests/test_pet_fields.py"],
            "modified_files": [],
            "decisions": ["Added null-weight validation tests"],
        },
        "integration_result": {
            "succeeded": True,
            "integrated_files": ["petclinic/models.py", "tests/test_pet_fields.py"],
            "unified_diff": "diff --git a/petclinic/models.py b/petclinic/models.py\n--- a/petclinic/models.py\n+++ b/petclinic/models.py\n@@ -1,2 +1,3 @@\n class Pet:\n-    pass\n+    breed: str | None = None\n",
            "artifact_digest": "digest-abc123",
        },
        "testing_evidence": {
            "execution_status": "passed",
            "exit_code": 0,
            "build_succeeded": True,
            "adapter": "pytest",
            "test_command": "python -m pytest -q",
            "runtime_info": "Python 3.12",
            "total_tests": 4,
            "passed_tests": 4,
            "failed_tests": 0,
            "skipped_tests": 0,
            "duration_seconds": 1.2,
            "failure_classification": "none",
            "evidence_verified": True,
            "generated_test_files": ["tests/test_pet_fields.py"],
        },
        "validation_evidence": {
            "status": "passed",
            "passed": True,
            "mandatory_gates_passed": True,
            "artifact_verified": True,
            "functional_acceptance_verified": True,
            "gates": [
                {"gate_name": "testing_evidence_verified", "mandatory": True, "passed": True, "details": "4 tests"},
                {"gate_name": "secret_scanning", "mandatory": True, "passed": True, "details": "0 secrets"},
            ],
            "security_findings": [],
            "secret_findings": [],
            "static_findings": [],
            "dependency_findings": [],
            "requirement_traceability": {"AC1": ["petclinic/models.py", "tests/test_pet_fields.py"]},
        },
        "latest_review": {
            "verdict": "approve",
            "reviewed_commit_sha": "abc1234567890",
            "stale": False,
            "published_to_pr": False,
            "summary": "Clean implementation with tests.",
            "findings": [],
            "confirmed_count": 0,
            "unverified_count": 0,
            "agreement_ratio": 1.0,
            "duration_seconds": 1.5,
        },
        "human_approval": {
            "decision": "approve",
            "bound_commit_sha": "abc1234567890",
            "reviewer": "praveen",
            "decided_at": "2026-12-06T08:10:00+00:00",
            "comments": "Verified locally.",
        },
        "commits": [
            {
                "attempt": 1,
                "commit_sha": "abc1234567890",
                "branch_name": "feature/CP-2",
                "changed_files": ["petclinic/models.py", "tests/test_pet_fields.py"],
                "commit_message": "CP-2: add breed and weight fields",
            }
        ],
        "pull_request": {},
        "ci_record": {"status": "passed", "mandatory_passed": True, "passed_checks": 1, "total_checks": 1, "commit_sha": "abc1234567890"},
        "stages": [
            {"stage": "git_branch_creation", "label": "5. Git Feature Branch Creation", "status": "completed", "attempt": 1, "duration_seconds": 0.2},
            {"stage": "coding_agent", "label": "6. Coding Agent", "status": "completed", "attempt": 1, "duration_seconds": 4.2, "provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"stage": "test_case_agent", "label": "7. Test Case Agent", "status": "completed", "attempt": 1, "duration_seconds": 3.8},
            {"stage": "code_test_integration", "label": "8. Code & Test Integration", "status": "completed", "attempt": 1, "duration_seconds": 0.1},
            {"stage": "testing_agent", "label": "9. Testing Agent", "status": "skipped" if skip_local else "completed", "attempt": 1, "duration_seconds": 1.2},
            {"stage": "validation_agent", "label": "10. Validation Agent", "status": "skipped" if skip_local else "completed", "attempt": 1, "duration_seconds": 0.05},
            {"stage": "review_agent", "label": "15. Review Agent", "status": "completed", "attempt": 1, "duration_seconds": 1.5},
        ],
        "metrics": {
            "first_pass_score": 92.0,
            "final_score": 92.0,
            "automated_execution_seconds": 12.4,
            "total_tokens": 1800,
            "commit_count": 1,
            "correction_cycles": 0,
            "scoring_report": {"benchmark_eligible": not skip_local, "overall_weighted_score": 92.0},
        },
        "events": [
            {"timestamp": "2026-12-06T08:05:00+00:00", "stage": "coding_agent", "level": "info", "message": "Coding completed."}
        ],
    }


def test_eight_stage_registry_structure_and_exact_subtabs():
    assert [spec.title for spec in EIGHT_STAGE_REGISTRY] == [
        "Start",
        "Requirement",
        "Plan",
        "Implementation",
        "Testing",
        "Review",
        "Quality",
        "DoD Criteria",
    ]
    assert STAGE_BY_ID["start"].sub_tabs == (
        "Project Setup",
        "Repository Knowledge Base",
        "MCP Connections",
        "LLM Configuration",
    )
    assert STAGE_BY_ID["requirement"].sub_tabs == (
        "Jira Ticket",
        "Requirement Analysis",
        "Acceptance Criteria",
        "Testing Criteria",
    )
    assert STAGE_BY_ID["plan"].sub_tabs == (
        "Task Breakdown",
        "Implementation Plan",
        "Repository-Aware Validation",
        "Human Approval",
    )
    assert STAGE_BY_ID["implementation"].sub_tabs == (
        "Repository Context",
        "Code Generation",
        "Modified Files",
        "Git Diff",
        "Execution Metrics",
    )
    assert STAGE_BY_ID["testing"].sub_tabs == (
        "Test Cases",
        "Test Execution",
        "Regression Testing",
        "Coverage",
        "Execution Logs",
    )
    assert STAGE_BY_ID["review"].sub_tabs == (
        "Deterministic Tool Review",
        "Risk Classification",
        "Independent LLM Reviews",
        "Ensemble Fusion",
        "Adversarial Verification",
        "Consolidated Findings",
        "Review Metrics",
        "Human Approval",
    )
    assert STAGE_BY_ID["quality"].sub_tabs == (
        "Quality Score",
        "Quality Gates",
        "Software Engineering Benchmarks",
        "Productivity Metrics",
        "Cost Analysis",
    )
    assert STAGE_BY_ID["dod"].sub_tabs == (
        "Definition of Done Checklist",
        "Final Human Approval",
        "GitHub Delivery",
        "Consolidated Report",
    )


def test_truthful_status_derivation_and_dod_completion_rules():
    # Cold start has zero completed stages
    cold = compute_eight_stage_statuses()
    assert all(v in VALID_STAGE_STATUSES for v in cold.values())
    pct, done, total = compute_overall_dashboard_progress(cold)
    assert total == 8 and done == 0 and pct == 0.0

    # Complete verified run satisfies all 8 stages and DoD
    plan_res = _sample_planning_result("approved")
    full_run = _sample_execution_run(skip_local=False)
    full_statuses = compute_eight_stage_statuses(planning_result=plan_res, execution_run=full_run)
    assert all(full_statuses[spec.stage_id] == "Completed" for spec in EIGHT_STAGE_REGISTRY)
    dod_full = evaluate_dod_checklist(planning_result=plan_res, execution_run=full_run)
    assert dod_full["workflow_complete"] is True
    assert len(dod_full["pre_delivery"]) >= 7
    assert len(dod_full["post_delivery"]) >= 3

    # Diagnostic run with skipped local testing/validation MUST be Degraded and NOT workflow_complete
    diag_run = _sample_execution_run(skip_local=True)
    diag_statuses = compute_eight_stage_statuses(planning_result=plan_res, execution_run=diag_run)
    assert diag_statuses["testing"] == "Degraded"
    assert diag_statuses["quality"] == "Degraded"
    assert diag_statuses["dod"] == "Degraded"
    dod_diag = evaluate_dod_checklist(planning_result=plan_res, execution_run=diag_run)
    assert dod_diag["workflow_complete"] is False


def test_switching_all_eight_stages_preserves_state_without_backend_calls(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("Unexpected GET on stage switch"))
    monkeypatch.setattr(requests, "post", lambda *a, **kw: pytest.fail("Unexpected POST on stage switch"))

    plan_res = _sample_planning_result("approved")
    exec_run = _sample_execution_run(skip_local=False)

    at = AppTest.from_file(APP_PATH, default_timeout=30).run(timeout=30)
    assert not at.exception
    at.session_state["planning_result"] = plan_res
    at.session_state["active_execution_run"] = exec_run
    at.session_state["execution_history"] = [{"requirement": "CP-2: Add Pet Breed and Weight"}]
    at.run(timeout=30)
    assert not at.exception

    # Verify all 8 horizontal navigation buttons exist and clicking each preserves state cleanly
    for spec in EIGHT_STAGE_REGISTRY:
        at.button(key=f"nav_stage_{spec.stage_id}").click().run(timeout=30)
        assert not at.exception, f"Exception on stage {spec.stage_id}: {at.exception}"
        assert at.session_state["active_stage"] == spec.stage_id
        assert at.session_state["planning_result"]["thread_id"] == "thread-eight-stage-1"
        assert at.session_state["active_execution_run"]["run_id"] == "exec-8stage-001"
        assert len(at.session_state["execution_history"]) == 1


def test_independent_stage_workbench_mode_runs_mock_stage_inside_app():
    at = AppTest.from_file(APP_PATH, default_timeout=30)
    at.session_state["dashboard_execution_mode"] = "Independent Stage Development Workbench"
    at.run(timeout=30)
    assert not at.exception

    at.button(key="wb_execute_btn").click().run(timeout=30)
    assert not at.exception
    assert at.session_state["workbench_result"] is not None
    assert at.session_state["workbench_result"]["data"]["execution_mode"] == "mock"
    assert any("Mock Mode Result" in w.value for w in at.warning)


def test_quality_charts_builders_and_live_vs_illustrative_separation():
    from coding_agent.core.quality_charts import (
        ILLUSTRATIVE_BULLET_THRESHOLDS,
        ILLUSTRATIVE_DEFECT_FINDINGS,
        ILLUSTRATIVE_EFFORT_HOURS,
        ILLUSTRATIVE_RADAR_SCORES,
        build_bullet_threshold_option,
        build_defect_donut_option,
        build_effort_stacked_bar_option,
        build_grouped_benchmark_bar_option,
        build_iteration_trend_line_option,
        build_radar_chart_option,
        build_reav_heatmap_option,
        build_reav_waterfall_option,
        extract_live_bullet_thresholds,
        extract_live_kpis,
    )

    # 1. Live extractors never fabricate unmeasured precision or effort savings
    live_kpis = {item["label"]: item["value"] for item in extract_live_kpis(_sample_execution_run())}
    assert live_kpis["Test pass rate"] == "100%"
    assert live_kpis["Critical defects"] == "0"
    assert live_kpis["Review precision"] == "Unavailable"
    assert live_kpis["Human effort saved"] == "Unavailable"
    assert len(extract_live_bullet_thresholds(_sample_execution_run())) >= 2

    # 2. All 8 ECharts specs validate cleanly
    radar = build_radar_chart_option(ILLUSTRATIVE_RADAR_SCORES, ["Manual SDLC", "Proposed AI SDLC"])
    assert len(radar["series"][0]["data"]) == 2
    assert len(radar["radar"]["indicator"]) == 6

    grouped = build_grouped_benchmark_bar_option()
    assert len(grouped["series"]) == 2
    assert [s["name"] for s in grouped["series"]] == ["Basic AI", "Proposed AI"]
    assert grouped["xAxis"]["data"] == ["Coverage", "Precision", "Recall", "F1-score", "Acceptance"]

    bullets = build_bullet_threshold_option(ILLUSTRATIVE_BULLET_THRESHOLDS)
    assert len(bullets["yAxis"]["data"]) == 6

    donut, counts = build_defect_donut_option(ILLUSTRATIVE_DEFECT_FINDINGS)
    assert counts == {"Critical": 0, "High": 4, "Medium": 8, "Low": 12}
    assert donut["series"][0]["type"] == "pie"

    heatmap = build_reav_heatmap_option()
    assert len(heatmap["series"][0]["data"]) == 24  # 6 dimensions x 4 reviewers

    trend = build_iteration_trend_line_option()
    assert len(trend["series"]) == 3
    assert trend["xAxis"]["data"] == ["Initial", "Review 1", "Rework 1", "Review 2", "Final"]

    effort = build_effort_stacked_bar_option()
    assert len(effort["series"]) == 6  # 6 SDLC activities
    assert sum(ILLUSTRATIVE_EFFORT_HOURS["Manual SDLC"]) == 28.0
    assert sum(ILLUSTRATIVE_EFFORT_HOURS["Proposed AI SDLC"]) == 13.5

    waterfall = build_reav_waterfall_option()
    assert waterfall["xAxis"]["data"][0] == "Raw findings"
    assert waterfall["xAxis"]["data"][-1] == "Confirmed findings"


def test_quality_stage_renders_both_measured_and_illustrative_demo_modes():
    at = AppTest.from_file(APP_PATH, default_timeout=30)
    at.session_state["planning_result"] = _sample_planning_result("approved")
    at.session_state["active_execution_run"] = _sample_execution_run()
    at.session_state["active_stage"] = "quality"
    at.session_state["stage_user_selected"] = True
    at.run(timeout=30)
    assert not at.exception
    # Default mode is Measured Execution Evidence (no illustrative warning)
    assert not any("Illustrative Demo Data" in w.value for w in at.warning)

    # Switch to Illustrative Demo Data (Spring PetClinic · CP-3) -> renders all 9 visualizations cleanly
    at.session_state["quality_data_view"] = "Illustrative Demo Data (Spring PetClinic · CP-3)"
    at.run(timeout=30)
    assert not at.exception
    assert any("Illustrative Demo Data" in w.value for w in at.warning)
    metric_labels = [m.label for m in at.metric]
    assert "Overall quality" in metric_labels
    assert "Human effort saved" in metric_labels
    assert "Confirmed findings" in metric_labels
    assert "Illustrative reduction" in metric_labels


def test_branch_creation_block_sets_implementation_blocked_and_offers_one_click_recovery():
    plan_res = _sample_planning_result("approved")
    plan_res["repository_context"]["documented_build_commands"] = [
        {"command": "./mvnw test", "evidence": {"path": "README.md", "line_start": 28}}
    ]
    blocked_run = {
        "run_id": "exec-04efadc19",
        "jira_issue_key": "CP-2",
        "status": "blocked",
        "skip_testing_and_validation": True,
        "failure_reason": "Branch 'feature/CP-2' belongs to another active execution 'exec-dd5ea6018618'. Resume that execution instead of starting a conflicting run.",
        "stages": [
            {"stage": "branch_creation", "label": "5. Git Feature Branch Creation", "status": "blocked", "attempt": 1},
            {"stage": "coding_agent", "label": "6. Coding Agent", "status": "pending", "attempt": 0},
            {"stage": "testing_agent", "label": "9. Testing Agent", "status": "pending", "attempt": 0},
            {"stage": "validation_agent", "label": "10. Validation Agent", "status": "pending", "attempt": 0},
            {"stage": "review_agent", "label": "15. Review Agent", "status": "pending", "attempt": 0},
        ],
        "target_repo": {"local_path": "repos/spring-petclinic"},
    }
    statuses = compute_eight_stage_statuses(planning_result=plan_res, execution_run=blocked_run)
    assert statuses["implementation"] == "Blocked"
    assert statuses["testing"] == "Not Started"
    assert statuses["review"] == "Not Started"
    assert statuses["quality"] == "Not Started"
    assert statuses["dod"] == "Blocked"

    at = AppTest.from_file(APP_PATH, default_timeout=30)
    at.session_state["planning_result"] = plan_res
    at.session_state["active_execution_run"] = blocked_run
    at.session_state["active_stage"] = "implementation"
    at.session_state["stage_user_selected"] = True
    at.run(timeout=30)
    assert not at.exception
    btn_keys = [b.key for b in at.button]
    assert "resume_owner_exec-dd5ea6018618" in btn_keys
    assert "cancel_owner_exec-dd5ea6018618" in btn_keys
    # Verify documented command dicts render cleanly without raw Python dict repr
    all_md = "\n".join(str(m.value) for m in at.markdown)
    assert "`./mvnw test`" in all_md
    assert "{'command':" not in all_md


