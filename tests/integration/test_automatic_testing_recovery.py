from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from coding_agent.agents.testing_executor import classify_test_failure, run_testing_agent
from coding_agent.config import REPO_ROOT
from coding_agent.core.execution_journal import ExecutionJournal
from coding_agent.graph.execution_orchestrator import ExecutionOrchestrator
from coding_agent.integrations.target_git_service import TargetGitService
from coding_agent.schemas.execution import (
    AgentWorkOutput,
    ExecutionResumeRequest,
    ExecutionRunStatus,
    ExecutionStageName,
    ExecutionStageStatus,
    ExecutionStartRequest,
    PRReviewRecord,
    TargetRepoConfig,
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


def _create_recovery_repo(tmp_path: Path, name: str = "recovery_repo") -> Path:
    repo = tmp_path / name
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n", encoding="utf-8")
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "owner.py").write_text(
        "def format_phone(raw: str) -> str:\n    return raw.strip()\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_owner.py").write_text(
        "from app.owner import format_phone\n\n"
        "def test_existing_owner_regression():\n"
        "    assert format_phone(' 1234567890 ') == '1234567890'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=str(repo), check=True, capture_output=True)
    return repo


def _sample_planning(jira_key: str = "CP-55") -> PlanningResult:
    req = RequirementInput(
        title=f"{jira_key}: Add owner phone validator",
        description="Validate 10-digit owner phone numbers.",
        acceptance_criteria=["AC1: Valid 10-digit phone passes and existing formatting stays intact."],
        testing_criteria=["TC1: Verify phone validator accepts 10 digits."],
    )
    return PlanningResult(
        thread_id=f"thread-{jira_key.lower()}",
        requirement=req,
        analysis=RequirementAnalysis(
            summary="Validate owner phone numbers.",
            functional_requirements=["Validate 10 digits"],
            non_functional_requirements=[],
            ambiguities=[],
            assumptions=[],
            clarification_questions=[],
        ),
        breakdown=TaskBreakdown(
            tasks=[DevelopmentTask(task_id="T1", title="Implement validator", description="Update owner.py")],
        ),
        plan=ImplementationPlan(
            technical_approach="Update app/owner.py and add tests/test_cp55_gen.py.",
            architecture_changes=[],
            implementation_steps=["Update owner.py", "Add tests"],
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
        approval=ApprovalState(status="approved", reviewer="praveen"),
    )


def _review_ok(**kwargs) -> PRReviewRecord:
    return PRReviewRecord(
        review_id="rev-auto-1",
        reviewed_commit_sha=kwargs["head_commit_sha"],
        summary="Approved.",
        verdict="approve",
        findings=[],
    )


def test_build_failure_marks_unexecuted_tests_not_executed_and_classifies_regression(tmp_path: Path):
    """TC06 & Section 2: Build failure before test execution marks tests Not Executed (not Failed); regression failure classified cleanly."""
    mvn_ws = tmp_path / "mvn_build_fail"
    (mvn_ws / "src" / "test" / "java" / "com" / "demo").mkdir(parents=True)
    (mvn_ws / "pom.xml").write_text("<project><properties><java.version>17</java.version></properties></project>", encoding="utf-8")
    (mvn_ws / "mvnw.cmd").write_text("@echo off\n", encoding="utf-8")
    (mvn_ws / "mvnw").write_text("#!/bin/sh\n", encoding="utf-8")
    (mvn_ws / "src" / "test" / "java" / "com" / "demo" / "OwnerTests.java").write_text(
        "package com.demo;\nclass OwnerTests { @Test void ok() {} }\n", encoding="utf-8"
    )

    def _fake_compile_fail(cmd, cwd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            1,
            "[ERROR] COMPILATION ERROR :\n[ERROR] src/main/java/com/demo/Owner.java:[12,5] ';' expected\n",
            "",
        )

    with (
        patch("coding_agent.agents.testing_executor._resolve_java_home", return_value=Path("C:/jdk17")),
        patch("coding_agent.agents.testing_executor._get_java_major_version", return_value=(17, "openjdk 17")),
        patch("coding_agent.agents.testing_executor._run_with_transient_retry", side_effect=_fake_compile_fail),
    ):
        ev = run_testing_agent(
            workspace_path=mvn_ws,
            generated_test_files=[],
            preferred_runner="maven",
            testing_mode="basic",
            modified_files=["src/main/java/com/demo/Owner.java"],
        )

    assert ev.execution_status == "failed"
    assert ev.build_succeeded is False
    assert ev.build_failed_before_tests is True
    assert ev.testing_activity_status == "Build Failed"
    assert ev.total_tests == 0
    assert ev.failed_tests == 0  # TC06: unexecuted tests NOT marked as Failed!
    assert ev.not_executed_tests_count >= 1
    assert ev.failure_classification == "application_compile_error"

    # Regression failure classification (existing regression test failed while generated tests passed)
    cls_reg, agent_reg = classify_test_failure(
        failure_details=["OwnerControllerTests.processCreationFormHasErrors: expected 200 but was 500"],
        generated_test_files=["src/test/java/com/demo/OwnerTelephoneValidationTests.java"],
        build_succeeded=True,
        failed_tests=1,
        exit_code=1,
        regression_tests_failed=1,
        generated_tests_failed=0,
    )
    assert cls_reg == "regression_failure"
    assert agent_reg == "coding_agent"

    # Transient infrastructure failure routes to command retry
    cls_tr, agent_tr = classify_test_failure(
        failure_details=["503 Service Unavailable while reading registry"],
        build_succeeded=False,
        failed_tests=0,
        exit_code=1,
    )
    assert cls_tr == "transient_infrastructure_failure"
    assert agent_tr == "retry_command"


def test_app_compile_error_test_compile_error_and_regression_auto_recovery(tmp_path: Path):
    """TC01, TC02, TC03, TC04, TC05, TC10: App compile -> Coding Agent, test compile -> Test Case Agent, regression -> Coding Agent -> auto-continues workflow & CI."""
    # Scenario A: Application syntax/compile error -> Coding Agent fixes -> Testing restarts & passes -> workflow continues to CI & Human Approval!
    repo_a = _create_recovery_repo(tmp_path, "repo_app_compile")
    journal_a = ExecutionJournal(tmp_path / "j_a.sqlite3")
    git_a = TargetGitService(journal=journal_a, workspace_root=tmp_path / "ws_a")
    coding_a = {"n": 0}
    tc_a = {"n": 0}

    def _coding_app_compile(**kwargs):
        coding_a["n"] += 1
        ws = Path(kwargs["workspace_path"])
        if not kwargs.get("correction_feedback"):
            (ws / "app" / "owner.py").write_text("def format_phone(raw: str) -> str:\n    return raw.strip(\n", encoding="utf-8")
        else:
            (ws / "app" / "owner.py").write_text("def format_phone(raw: str) -> str:\n    return raw.strip()\n", encoding="utf-8")
        now = utc_now_iso()
        return AgentWorkOutput(
            agent_name="coding_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=now,
            completed_at=now,
            duration_seconds=0.05,
            modified_files=["app/owner.py"],
            requirement_mapping={"AC1": ["app/owner.py"]},
        )

    def _tc_valid(**kwargs):
        tc_a["n"] += 1
        ws = Path(kwargs["workspace_path"])
        (ws / "tests" / "test_cp55_gen.py").write_text(
            "from app.owner import format_phone\n\ndef test_cp55_phone():\n    assert format_phone('9876543210') == '9876543210'\n",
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
            created_files=["tests/test_cp55_gen.py"],
            test_framework="pytest",
            requirement_mapping={"AC1": ["tests/test_cp55_gen.py"]},
        )

    orch_a = ExecutionOrchestrator(
        journal=journal_a,
        git_service=git_a,
        coding_runner=_coding_app_compile,
        testcase_runner=_tc_valid,
        review_runner=_review_ok,
    )
    run_a, _ = orch_a.start_execution(
        ExecutionStartRequest(
            planning_result=_sample_planning("CP-55"),
            jira_issue_key="CP-55",
            target_repo=TargetRepoConfig(local_path=str(repo_a), base_branch="main", test_runner="pytest"),
            async_execution=False,
        )
    )
    assert coding_a["n"] == 2  # TC01: Coding Agent fixed app syntax/compile error
    assert tc_a["n"] == 1
    assert len(run_a.correction_history) == 1
    assert run_a.correction_history[0].responsible_agent == "coding_agent"
    assert run_a.correction_history[0].resolved is True
    assert run_a.testing_evidence is not None
    assert run_a.testing_evidence.execution_status == "passed"
    assert run_a.testing_evidence.testing_activity_status == "Testing Passed"
    assert run_a.ci_record is not None and run_a.ci_record.mandatory_passed is True  # TC10
    assert run_a.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL  # TC05

    # Scenario B: Test compile error -> Test Case Agent fixes; then Regression failure -> Coding Agent fixes without modifying test_owner.py!
    repo_b = _create_recovery_repo(tmp_path, "repo_test_and_reg")
    journal_b = ExecutionJournal(tmp_path / "j_b.sqlite3")
    git_b = TargetGitService(journal=journal_b, workspace_root=tmp_path / "ws_b")
    coding_b = {"n": 0}
    tc_b = {"n": 0}

    def _coding_breaks_regression_then_fixes(**kwargs):
        coding_b["n"] += 1
        ws = Path(kwargs["workspace_path"])
        if not kwargs.get("correction_feedback"):
            # Passes generated test ('9876543210') but breaks existing regression (' 1234567890 ')!
            (ws / "app" / "owner.py").write_text(
                "def format_phone(raw: str) -> str:\n    return raw\n",
                encoding="utf-8",
            )
        else:
            (ws / "app" / "owner.py").write_text(
                "def format_phone(raw: str) -> str:\n    return raw.strip()\n",
                encoding="utf-8",
            )
        now = utc_now_iso()
        return AgentWorkOutput(
            agent_name="coding_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=now,
            completed_at=now,
            duration_seconds=0.05,
            modified_files=["app/owner.py"],
            requirement_mapping={"AC1": ["app/owner.py"]},
        )

    def _tc_compile_err_then_fixes(**kwargs):
        tc_b["n"] += 1
        ws = Path(kwargs["workspace_path"])
        if not kwargs.get("correction_feedback"):
            (ws / "tests" / "test_cp56_gen.py").write_text("def test_cp56(:\n    assert True\n", encoding="utf-8")
        else:
            (ws / "tests" / "test_cp56_gen.py").write_text(
                "from app.owner import format_phone\n\ndef test_cp56():\n    assert format_phone('9876543210') == '9876543210'\n",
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
            created_files=["tests/test_cp56_gen.py"],
            test_framework="pytest",
            requirement_mapping={"AC1": ["tests/test_cp56_gen.py"]},
        )

    orch_b = ExecutionOrchestrator(
        journal=journal_b,
        git_service=git_b,
        coding_runner=_coding_breaks_regression_then_fixes,
        testcase_runner=_tc_compile_err_then_fixes,
        review_runner=_review_ok,
    )
    run_b, _ = orch_b.start_execution(
        ExecutionStartRequest(
            planning_result=_sample_planning("CP-56"),
            jira_issue_key="CP-56",
            target_repo=TargetRepoConfig(local_path=str(repo_b), base_branch="main", test_runner="pytest"),
            max_correction_attempts=3,
            async_execution=False,
        )
    )
    assert len(run_b.correction_history) == 2
    assert run_b.correction_history[0].responsible_agent == "test_case_agent"  # TC02
    assert run_b.correction_history[1].responsible_agent == "coding_agent"  # TC03 (regression!)
    assert run_b.correction_history[1].resolved is True
    assert run_b.testing_evidence is not None and run_b.testing_evidence.execution_status == "passed"
    assert run_b.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL  # TC04 & TC05


def test_max_attempts_enforced_resume_and_fix_and_retry_with_ui(tmp_path: Path):
    """TC07, TC08, TC09: Max correction attempts enforced, Streamlit shows Fix & Retry, Fix & Retry resumes SAME run_id and completes."""
    repo = _create_recovery_repo(tmp_path, "repo_exhaust")
    journal = ExecutionJournal(tmp_path / "j_ex.sqlite3")
    git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "ws_ex")
    coding_calls = {"n": 0}

    def _coding_fixes_on_third_call(**kwargs):
        coding_calls["n"] += 1
        ws = Path(kwargs["workspace_path"])
        # Call 1 (initial) & Call 2 (attempt 1) stay broken; Call 3 (Fix & Retry!) fixes it!
        if coding_calls["n"] < 3:
            (ws / "app" / "owner.py").write_text(
                "def format_phone(raw: str) -> str:\n    return 'WRONG'\n",
                encoding="utf-8",
            )
        else:
            (ws / "app" / "owner.py").write_text(
                "def format_phone(raw: str) -> str:\n    return raw.strip()\n",
                encoding="utf-8",
            )
        now = utc_now_iso()
        return AgentWorkOutput(
            agent_name="coding_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=now,
            completed_at=now,
            duration_seconds=0.05,
            modified_files=["app/owner.py"],
            requirement_mapping={"AC1": ["app/owner.py"]},
        )

    def _tc_runner(**kwargs):
        ws = Path(kwargs["workspace_path"])
        (ws / "tests" / "test_cp57_gen.py").write_text(
            "from app.owner import format_phone\n\ndef test_cp57():\n    assert format_phone('9876543210') == '9876543210'\n",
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
            created_files=["tests/test_cp57_gen.py"],
            test_framework="pytest",
            requirement_mapping={"AC1": ["tests/test_cp57_gen.py"]},
        )

    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_svc,
        coding_runner=_coding_fixes_on_third_call,
        testcase_runner=_tc_runner,
        review_runner=_review_ok,
    )
    planning = _sample_planning("CP-57")
    # TC08: Enforce max_correction_attempts=1 -> stops after 1 attempt with Testing Failed!
    blocked_run, _ = orch.start_execution(
        ExecutionStartRequest(
            planning_result=planning,
            jira_issue_key="CP-57",
            target_repo=TargetRepoConfig(local_path=str(repo), base_branch="main", test_runner="pytest"),
            max_correction_attempts=1,
            async_execution=False,
        )
    )
    assert blocked_run.status == ExecutionRunStatus.BLOCKED
    assert len(blocked_run.correction_history) == 1
    assert blocked_run.testing_evidence is not None
    assert blocked_run.testing_evidence.testing_activity_status == "Testing Failed"

    # Verify Streamlit Stage 5 renders actual status & Fix & Retry button!
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(REPO_ROOT / "ui" / "app.py"), default_timeout=30)
    at.session_state["planning_result"] = planning.model_dump(mode="json")
    at.session_state["active_execution_run"] = blocked_run.model_dump(mode="json")
    at.session_state["active_stage"] = "testing"
    at.session_state["stage_user_selected"] = True
    at.run(timeout=30)
    assert not at.exception
    assert f"fix_retry_testing_{blocked_run.run_id}" in [b.key for b in at.button]

    # TC07 & TC09: Fix & Retry resumes SAME execution ID & feature branch, analyses failure, fixes, retests, and continues to Human Approval!
    recovered = orch.resume_execution(
        blocked_run.run_id,
        ExecutionResumeRequest(
            fix_and_retry=True,
            extra_correction_attempts=1,
            skip_testing=False,
            operator="praveen",
            async_execution=False,
        ),
    )
    assert recovered.run_id == blocked_run.run_id
    assert recovered.testing_evidence is not None
    assert recovered.testing_evidence.execution_status == "passed"
    assert recovered.testing_evidence.testing_activity_status == "Testing Passed"
    assert len(recovered.correction_history) == 2
    assert recovered.correction_history[-1].resolved is True
    assert recovered.ci_record is not None and recovered.ci_record.mandatory_passed is True
    assert recovered.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL
    stage_map = {s.stage: s.status for s in recovered.stages}
    assert stage_map[ExecutionStageName.TESTING_AGENT] == ExecutionStageStatus.COMPLETED
