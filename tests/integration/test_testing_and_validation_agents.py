from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from coding_agent.agents.testing_executor import (
    _finalize_test_result,
    classify_test_failure,
    detect_repository_frameworks,
    run_testing_agent,
)
from coding_agent.agents.validation_executor import run_validation_agent
from coding_agent.config import REPO_ROOT
from coding_agent.schemas.execution import IntegrationResult, TestingEvidenceRecord
from coding_agent.schemas.planning import RequirementInput


def _init_git_ws(path: Path, branch: str = "feature/CP-10") -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", branch], cwd=str(path), check=True, capture_output=True)


def test_python_petclinic_real_testing_and_validation_pass(tmp_path: Path):
    ws = tmp_path / "petclinic_py"
    shutil.copytree(REPO_ROOT / "repos" / "petclinic-python", ws)
    _init_git_ws(ws, branch="feature/CP-2")

    assert "pytest" in detect_repository_frameworks(ws)
    digest = "abc1234567890"
    test_ev = run_testing_agent(
        workspace_path=ws,
        generated_test_files=["tests/test_petclinic.py"],
        preferred_runner="pytest",
        expected_branch="feature/CP-2",
        artifact_digest=digest,
    )
    assert test_ev.execution_status == "passed"
    assert test_ev.exit_code == 0
    assert test_ev.build_succeeded is True
    assert test_ev.evidence_verified is True
    assert test_ev.total_tests == 3
    assert test_ev.passed_tests == 3
    assert test_ev.failed_tests == 0
    assert test_ev.failure_classification == "none"
    assert test_ev.artifact_digest == digest

    val_ev = run_validation_agent(
        workspace_path=ws,
        requirement=RequirementInput(
            title="CP-2: PetClinic validation",
            description="Validate petclinic domain.",
            acceptance_criteria=["Pets can be registered and owners paginated"],
        ),
        integration=IntegrationResult(
            succeeded=True,
            integrated_files=["petclinic/models.py", "tests/test_petclinic.py"],
            unified_diff="+++ b/petclinic/models.py\n+    breed: str = ''\n",
            artifact_digest=digest,
        ),
        testing_evidence=test_ev,
        coding_mapping={"AC1": ["petclinic/models.py"]},
        testcase_mapping={"AC1": ["tests/test_petclinic.py"]},
        expected_branch="feature/CP-2",
    )
    assert val_ev.status == "passed"
    assert val_ev.mandatory_gates_passed is True
    assert val_ev.artifact_verified is True
    assert val_ev.functional_acceptance_verified is True
    assert val_ev.missing_mandatory_evidence == []


def test_production_compile_vs_test_compile_vs_assertion_and_infra_routing(tmp_path: Path):
    # 1. Production Java compilation failure -> coding_agent
    cls_app, agent_app = classify_test_failure(
        failure_details=[
            (
                "Maven build/test exited with code 1: [ERROR] COMPILATION ERROR : "
                "src/main/java/org/springframework/samples/petclinic/owner/Pet.java:[29,51] package does not exist "
                "(default-compile)"
            )
        ],
        build_succeeded=False,
        exit_code=1,
    )
    assert cls_app == "application_compile_error"
    assert agent_app == "coding_agent"

    # 2. Generated-test Java compilation failure -> test_case_agent (even when Maven [INFO] shows earlier default-compile)
    cls_test, agent_test = classify_test_failure(
        failure_details=[
            (
                "Maven build/test exited with code 1: [ERROR] COMPILATION ERROR : "
                "src/test/java/org/springframework/samples/petclinic/owner/PetIntegrationTests.java:[37,68] "
                "unclosed string literal (default-testCompile)"
            )
        ],
        logs_excerpt="[INFO] --- compiler:3.15.0:compile (default-compile) @ spring-petclinic ---\n[INFO] Nothing to compile\n",
        generated_test_files=["src/test/java/org/springframework/samples/petclinic/owner/PetIntegrationTests.java"],
        build_succeeded=False,
        exit_code=1,
    )
    assert cls_test == "test_compile_error"
    assert agent_test == "test_case_agent"

    # 3. Real disposable Python workspace with generated-test syntax error -> test_compile_error -> test_case_agent
    ws_syntax = tmp_path / "syntax_err"
    shutil.copytree(REPO_ROOT / "repos" / "petclinic-python", ws_syntax)
    (ws_syntax / "tests" / "test_broken.py").write_text("def test_bad(:\n    assert True\n", encoding="utf-8")
    ev_syntax = run_testing_agent(
        workspace_path=ws_syntax,
        generated_test_files=["tests/test_broken.py"],
        preferred_runner="pytest",
    )
    assert ev_syntax.execution_status == "failed"
    assert ev_syntax.build_succeeded is False
    assert ev_syntax.failed_tests >= 1
    assert ev_syntax.failure_classification == "test_compile_error"
    _, routed = classify_test_failure(
        failure_details=ev_syntax.failure_details,
        logs_excerpt=ev_syntax.logs_excerpt,
        generated_test_files=["tests/test_broken.py"],
        build_succeeded=ev_syntax.build_succeeded,
        failed_tests=ev_syntax.failed_tests,
        exit_code=ev_syntax.exit_code,
    )
    assert routed == "test_case_agent"

    # 4. Real disposable Python workspace with test assertion failure -> test_assertion_failure -> coding_agent
    ws_assert = tmp_path / "assert_err"
    shutil.copytree(REPO_ROOT / "repos" / "petclinic-python", ws_assert)
    (ws_assert / "tests" / "test_fail.py").write_text("def test_wrong():\n    assert 1 == 2\n", encoding="utf-8")
    ev_assert = run_testing_agent(
        workspace_path=ws_assert,
        generated_test_files=["tests/test_fail.py"],
        preferred_runner="pytest",
    )
    assert ev_assert.execution_status == "failed"
    assert ev_assert.failed_tests == 1
    assert ev_assert.failure_classification == "test_assertion_failure"
    _, routed_assert = classify_test_failure(
        failure_details=ev_assert.failure_details,
        logs_excerpt=ev_assert.logs_excerpt,
        generated_test_files=["tests/test_fail.py"],
        build_succeeded=ev_assert.build_succeeded,
        failed_tests=ev_assert.failed_tests,
        exit_code=ev_assert.exit_code,
    )
    assert routed_assert == "coding_agent"

    # 5. Dependency download failure -> infrastructure_error -> blocked
    cls_dep, agent_dep = classify_test_failure(
        failure_details=["Could not resolve dependencies for project spring-petclinic: UnknownHostException"],
        build_succeeded=False,
        exit_code=1,
    )
    assert cls_dep == "infrastructure_error"
    assert agent_dep == "blocked"


def test_missing_runtime_timeout_missing_report_stale_report_and_no_tests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # 1. Missing Java runtime on Maven repo -> blocked / infrastructure_error
    mvn_ws = tmp_path / "mvn_missing_jdk"
    mvn_ws.mkdir()
    (mvn_ws / "pom.xml").write_text("<project><properties><java.version>17</java.version></properties></project>", encoding="utf-8")
    (mvn_ws / "mvnw.cmd").write_text("@echo off\n", encoding="utf-8")
    (mvn_ws / "mvnw").write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("coding_agent.agents.testing_executor._resolve_java_home", lambda min_major=None: None)
    ev_no_jdk = run_testing_agent(workspace_path=mvn_ws, preferred_runner="maven")
    assert ev_no_jdk.execution_status == "blocked"
    assert ev_no_jdk.failure_classification == "infrastructure_error"
    assert ev_no_jdk.evidence_verified is False

    # 2. Execution timeout -> timed_out / timeout
    py_ws = tmp_path / "py_timeout"
    py_ws.mkdir()
    (py_ws / "test_slow.py").write_text("import time\ndef test_s():\n    time.sleep(5)\n", encoding="utf-8")
    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pytest", timeout=1)
    monkeypatch.setattr("coding_agent.agents.testing_executor._run_subprocess", _raise_timeout)
    ev_to = run_testing_agent(workspace_path=py_ws, preferred_runner="pytest", timeout_seconds=1)
    assert ev_to.execution_status == "timed_out"
    assert ev_to.failure_classification == "timeout"
    assert ev_to.evidence_verified is False

    # 3. Missing test report even when exit_code == 0 -> missing_report, NOT passed!
    ev_missing = _finalize_test_result(
        adapter="pytest",
        cmd=["pytest"],
        runtime_info="Python",
        exit_code=0,
        total=0,
        passed=0,
        failed=0,
        skipped=0,
        failures=[],
        report_paths=[],
        stale_detected=False,
        combined_logs="ok",
        line_cov=None,
        branch_cov=None,
        gen_files=[],
        artifact_digest="d1",
        duration=0.1,
    )
    assert ev_missing.execution_status == "failed"
    assert ev_missing.failure_classification == "missing_report"
    assert ev_missing.evidence_verified is False

    # 4. Stale test report rejected!
    ev_stale = _finalize_test_result(
        adapter="junit_maven_surefire",
        cmd=["mvnw", "test"],
        runtime_info="JDK 17",
        exit_code=0,
        total=0,
        passed=0,
        failed=0,
        skipped=0,
        failures=[],
        report_paths=[],
        stale_detected=True,
        combined_logs="",
        line_cov=None,
        branch_cov=None,
        gen_files=[],
        artifact_digest="d2",
        duration=0.1,
    )
    assert ev_stale.execution_status == "failed"
    assert ev_stale.failure_classification == "stale_report"
    assert ev_stale.evidence_verified is False

    # 5. No tests discovered -> no_tests_discovered, NOT passed!
    monkeypatch.undo()
    empty_ws = tmp_path / "empty_py"
    empty_ws.mkdir()
    (empty_ws / "pyproject.toml").write_text("[project]\nname='empty'\n", encoding="utf-8")
    ev_empty = run_testing_agent(workspace_path=empty_ws, preferred_runner="pytest")
    assert ev_empty.execution_status == "no_tests_discovered"
    assert ev_empty.failure_classification == "no_tests_discovered"
    assert ev_empty.evidence_verified is False

    # 6. Old XML file inside Surefire dir has stale mtime -> rejected by _parse_junit_xml_dir
    from coding_agent.agents.testing_executor import _parse_junit_xml_dir

    stale_dir = tmp_path / "surefire"
    stale_dir.mkdir()
    stale_xml = stale_dir / "TEST-Old.xml"
    stale_xml.write_text('<testsuite tests="1"><testcase classname="A" name="b"/></testsuite>', encoding="utf-8")
    old_ts = time.time() - 120.0
    os.utime(stale_xml, (old_ts, old_ts))
    tot, _, _, _, _, paths, stale_flag = _parse_junit_xml_dir(stale_dir, min_mtime=time.time())
    assert tot == 0 and paths == [] and stale_flag is True


def test_validation_guardrail_failure_and_stale_artifact_binding(tmp_path: Path):
    ws = tmp_path / "val_ws"
    ws.mkdir()
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")
    _init_git_ws(ws, branch="feature/CP-11")

    passing_test = TestingEvidenceRecord(
        execution_status="passed",
        exit_code=0,
        build_succeeded=True,
        adapter="pytest",
        total_tests=2,
        passed_tests=2,
        failed_tests=0,
        evidence_verified=True,
        artifact_digest="digest-old",
    )

    # 1. Stale artifact digest mismatch -> validation fails & artifact_verified == False
    val_stale = run_validation_agent(
        workspace_path=ws,
        requirement=RequirementInput(title="CP-11", description="desc", acceptance_criteria=["AC1"]),
        integration=IntegrationResult(
            succeeded=True,
            integrated_files=["app.py"],
            unified_diff="+++ b/app.py\n+x = 2\n",
            artifact_digest="digest-new",
        ),
        testing_evidence=passing_test,
        expected_branch="feature/CP-11",
    )
    assert val_stale.passed is False
    assert val_stale.artifact_verified is False

    # 2. Guardrail failure (secret + eval) -> validation BLOCKED
    val_sec = run_validation_agent(
        workspace_path=ws,
        requirement=RequirementInput(title="CP-11", description="desc", acceptance_criteria=["AC1"]),
        integration=IntegrationResult(
            succeeded=True,
            integrated_files=["app.py"],
            unified_diff="+++ b/app.py\n+token = 'ghp_1234567890abcdefghij12345'\n+eval(user_input)\n",
            artifact_digest="digest-old",
        ),
        testing_evidence=passing_test,
        expected_branch="feature/CP-11",
    )
    assert val_sec.status == "blocked"
    assert val_sec.mandatory_gates_passed is False
    assert len(val_sec.secret_findings) >= 1
    assert len(val_sec.security_findings) >= 1


def test_streamlit_re_enables_testing_validation_by_default_and_renders_panels():
    at = AppTest.from_file(str(REPO_ROOT / "ui" / "app.py"), default_timeout=20)
    at.session_state["active_execution_run"] = {
        "run_id": "exec-tv-1",
        "jira_issue_key": "CP-2",
        "status": "completed",
        "stages": [
            {"stage": "testing_agent", "label": "9. Testing Agent", "status": "completed", "attempt": 1, "duration_seconds": 2.4},
            {"stage": "validation_agent", "label": "10. Validation Agent", "status": "completed", "attempt": 1, "duration_seconds": 0.05},
        ],
        "testing_evidence": {
            "execution_status": "passed",
            "exit_code": 0,
            "adapter": "pytest",
            "test_command": "python -m pytest -q",
            "runtime_info": "Python 3.12",
            "total_tests": 3,
            "passed_tests": 3,
            "failed_tests": 0,
            "skipped_tests": 0,
            "duration_seconds": 2.4,
            "failure_classification": "none",
            "evidence_verified": True,
        },
        "validation_evidence": {
            "status": "passed",
            "passed": True,
            "mandatory_gates_passed": True,
            "artifact_verified": True,
            "functional_acceptance_verified": True,
            "gates": [{"gate_name": "testing_evidence_verified", "mandatory": True, "passed": True, "details": "3 tests"}],
        },
        "progress": {"progress_percent": 100.0, "completed_mandatory_phases": 18, "total_applicable_mandatory_phases": 18, "correction_attempts": 0},
        "events": [],
        "metrics": {},
        "target_repo": {"local_path": "repos/petclinic-python"},
    }
    at.run()
    assert not at.exception, at.exception


def test_generated_tests_not_executed_fails_and_routes_to_testcase_agent(tmp_path: Path):
    """Scenario 15: Existing regression tests passing MUST NOT mask unexecuted generated test files."""
    ws = tmp_path / "petclinic_unexec"
    shutil.copytree(
        REPO_ROOT / "repos" / "petclinic-python",
        ws,
        ignore=shutil.ignore_patterns(".pytest_cache", "__pycache__", ".git", ".sdlc_artifacts"),
    )
    # Create a generated test file with NO discoverable pytest functions
    (ws / "tests" / "test_empty_generated.py").write_text("VALUE = 42\n", encoding="utf-8")

    ev = run_testing_agent(
        workspace_path=ws,
        generated_test_files=["tests/test_empty_generated.py"],
        preferred_runner="pytest",
        testing_mode="full",
        run_targeted_first=False,  # Force full suite run so baseline 3 tests pass while generated executes 0
    )
    assert ev.execution_status == "failed"
    assert ev.failure_classification == "generated_tests_not_executed"
    assert ev.evidence_verified is False
    assert ev.generated_tests_executed == 0
    assert ev.regression_tests_total == 3

    cls, responsible = classify_test_failure(
        failure_details=ev.failure_details,
        logs_excerpt=ev.logs_excerpt,
        generated_test_files=["tests/test_empty_generated.py"],
        build_succeeded=ev.build_succeeded,
        failed_tests=ev.failed_tests,
        exit_code=ev.exit_code,
    )
    assert cls == "generated_tests_not_executed"
    assert responsible == "test_case_agent"


def test_structured_maven_error_extraction_and_testing_log_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Scenarios 3, 4 & Section 14: Extract exact file/line/snippet from Maven compile error & write testing.log."""
    from coding_agent.agents.testing_executor import extract_structured_compiler_errors
    from coding_agent.config import settings
    from coding_agent.core.logging_config import configure_logging, flush_all_logs, shutdown_logging

    ws = tmp_path / "mvn_ws"
    java_file = ws / "src/test/java/org/springframework/samples/petclinic/owner/PetIntegrationTests.java"
    java_file.parent.mkdir(parents=True, exist_ok=True)
    java_file.write_text(
        "package org.springframework.samples.petclinic.owner;\n"
        "class PetIntegrationTests {\n"
        '    String s = "unclosed;\n'
        "}\n",
        encoding="utf-8",
    )
    maven_log = (
        f"[ERROR] /{java_file.as_posix()}:[3,16] unclosed string literal\n"
        "[ERROR] Failed to execute goal maven-compiler-plugin:3.15.0:testCompile (default-testCompile)\n"
    )
    errs = extract_structured_compiler_errors(ws, maven_log)
    assert len(errs) == 1
    assert errs[0]["file"] == "src/test/java/org/springframework/samples/petclinic/owner/PetIntegrationTests.java"
    assert errs[0]["line"] == 3
    assert errs[0]["column"] == 16
    assert "unclosed string literal" in errs[0]["message"]
    assert "String s =" in errs[0]["snippet"]

    # Verify centralized testing.log written under logs/executions/{jira}/{run}/testing.log
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    configure_logging(service_name="orchestrator", log_dir=log_dir, level="INFO", console_enabled=False, force=True)
    try:
        py_ws = tmp_path / "py_log_ws"
        shutil.copytree(
            REPO_ROOT / "repos" / "petclinic-python",
            py_ws,
            ignore=shutil.ignore_patterns(".pytest_cache", "__pycache__", ".git", ".sdlc_artifacts"),
        )
        ev = run_testing_agent(
            workspace_path=py_ws,
            generated_test_files=["tests/test_petclinic.py"],
            preferred_runner="pytest",
            jira_issue_key="CP-77",
            execution_id="exec-tlog77",
            repository="repos/petclinic-python",
        )
        flush_all_logs()
        assert ev.execution_status == "passed"
        assert ev.jira_issue_key == "CP-77"
        assert ev.execution_id == "exec-tlog77"
        assert ev.generated_tests_executed == 3
        testing_log = log_dir / "executions" / "CP-77" / "exec-tlog77" / "testing.log"
        assert testing_log.is_file()
        log_text = testing_log.read_text(encoding="utf-8")
        assert "Testing Agent started" in log_text
        assert "Testing finished (passed)" in log_text
    finally:
        shutdown_logging()


def test_orchestrator_independent_skip_controls_auto_correction_and_downstream_gate(tmp_path: Path):
    """Scenarios 5, 16, 17, 18, 19 & 21: Default enabled, independent skip_validation, auto-correction, retry exhaustion & gate block."""
    from coding_agent.core.execution_journal import ExecutionJournal
    from coding_agent.graph.execution_orchestrator import ExecutionOrchestrator
    from coding_agent.integrations.target_git_service import TargetGitService
    from coding_agent.schemas.execution import (
        AgentWorkOutput,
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
        TaskBreakdown,
    )

    # Create isolated git repo based on petclinic-python
    repo_dir = tmp_path / "petclinic_repo"
    shutil.copytree(
        REPO_ROOT / "repos" / "petclinic-python",
        repo_dir,
        ignore=shutil.ignore_patterns(".pytest_cache", "__pycache__", ".git", ".sdlc_artifacts"),
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo_dir), check=True, capture_output=True)

    req = RequirementInput(
        title="CP-50: Add pet nickname helper",
        description="Add helper and generated tests.",
        acceptance_criteria=["AC1: Pet helper works and regression passes"],
        testing_criteria=["TC1: Generated test passes"],
    )
    analysis = RequirementAnalysis(
        summary="Add pet helper",
        functional_requirements=["Add display_label helper"],
        non_functional_requirements=["Deterministic behavior"],
        ambiguities=[],
        assumptions=[],
        clarification_questions=[],
    )
    plan = ImplementationPlan(
        technical_approach="Add helper",
        architecture_changes=[],
        implementation_steps=["Add helper", "Add tests"],
        testing_strategy=["Run pytest"],
        security_considerations=["No secrets"],
        risks=[],
    )
    breakdown = TaskBreakdown(
        tasks=[DevelopmentTask(task_id="T1", title="Impl", description="Impl")],
    )
    planning = PlanningResult(
        requirement=req,
        analysis=analysis,
        breakdown=breakdown,
        plan=plan,
        execution_metrics=ExecutionMetrics(
            total_execution_seconds=1.0,
            requirement_analysis_seconds=0.3,
            task_breakdown_seconds=0.3,
            implementation_planning_seconds=0.4,
        ),
        approval=ApprovalState(status="approved", reviewer="lead"),
    )

    # Verify independent skip flags on ExecutionStartRequest
    req_default = ExecutionStartRequest(planning_result=planning, jira_issue_key="CP-50", async_execution=False)
    assert req_default.skip_testing is False
    assert req_default.skip_validation is False
    assert req_default.skip_testing_and_validation is False

    req_val_only_skip = ExecutionStartRequest(
        planning_result=planning,
        jira_issue_key="CP-50",
        skip_testing=False,
        skip_validation=True,
        async_execution=False,
    )
    assert req_val_only_skip.skip_testing is False
    assert req_val_only_skip.skip_validation is True
    assert req_val_only_skip.skip_testing_and_validation is False

    # Case A: Generated test initially has syntax error -> routed to test_case_agent -> fixed -> re-tested & PASSES!
    # Also tests independent skip_validation=True while Testing Agent runs automatically by default!
    tc_calls: list[list[str] | None] = []
    coding_calls: list[list[str] | None] = []

    def _coding_runner(**kwargs):
        coding_calls.append(kwargs.get("correction_feedback"))
        ws = Path(kwargs["workspace_path"])
        target = ws / "petclinic" / "models.py"
        text = target.read_text(encoding="utf-8")
        if "def display_label" not in text:
            target.write_text(text + "\n\ndef display_label(name: str) -> str:\n    return name.strip()\n", encoding="utf-8")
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
        fb = kwargs.get("correction_feedback")
        tc_calls.append(fb)
        ws = Path(kwargs["workspace_path"])
        tfile = ws / "tests" / "test_cp50_generated.py"
        if not fb:
            # First attempt introduces a syntax error -> must route to test_case_agent!
            tfile.write_text("def test_display_label(:\n    assert True\n", encoding="utf-8")
        else:
            # Correction fixes syntax error!
            tfile.write_text(
                "from petclinic.models import display_label\n\n"
                "def test_display_label():\n"
                "    assert display_label(' Max ') == 'Max'\n",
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
            created_files=["tests/test_cp50_generated.py"],
            requirement_mapping={"AC1": ["tests/test_cp50_generated.py"]},
            test_framework="pytest",
        )

    def _review_runner(**kwargs):
        return PRReviewRecord(
            review_id="rev-1",
            reviewed_commit_sha=kwargs["head_commit_sha"],
            verdict="approve",
            summary="Looks good",
            findings=[],
            confirmed_count=0,
            unverified_count=0,
        )

    journal = ExecutionJournal(db_path=tmp_path / "journal.sqlite3")
    git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "worktrees")
    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_svc,
        coding_runner=_coding_runner,
        testcase_runner=_testcase_runner,
        testing_runner=run_testing_agent,
        review_runner=_review_runner,
    )

    run_ok, created = orch.start_execution(
        ExecutionStartRequest(
            planning_result=planning,
            jira_issue_key="CP-50",
            target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
            skip_testing=False,
            skip_validation=True,
            max_correction_attempts=2,
            async_execution=False,
        )
    )
    assert created is True
    # Test Case Agent was invoked twice (initial + correction), Coding Agent only once (NOT wrongly routed!)
    assert len(tc_calls) == 2
    assert len(coding_calls) == 1
    assert run_ok.testing_evidence is not None
    assert run_ok.testing_evidence.execution_status == "passed"
    assert run_ok.testing_evidence.evidence_verified is True
    assert run_ok.testing_evidence.generated_tests_executed == 1
    assert run_ok.testing_evidence.regression_tests_total == 3
    assert run_ok.testing_evidence.total_tests == 4
    stage_map = {s.stage: s.status for s in run_ok.stages}
    assert stage_map[ExecutionStageName.TESTING_AGENT] == ExecutionStageStatus.COMPLETED
    assert stage_map[ExecutionStageName.VALIDATION_AGENT] == ExecutionStageStatus.SKIPPED
    assert len(run_ok.commits) == 1

    # Case B: Retry exhaustion blocks downstream Git Commit (Scenarios 17 & 21)
    def _always_broken_tc(**kwargs):
        ws = Path(kwargs["workspace_path"])
        (ws / "tests" / "test_always_bad.py").write_text("def test_bad(:\n    assert True\n", encoding="utf-8")
        now = utc_now_iso()
        return AgentWorkOutput(
            agent_name="test_case_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=now,
            completed_at=now,
            duration_seconds=0.05,
            created_files=["tests/test_always_bad.py"],
            test_framework="pytest",
        )

    orch_fail = ExecutionOrchestrator(
        journal=journal,
        git_service=git_svc,
        coding_runner=_coding_runner,
        testcase_runner=_always_broken_tc,
        testing_runner=run_testing_agent,
        review_runner=_review_runner,
    )
    run_blocked, _ = orch_fail.start_execution(
        ExecutionStartRequest(
            planning_result=planning,
            jira_issue_key="CP-51",
            target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
            skip_testing=False,
            skip_validation=False,
            max_correction_attempts=1,
            async_execution=False,
        )
    )
    assert run_blocked.status.value == "blocked"
    assert len(run_blocked.correction_history) == 1
    # Downstream Git Commit MUST NOT execute when Testing Agent fails!
    assert len(run_blocked.commits) == 0
    blocked_stages = {s.stage: s.status for s in run_blocked.stages}
    assert blocked_stages[ExecutionStageName.TESTING_AGENT] == ExecutionStageStatus.FAILED
    assert blocked_stages[ExecutionStageName.GIT_COMMIT] == ExecutionStageStatus.PENDING

    # Case C: Prior paused diagnostic run (skip_testing=True) is NEVER silently returned when user retries with Testing enabled!
    from coding_agent.core.errors import GovernanceViolationError

    skipped_run, created_skip = orch.start_execution(
        ExecutionStartRequest(
            planning_result=planning,
            jira_issue_key="CP-52",
            target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
            skip_testing=True,
            skip_validation=True,
            async_execution=False,
        )
    )
    assert created_skip is True
    assert skipped_run.status.value == "awaiting_human_approval"
    assert skipped_run.skip_testing is True

    # Retrying with skip_testing=False WITHOUT supersede_skipped_run must NOT return the old skipped run
    with pytest.raises(GovernanceViolationError, match=skipped_run.run_id):
        orch.start_execution(
            ExecutionStartRequest(
                planning_result=planning,
                jira_issue_key="CP-52",
                target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
                skip_testing=False,
                skip_validation=False,
                supersede_skipped_run=False,
                async_execution=False,
            )
        )

    # Retrying with supersede_skipped_run=True cancels the old skipped run and executes Testing Agent cleanly!
    fresh_run, created_fresh = orch.start_execution(
        ExecutionStartRequest(
            planning_result=planning,
            jira_issue_key="CP-52",
            target_repo=TargetRepoConfig(local_path=str(repo_dir), base_branch="main", test_runner="pytest"),
            skip_testing=False,
            skip_validation=False,
            supersede_skipped_run=True,
            max_correction_attempts=2,
            async_execution=False,
        )
    )
    assert created_fresh is True
    assert fresh_run.run_id != skipped_run.run_id
    assert fresh_run.skip_testing is False
    assert fresh_run.testing_evidence is not None
    assert fresh_run.testing_evidence.execution_status == "passed"
    fresh_stage_map = {s.stage: s.status for s in fresh_run.stages}
    assert fresh_stage_map[ExecutionStageName.TESTING_AGENT] == ExecutionStageStatus.COMPLETED
    # Old skipped run is preserved as cancelled for audit traceability
    old_reloaded = journal.get_run(skipped_run.run_id)
    assert old_reloaded is not None
    assert old_reloaded.status.value == "cancelled"


def test_baseline_failure_separation_passes_preexisting_and_catches_new_regression(tmp_path: Path):
    """Pre-existing failures on unmodified base_commit_sha are transparently separated while new regressions still fail."""
    from coding_agent.config import settings
    from coding_agent.schemas.execution import ExecutionRunRecord

    assert settings.max_correction_attempts >= 3
    assert ExecutionRunRecord.model_fields["max_correction_attempts"].default >= 3

    repo_dir = tmp_path / "baseline_repo"
    (repo_dir / "tests").mkdir(parents=True)
    (repo_dir / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n", encoding="utf-8")
    (repo_dir / "tests" / "test_ok.py").write_text(
        "def test_existing_feature():\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_baseline_broken.py").write_text(
        "def test_already_broken_on_main():\n    assert False, 'pre-existing baseline bug'\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base commit with pre-existing broken test"], cwd=str(repo_dir), check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Create isolated feature worktree and add a passing generated test
    feature_ws = tmp_path / "feature_ws"
    subprocess.run(
        ["git", "worktree", "add", "-b", "feature/CP-99", str(feature_ws), base_sha],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    try:
        (feature_ws / "tests" / "test_cp99_gen.py").write_text(
            "def test_cp99_requirement():\n    assert '9876543210'.isdigit()\n",
            encoding="utf-8",
        )

        # Run 1: Generated test passes, only pre-existing baseline failure fails -> PASSES with transparent baseline list!
        ev_pass = run_testing_agent(
            workspace_path=feature_ws,
            generated_test_files=["tests/test_cp99_gen.py"],
            preferred_runner="pytest",
            testing_mode="full",
            jira_issue_key="CP-99",
            execution_id="exec-base-pass",
            base_commit_sha=base_sha,
            target_repo_path=repo_dir,
        )
        assert ev_pass.execution_status == "passed"
        assert ev_pass.evidence_verified is True
        assert ev_pass.generated_tests_executed == 1
        assert ev_pass.generated_tests_passed == 1
        assert ev_pass.failed_tests == 0
        assert ev_pass.new_regression_failures == 0
        assert len(ev_pass.preexisting_baseline_failures) == 1
        assert "test_already_broken_on_main" in ev_pass.preexisting_baseline_failures[0]
        assert ev_pass.failure_details == []

        # Run 2: Introduce a REAL regression in test_ok.py -> MUST FAIL with ONLY the new regression in failure_details!
        (feature_ws / "tests" / "test_ok.py").write_text(
            "def test_existing_feature():\n    assert 2 + 2 == 5, 'new CP-99 regression'\n",
            encoding="utf-8",
        )
        ev_reg = run_testing_agent(
            workspace_path=feature_ws,
            generated_test_files=["tests/test_cp99_gen.py"],
            preferred_runner="pytest",
            testing_mode="full",
            jira_issue_key="CP-99",
            execution_id="exec-base-reg",
            base_commit_sha=base_sha,
            target_repo_path=repo_dir,
        )
        assert ev_reg.execution_status == "failed"
        assert ev_reg.new_regression_failures == 1
        assert ev_reg.failed_tests == 1
        assert len(ev_reg.preexisting_baseline_failures) == 1
        assert any("test_existing_feature" in d for d in ev_reg.failure_details)
        assert not any("test_already_broken_on_main" in d for d in ev_reg.failure_details)
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(feature_ws)],
            cwd=str(repo_dir),
            check=False,
            capture_output=True,
        )
