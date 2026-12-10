"""Comprehensive verification suite for Post-Review Human Approval (HITL 2).

Covers all 16 required verification scenarios:
1. Approval controls appear after AI Review (Stage 6 & Stage 8).
2. Approval blocked before mandatory CI completion.
3. Approval blocked when mandatory quality gates fail.
4. Successful approval resumes execution (DEV validation + scoring -> COMPLETED).
5. Request Changes triggers bounded correction on same branch & returns to AWAITING_HUMAN_APPROVAL.
6. Reject requires reason, stops workflow, prevents delivery, preserves artifacts.
7. Approval survives Streamlit rerun.
8. Approval survives backend restart (fresh SQLite journal + orchestrator).
9. Duplicate approval is prevented.
10. New commits invalidate previous approval & archive audit history.
11. Stale CI evidence blocks approval.
12. Stage 6 and Stage 8 display the exact same persisted approval record.
13. Final DoD completion requires valid non-stale human approval.
14. Illustrative Quality demo data cannot enable actual approval.
15. Existing HITL 1 plan approval remains unaffected (verified alongside test_ui_approval.py).
16. Diagnostic skip mode without verified remote CI cannot bypass approval prerequisites.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import requests
from streamlit.testing.v1 import AppTest

from coding_agent.core.dashboard_registry import (
    compute_eight_stage_statuses,
    evaluate_dod_checklist,
)
from coding_agent.core.errors import GovernanceViolationError
from coding_agent.core.execution_journal import ExecutionJournal
from coding_agent.core.ui_status import evaluate_final_approval_prerequisites
from coding_agent.graph.execution_orchestrator import ExecutionOrchestrator
from coding_agent.integrations.target_git_service import TargetGitService
from coding_agent.schemas.execution import (
    AgentWorkOutput,
    DevValidationRecord,
    ExecutionRunStatus,
    ExecutionStartRequest,
    HumanPRReviewRequest,
    PRReviewRecord,
    TargetRepoConfig,
    compute_plan_digest,
    utc_now_iso,
)
from coding_agent.schemas.planning import (
    ApprovalState,
    DevelopmentTask,
    ExecutionMetrics,
    ImplementationPlan,
    PlanningResult,
    RequirementAnalysis,
    RequirementInput,
    TaskBreakdown,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_PATH = REPO_ROOT / "ui" / "app.py"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _create_temp_py_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "py_target"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo


def _approved_plan(jira_key: str = "CP-50") -> PlanningResult:
    return PlanningResult(
        requirement=RequirementInput(
            title=f"{jira_key}: Add multiply helper",
            description="Implement multiply(a, b) with tests.",
            acceptance_criteria=["multiply(3, 4) returns 12"],
            testing_criteria=["Unit test verifies multiply(3, 4) == 12"],
        ),
        analysis=RequirementAnalysis(
            summary="Add multiply helper",
            functional_requirements=["Add multiply(a, b) function"],
            non_functional_requirements=[],
            ambiguities=[],
            assumptions=[],
            clarification_questions=[],
        ),
        breakdown=TaskBreakdown(
            tasks=[
                DevelopmentTask(
                    task_id="T1",
                    title="Add multiply",
                    description="Add multiply to calc.py",
                    dependencies=[],
                )
            ]
        ),
        plan=ImplementationPlan(
            technical_approach="Add multiply to calc.py and unit test",
            architecture_changes=[],
            implementation_steps=["Update calc.py", "Add test_multiply.py"],
            testing_strategy=["Run pytest"],
            security_considerations=[],
            risks=[],
        ),
        execution_metrics=ExecutionMetrics(
            total_execution_seconds=1.0,
            requirement_analysis_seconds=0.3,
            task_breakdown_seconds=0.3,
            implementation_planning_seconds=0.4,
        ),
        thread_id=f"thread-{jira_key.lower()}",
        approval=ApprovalState(status="approved", reviewer="lead"),
    )


def _make_orchestrator(tmp_path: Path, *, repo: Path):
    db_path = tmp_path / "hitl2.sqlite3"
    journal = ExecutionJournal(db_path)
    git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "ws")
    coding_calls = {"n": 0}
    dev_calls = {"n": 0}

    def coding_runner(**kwargs) -> AgentWorkOutput:
        coding_calls["n"] += 1
        ws = Path(kwargs["workspace_path"])
        started = utc_now_iso()
        doc = '    """Multiply two integers."""\n' if coding_calls["n"] >= 2 else ""
        (ws / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n\n"
            f"def multiply(a: int, b: int) -> int:\n{doc}    return a * b\n",
            encoding="utf-8",
        )
        mod, cre, dele, diff, digest = git_svc.collect_worktree_changes(ws, kwargs["base_commit_sha"])
        return AgentWorkOutput(
            agent_name="coding_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=started,
            completed_at=utc_now_iso(),
            duration_seconds=0.05,
            modified_files=mod,
            created_files=cre,
            deleted_files=dele,
            unified_diff=diff,
            artifact_digest=digest,
            decisions=[f"Implemented multiply (pass {coding_calls['n']})"],
            requirement_mapping={"AC1": ["calc.py"]},
            provider="sim",
            model="sim-coder",
        )

    def testcase_runner(**kwargs) -> AgentWorkOutput:
        ws = Path(kwargs["workspace_path"])
        started = utc_now_iso()
        (ws / "test_multiply.py").write_text(
            "from calc import multiply\n\n\ndef test_multiply():\n    assert multiply(3, 4) == 12\n",
            encoding="utf-8",
        )
        mod, cre, dele, diff, digest = git_svc.collect_worktree_changes(ws, kwargs["base_commit_sha"])
        return AgentWorkOutput(
            agent_name="test_case_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=started,
            completed_at=utc_now_iso(),
            duration_seconds=0.05,
            modified_files=mod,
            created_files=cre,
            deleted_files=dele,
            unified_diff=diff,
            artifact_digest=digest,
            decisions=["Added multiply unit test"],
            requirement_mapping={"AC1": ["test_multiply.py"]},
            test_framework="pytest",
            provider="sim",
            model="sim-tester",
        )

    def review_runner(**kwargs) -> PRReviewRecord:
        return PRReviewRecord(
            review_id=f"rev-{kwargs['head_commit_sha'][:8]}",
            reviewed_commit_sha=kwargs["head_commit_sha"],
            verdict="approve",
            summary="Reviewed implementation and tests.",
            findings=[],
            confirmed_count=0,
            unverified_count=0,
            agreement_ratio=1.0,
            duration_seconds=0.05,
        )

    def dev_runner(**kwargs) -> DevValidationRecord:
        dev_calls["n"] += 1
        return DevValidationRecord(
            executed=True,
            passed=True,
            approved_commit_sha=kwargs["approved_commit_sha"],
            environment_type="isolated_local_dev",
            build_succeeded=True,
            smoke_tests_passed=True,
            cleanup_completed=True,
            summary="Isolated DEV validation passed.",
        )

    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_svc,
        coding_runner=coding_runner,
        testcase_runner=testcase_runner,
        review_runner=review_runner,
        dev_validation_runner=dev_runner,
    )
    return db_path, journal, git_svc, orch, coding_calls, dev_calls


def test_hitl2_pause_prerequisites_restart_persistence_approve_and_duplicate_block(tmp_path: Path):
    repo = _create_temp_py_repo(tmp_path)
    db_path, _journal, git_svc, orch, _coding_calls, dev_calls = _make_orchestrator(tmp_path, repo=repo)
    plan = _approved_plan("CP-51")

    run, created = orch.start_execution(
        ExecutionStartRequest(
            planning_result=plan,
            plan_digest=compute_plan_digest(plan.requirement, plan.plan, plan.breakdown),
            jira_issue_key="CP-51",
            target_repo=TargetRepoConfig(local_path=str(repo), test_runner="pytest"),
            async_execution=False,
        )
    )
    assert created is True
    # 1. Pauses automatically at AWAITING_HUMAN_APPROVAL after AI Review, pre-computing Quality score
    assert run.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL
    assert run.human_approval is not None
    assert run.human_approval.decision == "pending"
    assert run.human_approval.approval_id.startswith("hap-")
    assert run.human_approval.bound_commit_sha == run.current_commit_sha
    assert run.human_approval.bound_artifact_digest == run.integration_result.artifact_digest
    assert run.human_approval.bound_plan_digest == run.plan_digest
    assert run.human_approval.bound_review_digest != ""
    assert run.metrics.final_score is not None
    assert dev_calls["n"] == 0  # Final delivery / DEV validation CANNOT bypass approval!

    # Review stage MUST remain Awaiting Approval until human decides
    statuses = compute_eight_stage_statuses(planning_result=plan.model_dump(mode="json"), execution_run=run.model_dump(mode="json"))
    assert statuses["review"] == "Awaiting Approval"
    assert statuses["dod"] == "Awaiting Approval"

    # 2. Approval blocked before mandatory CI completion or when CI is stale
    no_ci_run = run.model_copy(update={"ci_record": run.ci_record.model_copy(update={"mandatory_passed": False, "status": "pending"})})
    ok_ci, reasons_ci = evaluate_final_approval_prerequisites(no_ci_run)
    assert ok_ci is False and any("Mandatory CI" in r for r in reasons_ci)

    stale_ci_run = run.model_copy(update={"ci_record": run.ci_record.model_copy(update={"stale": True})})
    ok_stale_ci, _ = evaluate_final_approval_prerequisites(stale_ci_run)
    assert ok_stale_ci is False

    # 3. Approval blocked when mandatory quality gates fail
    bad_val_run = run.model_copy(
        update={"validation_evidence": run.validation_evidence.model_copy(update={"mandatory_gates_passed": False, "passed": False})}
    )
    ok_val, reasons_val = evaluate_final_approval_prerequisites(bad_val_run)
    assert ok_val is False and any("validation" in r.lower() for r in reasons_val)

    # 16. Diagnostic skip mode without verified remote GitHub CI CANNOT bypass approval prerequisites
    diag_skip_run = run.model_copy(
        update={
            "skip_testing_and_validation": True,
            "validation_evidence": None,
            "ci_record": run.ci_record.model_copy(update={"mode": "local_independent_policy", "mandatory_passed": True}),
        }
    )
    ok_diag, _ = evaluate_final_approval_prerequisites(diag_skip_run)
    assert ok_diag is False

    # 8. Simulate backend restart (fresh SQLite journal & orchestrator!)
    restarted_journal = ExecutionJournal(db_path)
    restarted_orch = ExecutionOrchestrator(
        journal=restarted_journal,
        git_service=git_svc,
        dev_validation_runner=orch.dev_validation_runner,
    )
    reloaded = restarted_journal.get_run(run.run_id)
    assert reloaded is not None and reloaded.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL

    # 4. Approve resumes the exact execution -> DEV validation + Scoring -> COMPLETED
    completed = restarted_orch.submit_human_pr_review(
        run.run_id,
        HumanPRReviewRequest(
            decision="approve",
            head_commit_sha=run.current_commit_sha,
            expected_artifact_digest=run.integration_result.artifact_digest,
            reviewer="praveen",
            reviewer_identity_type="self_reported",
            acknowledged_review=True,
            comments="Verified diff and tests.",
            active_review_seconds=90.0,
            accepted_ai_findings=1,
        ),
    )
    assert completed.status == ExecutionRunStatus.COMPLETED
    assert dev_calls["n"] == 1
    assert completed.human_approval.decision == "approve"
    assert completed.human_approval.signature != ""
    assert completed.metrics.first_pass_human_accepted is True
    assert completed.metrics.final_human_accepted is True
    assert completed.metrics.human_active_review_seconds == 90.0

    # 13. DoD completion requires valid non-stale approval; stale approval fails DoD
    dod_ok = evaluate_dod_checklist(
        planning_result=plan.model_dump(mode="json"),
        execution_run=completed.model_dump(mode="json"),
    )
    assert dod_ok["workflow_complete"] is True
    stale_app_run = completed.model_copy(
        update={"human_approval": completed.human_approval.model_copy(update={"stale": True})}
    )
    dod_stale = evaluate_dod_checklist(
        planning_result=plan.model_dump(mode="json"),
        execution_run=stale_app_run.model_dump(mode="json"),
    )
    assert dod_stale["workflow_complete"] is False

    # 9. Duplicate approval submission is rejected!
    with pytest.raises(GovernanceViolationError):
        restarted_orch.submit_human_pr_review(
            run.run_id,
            HumanPRReviewRequest(
                decision="approve",
                head_commit_sha=completed.current_commit_sha,
                reviewer="praveen",
            ),
        )


def test_hitl2_request_changes_invalidates_prior_approval_and_reject_stops_workflow(tmp_path: Path):
    repo = _create_temp_py_repo(tmp_path)
    _db_path, _journal, _git_svc, orch, coding_calls, dev_calls = _make_orchestrator(tmp_path, repo=repo)
    plan = _approved_plan("CP-52")

    run, _ = orch.start_execution(
        ExecutionStartRequest(
            planning_result=plan,
            plan_digest=compute_plan_digest(plan.requirement, plan.plan, plan.breakdown),
            jira_issue_key="CP-52",
            target_repo=TargetRepoConfig(local_path=str(repo), test_runner="pytest"),
            async_execution=False,
        )
    )
    commit1 = run.current_commit_sha
    assert run.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL

    # Request Changes requires comments
    with pytest.raises(GovernanceViolationError, match="requires reviewer comments"):
        orch.submit_human_pr_review(
            run.run_id,
            HumanPRReviewRequest(decision="request_changes", head_commit_sha=commit1, reviewer="praveen", comments=""),
        )

    # 5 & 10. Request Changes triggers correction on SAME branch, creates new commit, invalidates old approval, returns to AWAITING_HUMAN_APPROVAL
    updated = orch.submit_human_pr_review(
        run.run_id,
        HumanPRReviewRequest(
            decision="request_changes",
            head_commit_sha=commit1,
            reviewer="praveen",
            comments="Please add a docstring to multiply in calc.py",
            trigger_correction=True,
        ),
    )
    assert coding_calls["n"] == 2
    assert updated.current_commit_sha != commit1
    assert len(updated.commits) == 2
    assert updated.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL
    assert updated.human_approval.decision == "pending"
    assert updated.human_approval.bound_commit_sha == updated.current_commit_sha
    assert len(updated.human_approval_history) >= 1
    assert updated.metrics.human_requested_changes_count == 1
    assert updated.metrics.human_correction_cycles == 1

    # Submitting approval for OLD commit1 MUST be rejected as stale!
    with pytest.raises(GovernanceViolationError, match="Stale approval rejected"):
        orch.submit_human_pr_review(
            run.run_id,
            HumanPRReviewRequest(decision="approve", head_commit_sha=commit1, reviewer="praveen"),
        )

    # 6. Reject requires a rejection reason, stops workflow, prevents DEV delivery, preserves artifacts
    with pytest.raises(GovernanceViolationError, match="requires reviewer comments"):
        orch.submit_human_pr_review(
            run.run_id,
            HumanPRReviewRequest(decision="reject", head_commit_sha=updated.current_commit_sha, reviewer="praveen", comments=""),
        )

    rejected = orch.submit_human_pr_review(
        run.run_id,
        HumanPRReviewRequest(
            decision="reject",
            head_commit_sha=updated.current_commit_sha,
            reviewer="praveen",
            comments="Scope does not satisfy security policy.",
        ),
    )
    assert rejected.status == ExecutionRunStatus.REJECTED
    assert dev_calls["n"] == 0
    assert rejected.human_approval.decision == "reject"
    assert "Scope does not satisfy security policy." in rejected.metrics.human_rejection_reasons
    assert rejected.integration_result is not None  # Artifacts preserved


def test_streamlit_stage6_and_stage8_sync_rerun_and_illustrative_data_cannot_unlock_approval(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("No GET expected"))
    monkeypatch.setattr(requests, "post", lambda *a, **kw: pytest.fail("No POST expected"))

    base_run = {
        "run_id": "exec-hitl2-ui",
        "jira_issue_key": "CP-55",
        "status": "awaiting_human_approval",
        "current_commit_sha": "deadbeef123456",
        "target_repo": {"local_path": "repos/petclinic-python"},
        "branch_workspace": {"feature_branch": "feature/CP-55", "base_commit_sha": "base1111"},
        "integration_result": {"succeeded": True, "integrated_files": ["calc.py"], "artifact_digest": "art-digest-1", "unified_diff": "+x=1"},
        "testing_evidence": {"execution_status": "passed", "evidence_verified": True, "total_tests": 2, "passed_tests": 2, "failed_tests": 0},
        "validation_evidence": {"status": "passed", "passed": True, "mandatory_gates_passed": True, "gates": [], "requirement_traceability": {"AC1": ["calc.py"]}},
        "ci_record": {"status": "pending", "mandatory_passed": False, "commit_sha": "deadbeef123456"},
        "latest_review": {"review_id": "rev-55", "reviewed_commit_sha": "deadbeef123456", "verdict": "approve", "summary": "Looks good.", "findings": [], "stale": False},
        "human_approval": {
            "approval_id": "hap-sync-999",
            "decision": "pending",
            "bound_commit_sha": "deadbeef123456",
            "bound_artifact_digest": "art-digest-1",
            "stale": False,
        },
        "metrics": {"final_score": 90.0},
        "stages": [],
        "events": [],
    }

    at = AppTest.from_file(APP_PATH, default_timeout=30)
    at.session_state["active_execution_run"] = base_run
    # 14. Even with Illustrative Demo Mode turned ON in Quality, approval MUST stay disabled because CI is pending!
    at.session_state["quality_data_view"] = "Illustrative Demo Data (Spring PetClinic · CP-3)"
    at.session_state["active_stage"] = "review"
    at.session_state["stage_user_selected"] = True
    at.run(timeout=30)
    assert not at.exception

    # 1. Stage 6 shows approval controls and disables GO button while CI is pending
    approve_s6 = at.button(key="s6_hitl2_app_exec-hitl2-ui")
    assert approve_s6.label == "GO — Approve Implementation"
    assert approve_s6.disabled is True
    assert any("hap-sync-999" in str(m.value) for m in at.markdown)

    # 12. Switch to Stage 8 (DoD Criteria) -> displays EXACT SAME approval_id and disabled button!
    at.button(key="nav_stage_dod").click().run(timeout=30)
    assert not at.exception
    approve_s8 = at.button(key="s8_hitl2_app_exec-hitl2-ui")
    assert approve_s8.label == "GO — Approve Implementation"
    assert approve_s8.disabled is True
    assert any("hap-sync-999" in str(m.value) for m in at.markdown)

    # 7. Approval survives Streamlit rerun (simulate persisted approved record)
    approved_run = dict(base_run)
    approved_run["status"] = "completed"
    approved_run["ci_record"] = {"status": "passed", "mandatory_passed": True, "commit_sha": "deadbeef123456"}
    approved_run["human_approval"] = {
        "approval_id": "hap-sync-999",
        "decision": "approve",
        "bound_commit_sha": "deadbeef123456",
        "bound_artifact_digest": "art-digest-1",
        "reviewer": "praveen",
        "reviewer_identity_type": "self_reported",
        "decided_at": "2026-12-06T12:00:00+00:00",
        "signature": "abcdef1234567890abcdef1234567890",
        "stale": False,
    }
    at.session_state["active_execution_run"] = approved_run
    at.run(timeout=30)
    assert not at.exception
    assert any("Implementation approved by" in s.value for s in at.success)
    # Switch back to Stage 6 -> identical approved state without double approval!
    at.button(key="nav_stage_review").click().run(timeout=30)
    assert not at.exception
    assert any("Implementation approved by" in s.value for s in at.success)
    assert "s6_hitl2_app_exec-hitl2-ui" not in [b.key for b in at.button]
