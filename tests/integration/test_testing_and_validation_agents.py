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
