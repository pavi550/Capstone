from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from coding_agent.config import REPO_ROOT, settings
from coding_agent.core.errors import GovernanceViolationError, WorkspaceIsolationError
from coding_agent.core.execution_journal import ExecutionJournal
from coding_agent.core.logging_config import configure_logging, flush_all_logs, shutdown_logging
from coding_agent.graph.execution_orchestrator import ExecutionOrchestrator
from coding_agent.integrations.target_git_service import TargetGitService
from coding_agent.main import app
from coding_agent.schemas.execution import (
    AgentWorkOutput,
    ExecutionCancelAndRestartRequest,
    ExecutionResumeRequest,
    ExecutionRunStatus,
    ExecutionStageName,
    ExecutionStageStatus,
    ExecutionStartRequest,
    HumanPRReviewRequest,
    PRReviewRecord,
    TargetRepoConfig,
    TestingEvidenceRecord,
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


def _init_petclinic_git_repo(tmp_path: Path, name: str = "petclinic_repo") -> Path:
    repo_dir = tmp_path / name
    shutil.copytree(
        REPO_ROOT / "repos" / "petclinic-python",
        repo_dir,
        ignore=shutil.ignore_patterns(".pytest_cache", "__pycache__", ".git", ".sdlc_artifacts"),
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial baseline"], cwd=str(repo_dir), check=True, capture_output=True)
    return repo_dir


def _sample_planning(jira_key: str = "CP-2", approved: bool = True) -> PlanningResult:
    req = RequirementInput(
        title=f"{jira_key}: Add pet breed & weight formatting helper",
        description="Add helper function to format pet breed and weight safely.",
        acceptance_criteria=[
            "AC1: Pet helper formats breed and weight accurately.",
            "AC2: Existing petclinic functionality remains intact.",
        ],
        testing_criteria=["TC1: Verify breed and weight helper passes unit tests."],
    )
    return PlanningResult(
        thread_id=f"thread-{jira_key.lower()}",
        requirement=req,
        analysis=RequirementAnalysis(
            summary="Format pet breed and weight.",
            functional_requirements=["Add format_pet_traits helper"],
            non_functional_requirements=["Deterministic formatting"],
            ambiguities=[],
            assumptions=[],
            clarification_questions=[],
        ),
        breakdown=TaskBreakdown(
            tasks=[DevelopmentTask(task_id="T1", title="Add helper", description="Add helper and tests")],
        ),
        plan=ImplementationPlan(
            technical_approach="Add format_pet_traits in petclinic/models.py and tests in tests/.",
            architecture_changes=[],
            implementation_steps=["Add helper", "Add tests"],
            testing_strategy=["Run pytest"],
            security_considerations=["No secrets"],
            risks=[],
        ),
        execution_metrics=ExecutionMetrics(
            total_execution_seconds=1.0,
            requirement_analysis_seconds=0.3,
            task_breakdown_seconds=0.3,
            implementation_planning_seconds=0.4,
        ),
        approval=ApprovalState(status="approved" if approved else "pending", reviewer="praveen"),
    )


def _make_runners(
    *,
    fail_first_test_then_fix: bool = False,
) -> tuple[dict[str, int], Any, Any, Any]:
    counts = {"coding": 0, "testcase": 0, "review": 0}

    def _coding_runner(**kwargs):
        counts["coding"] += 1
        fb = kwargs.get("correction_feedback")
        ws = Path(kwargs["workspace_path"])
        target = ws / "petclinic" / "models.py"
        text = target.read_text(encoding="utf-8")
        if fail_first_test_then_fix and not fb:
            helper = "\n\ndef format_pet_traits(breed: str, weight: float) -> str:\n    return f'{breed}:WRONG'\n"
        else:
            helper = "\n\ndef format_pet_traits(breed: str, weight: float) -> str:\n    return f'{breed.strip()} ({weight:.2f} kg)'\n"
        if "def format_pet_traits" in text:
            idx = text.index("\n\ndef format_pet_traits")
            text = text[:idx]
        target.write_text(text + helper, encoding="utf-8")
        now = utc_now_iso()
        return AgentWorkOutput(
            agent_name="coding_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=now,
            completed_at=now,
            duration_seconds=0.05,
            modified_files=["petclinic/models.py"],
            requirement_mapping={"AC1": ["petclinic/models.py"]},
        )

    def _testcase_runner(**kwargs):
        counts["testcase"] += 1
        ws = Path(kwargs["workspace_path"])
        tfile = ws / "tests" / "test_cp2_generated.py"
        tfile.write_text(
            "from petclinic.models import format_pet_traits\n\n"
            "def test_format_pet_traits():\n"
            "    assert format_pet_traits('Beagle', 12.5) == 'Beagle (12.50 kg)'\n",
            encoding="utf-8",
        )
        now = utc_now_iso()
        return AgentWorkOutput(
            agent_name="test_case_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=now,
            completed_at=now,
            duration_seconds=0.05,
            created_files=["tests/test_cp2_generated.py"],
            test_framework="pytest",
            requirement_mapping={"AC1": ["tests/test_cp2_generated.py"]},
        )

    def _review_runner(**kwargs):
        counts["review"] += 1
        return PRReviewRecord(
            review_id=f"rev-{counts['review']}",
            reviewed_commit_sha=kwargs["head_commit_sha"],
            summary="Clean implementation.",
            verdict="approve",
            findings=[],
            confirmed_finding_count=0,
            unverified_finding_count=0,
        )

    return counts, _coding_runner, _testcase_runner, _review_runner


def test_cp2_conflict_resume_enables_skipped_testing_and_preserves_coding(tmp_path: Path, monkeypatch):
    """TC01, TC02, TC04, TC18, TC19, TC20: Reproduce CP-2 conflict, Resume with same run_id, run Testing, invalidate stale downstream gates."""
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    configure_logging(service_name="orchestrator", log_dir=log_dir, level="INFO", console_enabled=False, force=True)
    try:
        repo_dir = _init_petclinic_git_repo(tmp_path)
        journal = ExecutionJournal(tmp_path / "journal.sqlite3")
        git_service = TargetGitService(journal=journal, workspace_root=tmp_path / "exec_ws")
        counts, coding_fn, tc_fn, review_fn = _make_runners()
        orch = ExecutionOrchestrator(
            journal=journal,
            git_service=git_service,
            coding_runner=coding_fn,
            testcase_runner=tc_fn,
            review_runner=review_fn,
        )
        planning = _sample_planning("CP-2")

        # 1. Run CP-2 initially with Testing/Validation skipped (reproduces exec-dd5ea6018618)
        old_run, created = orch.start_execution(
            ExecutionStartRequest(
                planning_result=planning,
                jira_issue_key="CP-2",
                target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
                skip_testing=True,
                skip_validation=True,
                async_execution=False,
            )
        )
        assert created is True
        assert old_run.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL
        assert old_run.skip_testing is True
        assert old_run.skip_validation is True
        assert counts["coding"] == 1
        assert counts["testcase"] == 1
        old_stage_map = {s.stage: s.status for s in old_run.stages}
        assert old_stage_map[ExecutionStageName.TESTING_AGENT] == ExecutionStageStatus.SKIPPED
        assert old_run.testing_evidence is None

        # Verify conflict guards block both duplicate active execution AND conflicting branch ownership
        with pytest.raises(GovernanceViolationError, match=old_run.run_id):
            orch.start_execution(
                ExecutionStartRequest(
                    planning_result=planning,
                    jira_issue_key="CP-2",
                    target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
                    idempotency_key="force-conflict-attempt",
                    skip_testing=False,
                    skip_validation=False,
                    supersede_skipped_run=False,
                    async_execution=False,
                )
            )
        with pytest.raises(WorkspaceIsolationError, match=f"belongs to another active execution '{old_run.run_id}'"):
            git_service.prepare_feature_branch_and_workspaces(
                run_id="exec-conflicting",
                jira_issue_key="CP-2",
                target_cfg=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
            )

        # 2. Inspect recovery summary before Resume
        summary = orch.get_recovery_summary(old_run.run_id)
        assert summary.jira_issue_key == "CP-2"
        assert summary.feature_branch == "feature/CP-2"
        assert summary.testing_agent_status == "skipped"
        assert summary.branch_ownership_status == "active"
        assert summary.can_resume is True

        # 3. Resume existing execution with Testing enabled (Validation preserved independently)
        resumed = orch.resume_execution(
            old_run.run_id,
            ExecutionResumeRequest(skip_testing=False, skip_validation=None, operator="praveen", async_execution=False),
        )
        # TC01: Same execution ID
        assert resumed.run_id == old_run.run_id
        # TC02: Previously skipped Testing executed and passed! Validation config preserved independently!
        assert resumed.skip_testing is False
        assert resumed.skip_validation is True
        assert resumed.skip_testing_and_validation is False
        assert len(resumed.configuration_audit) == 1
        assert resumed.testing_evidence is not None
        assert resumed.testing_evidence.execution_status == "passed"
        assert resumed.testing_evidence.evidence_verified is True
        assert resumed.testing_evidence.generated_tests_passed == 1
        # TC04: Completed coding & test-case generation phases were NOT repeated!
        assert counts["coding"] == 1
        assert counts["testcase"] == 1
        # TC18 & TC19: Downstream evidence invalidated & fresh CI + Review + Human Approval re-executed!
        assert len(resumed.ci_history) >= 2
        assert resumed.ci_history[0].stale is True
        assert resumed.ci_record is not None
        assert resumed.ci_record.stale is False
        assert resumed.ci_record.mandatory_passed is True
        assert counts["review"] == 2
        assert len(resumed.human_approval_history) >= 1
        assert resumed.human_approval_history[0].stale is True
        assert resumed.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL

        # TC20 (Part A): While Validation remains independently skipped offline, HITL 2 strictly enforces mandatory prerequisites!
        with pytest.raises(GovernanceViolationError, match="Local validation was skipped"):
            orch.submit_human_pr_review(
                resumed.run_id,
                HumanPRReviewRequest(
                    decision="approve",
                    reviewer="praveen",
                    acknowledged_review=True,
                    head_commit_sha=resumed.current_commit_sha or "",
                    comments="Should be blocked while validation is skipped.",
                ),
                async_execution=False,
            )

        # TC20 (Part B): Resume again enabling Validation Agent independently -> passes Validation -> HITL 2 approval succeeds!
        resumed_val = orch.resume_execution(
            old_run.run_id,
            ExecutionResumeRequest(skip_testing=False, skip_validation=False, operator="praveen", async_execution=False),
        )
        assert resumed_val.run_id == old_run.run_id
        assert resumed_val.skip_validation is False
        assert resumed_val.validation_evidence is not None
        assert resumed_val.validation_evidence.mandatory_gates_passed is True
        assert counts["coding"] == 1
        assert counts["testcase"] == 1
        approved_run = orch.submit_human_pr_review(
            resumed_val.run_id,
            HumanPRReviewRequest(
                decision="approve",
                reviewer="praveen",
                acknowledged_review=True,
                head_commit_sha=resumed_val.current_commit_sha or "",
                comments="Verified resumed testing and validation evidence.",
            ),
            async_execution=False,
        )
        assert approved_run.status == ExecutionRunStatus.COMPLETED
        flush_all_logs()
    finally:
        shutdown_logging()


def test_interrupted_testing_restart_and_failed_test_correction_routing(tmp_path: Path):
    """TC03, TC04, TC05, TC17: Backend restart preserves recovery state; Resume restarts interrupted testing and routes failures to correction."""
    repo_dir = _init_petclinic_git_repo(tmp_path)
    journal = ExecutionJournal(tmp_path / "journal.sqlite3")
    git_service = TargetGitService(journal=journal, workspace_root=tmp_path / "exec_ws")
    counts, coding_fn, tc_fn, review_fn = _make_runners(fail_first_test_then_fix=True)
    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_service,
        coding_runner=coding_fn,
        testcase_runner=tc_fn,
        review_runner=review_fn,
    )
    planning = _sample_planning("CP-22")

    # Run initial coding + integration with testing skipped, then simulate interrupted testing after backend restart
    run, _ = orch.start_execution(
        ExecutionStartRequest(
            planning_result=planning,
            jira_issue_key="CP-22",
            target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
            skip_testing=True,
            skip_validation=True,
            async_execution=False,
        )
    )
    assert counts["coding"] == 1
    assert counts["testcase"] == 1

    # Simulate unexpected backend restart while Testing Agent was RUNNING with incomplete report
    run.skip_testing = False
    run.skip_testing_and_validation = False
    run.status = ExecutionRunStatus.RUNNING
    run.current_stage = ExecutionStageName.TESTING_AGENT
    run.testing_evidence = TestingEvidenceRecord(
        adapter="pytest",
        execution_status="failed",
        evidence_verified=False,
        total_tests=0,
    )
    for st in run.stages:
        if st.stage == ExecutionStageName.TESTING_AGENT:
            st.status = ExecutionStageStatus.RUNNING
            st.mandatory = True
    journal.save_run(run)
    with journal._connect() as conn:
        conn.execute("UPDATE execution_runs SET worker_pid = 999999 WHERE run_id = ?", (run.run_id,))

    # TC17: Backend restart recovery marks run INTERRUPTED and preserves recovery state
    recovered = journal.recover_abandoned_runs()
    assert len(recovered) == 1
    reloaded = journal.get_run(run.run_id)
    assert reloaded is not None
    assert reloaded.status == ExecutionRunStatus.INTERRUPTED
    assert journal.get_run_branch_ownership_status(run.run_id) == "active"

    # TC03, TC04, TC05: Resume restarts testing WITHOUT repeating initial coding; first test fails (WRONG output)
    # -> routes to coding_agent correction -> re-tests -> PASSES and reaches Human Approval!
    resumed = orch.resume_execution(
        run.run_id,
        ExecutionResumeRequest(skip_testing=False, skip_validation=True, async_execution=False),
    )
    assert resumed.run_id == run.run_id
    assert resumed.testing_evidence is not None
    assert resumed.testing_evidence.execution_status == "passed"
    assert resumed.testing_evidence.evidence_verified is True
    assert len(resumed.correction_history) == 1
    assert resumed.correction_history[0].responsible_agent == "coding_agent"
    assert counts["coding"] == 2  # 1 initial + 1 targeted correction only
    assert counts["testcase"] == 1  # Not repeated!
    assert resumed.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL


def test_cancel_and_start_fresh_and_cancel_only(tmp_path: Path, monkeypatch):
    """TC06-TC12, TC21: Cancel & Start Fresh releases ownership, creates new run_id, runs fresh with Testing enabled; Cancel Only starts nothing."""
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    configure_logging(service_name="orchestrator", log_dir=log_dir, level="INFO", console_enabled=False, force=True)
    try:
        repo_dir = _init_petclinic_git_repo(tmp_path)
        journal = ExecutionJournal(tmp_path / "journal.sqlite3")
        git_service = TargetGitService(journal=journal, workspace_root=tmp_path / "exec_ws")
        counts, coding_fn, tc_fn, review_fn = _make_runners()
        orch = ExecutionOrchestrator(
            journal=journal,
            git_service=git_service,
            coding_runner=coding_fn,
            testcase_runner=tc_fn,
            review_runner=review_fn,
        )
        planning = _sample_planning("CP-2")

        # Initial run with testing skipped
        old_run, _ = orch.start_execution(
            ExecutionStartRequest(
                planning_result=planning,
                jira_issue_key="CP-2",
                target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
                skip_testing=True,
                skip_validation=True,
                async_execution=False,
            )
        )
        assert old_run.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL
        assert journal.get_run_branch_ownership_status(old_run.run_id) == "active"

        # TC06-TC12: Cancel & Start Fresh
        res = orch.cancel_and_start_fresh(
            old_run.run_id,
            ExecutionCancelAndRestartRequest(
                operator="praveen",
                skip_testing=False,
                skip_validation=False,
                async_execution=False,
            ),
        )
        assert res.cancelled_run_id == old_run.run_id
        assert res.cancelled_run.status == ExecutionRunStatus.CANCELLED
        assert res.cancelled_run.superseded_by_run_id == res.new_run_id
        assert res.branch_released is True
        assert journal.get_run_branch_ownership_status(old_run.run_id) == "released"

        # New run has fresh ID, Testing enabled, fresh coding + tests + validation, no old evidence reused!
        assert res.new_run_id != old_run.run_id
        new_run = res.new_run
        assert new_run.restarted_from_run_id == old_run.run_id
        assert new_run.skip_testing is False
        assert new_run.skip_validation is False
        assert new_run.testing_evidence is not None
        assert new_run.testing_evidence.execution_status == "passed"
        assert new_run.testing_evidence.evidence_verified is True
        assert new_run.testing_evidence.execution_id == new_run.run_id
        assert new_run.validation_evidence is not None
        assert new_run.validation_evidence.mandatory_gates_passed is True
        assert counts["coding"] == 2  # Fresh coding executed!
        assert counts["testcase"] == 2  # Fresh test generation executed!
        assert new_run.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL

        # Old run evidence & logs preserved
        old_reloaded = journal.get_run(old_run.run_id)
        assert old_reloaded is not None
        assert old_reloaded.status == ExecutionRunStatus.CANCELLED
        assert old_reloaded.latest_review is not None
        assert len(old_reloaded.events) > 0
        flush_all_logs()
        old_log_dir = log_dir / "executions" / "CP-2" / old_run.run_id
        new_log_dir = log_dir / "executions" / "CP-2" / new_run.run_id
        assert old_log_dir.is_dir()
        assert new_log_dir.is_dir()

        # TC21: Cancel Execution Only cancels without creating another execution
        runs_before = len(journal.list_runs_by_jira("CP-2"))
        cancelled_only, released_only = orch.cancel_execution(new_run.run_id, operator="praveen")
        assert cancelled_only.status == ExecutionRunStatus.CANCELLED
        assert len(released_only) == 1
        assert journal.get_run_branch_ownership_status(new_run.run_id) == "released"
        assert len(journal.list_runs_by_jira("CP-2")) == runs_before
    finally:
        shutdown_logging()


def test_duplicate_resume_duplicate_restart_and_cancellation_failure_guards(tmp_path: Path):
    """TC13, TC14, TC15: Duplicate Resume/Restart rejected; stuck worker prevents unsafe ownership transfer."""
    repo_dir = _init_petclinic_git_repo(tmp_path)
    journal = ExecutionJournal(tmp_path / "journal.sqlite3")
    git_service = TargetGitService(journal=journal, workspace_root=tmp_path / "exec_ws")
    _, coding_fn, tc_fn, review_fn = _make_runners()
    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_service,
        coding_runner=coding_fn,
        testcase_runner=tc_fn,
        review_runner=review_fn,
    )
    planning = _sample_planning("CP-30")
    run, _ = orch.start_execution(
        ExecutionStartRequest(
            planning_result=planning,
            jira_issue_key="CP-30",
            target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
            skip_testing=True,
            skip_validation=True,
            async_execution=False,
        )
    )

    # Simulate an active worker thread that refuses to exit immediately
    release_evt = threading.Event()
    stuck_thread = threading.Thread(target=lambda: release_evt.wait(timeout=5.0), daemon=True)
    stuck_thread.start()
    try:
        with orch._lock:
            orch._active_threads[run.run_id] = stuck_thread

        # TC13: Duplicate Resume rejected while worker is active
        with pytest.raises(GovernanceViolationError, match="already actively running"):
            orch.resume_execution(run.run_id, ExecutionResumeRequest(async_execution=False))

        # TC15: Cancellation timeout prevents unsafe branch ownership release and fresh start!
        with pytest.raises(GovernanceViolationError, match="Refusing to release branch ownership"):
            orch.cancel_and_start_fresh(
                run.run_id,
                ExecutionCancelAndRestartRequest(wait_timeout_seconds=0.5, async_execution=False),
            )
        assert journal.get_run_branch_ownership_status(run.run_id) == "active"
        assert len(journal.list_runs_by_jira("CP-30")) == 1
    finally:
        release_evt.set()
        stuck_thread.join(timeout=2.0)
        with orch._lock:
            orch._active_threads.pop(run.run_id, None)

    # TC14: Duplicate Cancel & Start Fresh guard
    with orch._lock:
        orch._restart_in_flight.add(f"run:{run.run_id}")
    try:
        with pytest.raises(GovernanceViolationError, match="already in progress"):
            orch.cancel_and_start_fresh(run.run_id, ExecutionCancelAndRestartRequest(async_execution=False))
    finally:
        with orch._lock:
            orch._restart_in_flight.discard(f"run:{run.run_id}")


def test_unrelated_branch_changes_never_overwritten_on_fresh_init(tmp_path: Path):
    """TC22: Unrelated user branch feature/CP-44 with custom commits is never overwritten or reset."""
    repo_dir = _init_petclinic_git_repo(tmp_path)
    subprocess.run(["git", "checkout", "-b", "feature/CP-44"], cwd=str(repo_dir), check=True, capture_output=True)
    user_file = repo_dir / "USER_WIP.txt"
    user_file.write_text("unrelated user work\n", encoding="utf-8")
    subprocess.run(["git", "add", "USER_WIP.txt"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "user wip"], cwd=str(repo_dir), check=True, capture_output=True)
    user_head = subprocess.run(
        ["git", "rev-parse", "refs/heads/feature/CP-44"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(["git", "checkout", "main"], cwd=str(repo_dir), check=True, capture_output=True)

    journal = ExecutionJournal(tmp_path / "journal.sqlite3")
    git_service = TargetGitService(journal=journal, workspace_root=tmp_path / "exec_ws")
    with pytest.raises(WorkspaceIsolationError, match="Refusing to overwrite or reset unrelated branch"):
        git_service.prepare_feature_branch_and_workspaces(
            run_id="exec-fresh44",
            jira_issue_key="CP-44",
            target_cfg=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
        )
    head_after = subprocess.run(
        ["git", "rev-parse", "refs/heads/feature/CP-44"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head_after == user_head


def test_fastapi_recovery_endpoints_and_streamlit_three_actions(tmp_path: Path):
    """TC16 + Backend API + Streamlit integration: recovery-summary, resume, cancel-and-start-fresh, cancel, and 3 UI buttons."""
    repo_dir = _init_petclinic_git_repo(tmp_path)
    journal = ExecutionJournal(tmp_path / "journal.sqlite3")
    git_service = TargetGitService(journal=journal, workspace_root=tmp_path / "exec_ws")
    _, coding_fn, tc_fn, review_fn = _make_runners()
    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_service,
        coding_runner=coding_fn,
        testcase_runner=tc_fn,
        review_runner=review_fn,
    )
    planning = _sample_planning("CP-2")
    old_run, _ = orch.start_execution(
        ExecutionStartRequest(
            planning_result=planning,
            jira_issue_key="CP-2",
            target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
            skip_testing=True,
            skip_validation=True,
            async_execution=False,
        )
    )

    client = TestClient(app)
    with (
        patch("coding_agent.api.execution_routes.get_execution_orchestrator", return_value=orch),
        patch("coding_agent.api.execution_routes.get_execution_journal", return_value=journal),
    ):
        # 1. GET recovery-summary
        r_sum = client.get(f"/executions/{old_run.run_id}/recovery-summary")
        assert r_sum.status_code == 200
        s_data = r_sum.json()
        assert s_data["run_id"] == old_run.run_id
        assert s_data["jira_issue_key"] == "CP-2"
        assert s_data["testing_agent_status"] == "skipped"
        assert s_data["branch_ownership_status"] == "active"

        # 2. POST resume
        r_res = client.post(
            f"/executions/{old_run.run_id}/resume",
            json={"skip_testing": False, "operator": "praveen", "async_execution": False},
        )
        assert r_res.status_code == 200
        res_data = r_res.json()
        assert res_data["run_id"] == old_run.run_id
        assert res_data["skip_testing"] is False
        assert res_data["testing_evidence"]["execution_status"] == "passed"

        # 3. POST cancel-and-start-fresh
        r_fresh = client.post(
            f"/executions/{old_run.run_id}/cancel-and-start-fresh",
            json={"skip_testing": False, "skip_validation": False, "async_execution": False},
        )
        assert r_fresh.status_code == 200
        f_data = r_fresh.json()
        assert f_data["cancelled_run_id"] == old_run.run_id
        assert f_data["cancelled_run"]["status"] == "cancelled"
        assert f_data["new_run_id"] != old_run.run_id
        assert f_data["new_run"]["skip_testing"] is False
        assert f_data["new_run"]["testing_evidence"]["execution_status"] == "passed"

        # 4. POST cancel (Cancel Execution Only)
        r_can = client.post(f"/executions/{f_data['new_run_id']}/cancel", json={"operator": "praveen"})
        assert r_can.status_code == 200
        assert r_can.json()["status"] == "cancelled"

    # 5. Streamlit UI verification (3 buttons + recovery summary across rerun / refresh)
    from streamlit.testing.v1 import AppTest

    blocked_run = {
        "run_id": "exec-blocked-cp2",
        "jira_issue_key": "CP-2",
        "status": "blocked",
        "failure_reason": (
            f"Branch 'feature/CP-2' belongs to another active execution '{old_run.run_id}'. "
            "Resume that execution instead of starting a conflicting run."
        ),
        "stages": [
            {"stage": "branch_creation", "label": "5. Git Feature Branch Creation", "status": "blocked", "attempt": 1},
        ],
        "target_repo": {"local_path": "repos/spring-petclinic"},
    }
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = s_data

    with patch("requests.get", return_value=mock_resp):
        at = AppTest.from_file(str(REPO_ROOT / "ui" / "app.py"), default_timeout=30)
        at.session_state["active_execution_run"] = blocked_run
        at.session_state["active_stage"] = "implementation"
        at.session_state["stage_user_selected"] = True
        at.run(timeout=30)
        assert not at.exception
        btn_keys = [b.key for b in at.button]
        assert f"resume_owner_{old_run.run_id}" in btn_keys
        assert f"cancel_fresh_owner_{old_run.run_id}" in btn_keys
        assert f"cancel_owner_{old_run.run_id}" in btn_keys
        # Re-run simulates browser refresh — state & recovery controls remain intact (TC16)
        at.run(timeout=30)
        assert not at.exception
        assert f"cancel_fresh_owner_{old_run.run_id}" in [b.key for b in at.button]
