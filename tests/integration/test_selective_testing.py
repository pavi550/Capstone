from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from coding_agent.agents.testing_executor import run_testing_agent, select_tests_for_execution
from coding_agent.config import REPO_ROOT, settings
from coding_agent.core.execution_journal import ExecutionJournal
from coding_agent.core.logging_config import configure_logging, flush_all_logs, shutdown_logging
from coding_agent.graph.execution_orchestrator import ExecutionOrchestrator
from coding_agent.integrations.target_git_service import TargetGitService
from coding_agent.main import app
from coding_agent.schemas.execution import (
    AgentWorkOutput,
    ExecutionCancelAndRestartRequest,
    ExecutionResumeRequest,
    ExecutionRunRecord,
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


def _create_multi_module_python_repo(tmp_path: Path, name: str = "py_selective_repo") -> Path:
    repo = tmp_path / name
    (repo / "app").mkdir(parents=True)
    (repo / "tests" / "integration").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n", encoding="utf-8")
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "owner.py").write_text(
        "def normalize_phone(phone: str) -> str:\n    return phone.strip()\n",
        encoding="utf-8",
    )
    (repo / "app" / "vet.py").write_text(
        "def vet_label(name: str) -> str:\n    return f'Dr. {name}'\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_owner.py").write_text(
        "from app.owner import normalize_phone\n\ndef test_owner_phone():\n    assert normalize_phone(' 123 ') == '123'\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_vet.py").write_text(
        "from app.vet import vet_label\n\ndef test_vet_label():\n    assert vet_label('Lee') == 'Dr. Lee'\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_smoke_health.py").write_text(
        "def test_smoke_ok():\n    assert True\n",
        encoding="utf-8",
    )
    (repo / "tests" / "integration" / "test_owner_integration.py").write_text(
        "from app.owner import normalize_phone\n\ndef test_owner_integration_flow():\n    assert normalize_phone('9876543210').isdigit()\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    return repo


def _sample_planning(jira_key: str = "CP-9") -> PlanningResult:
    req = RequirementInput(
        title=f"{jira_key}: Enforce 10-digit owner telephone validation",
        description="Validate owner telephone digits.",
        acceptance_criteria=["AC1: Owner telephone validates 10 digits."],
        testing_criteria=["TC1: Verify owner telephone validation passes."],
    )
    return PlanningResult(
        thread_id=f"thread-{jira_key.lower()}",
        requirement=req,
        analysis=RequirementAnalysis(
            summary="Validate owner telephone.",
            functional_requirements=["Validate 10-digit telephone"],
            non_functional_requirements=[],
            ambiguities=[],
            assumptions=[],
            clarification_questions=[],
        ),
        breakdown=TaskBreakdown(
            tasks=[DevelopmentTask(task_id="T1", title="Update owner", description="Validate phone")],
        ),
        plan=ImplementationPlan(
            technical_approach="Update app/owner.py and add generated test.",
            architecture_changes=[],
            implementation_steps=["Update owner.py", "Add test"],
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


def test_default_basic_standard_full_and_high_risk_broadening(tmp_path: Path):
    """TC01-TC06, TC09, TC14: Defaults, generated inclusion, related unit/integration/full selection, high-risk broadening."""
    # TC01: Default mode is BASIC everywhere
    assert settings.testing_mode == "basic"
    assert ExecutionRunRecord.model_fields["testing_mode"].default == "basic"
    assert ExecutionStartRequest.model_fields["testing_mode"].default == "basic"

    repo = _create_multi_module_python_repo(tmp_path)
    (repo / "tests" / "test_cp9_gen.py").write_text(
        "from app.owner import normalize_phone\n\ndef test_cp9_generated():\n    assert normalize_phone('9876543210') == '9876543210'\n",
        encoding="utf-8",
    )

    # TC02, TC03, TC04: BASIC selects generated + related unit (test_owner.py) + smoke, excludes unrelated test_vet.py & integration!
    m_basic = select_tests_for_execution(
        workspace=repo,
        adapter="pytest",
        testing_mode="basic",
        modified_files=["app/owner.py", "tests/test_cp9_gen.py"],
        generated_test_files=["tests/test_cp9_gen.py"],
    )
    sel_basic = {e.test_id for e in m_basic.selected_tests}
    assert "tests/test_cp9_gen.py" in sel_basic
    assert "tests/test_owner.py" in sel_basic
    assert "tests/test_smoke_health.py" in sel_basic
    assert "tests/test_vet.py" not in sel_basic
    assert "tests/integration/test_owner_integration.py" not in sel_basic
    assert "tests/test_vet.py" in m_basic.not_selected_tests

    # TC09: Execute pytest in BASIC mode -> only selected files run, not_selected tracked separately from skipped
    ev_basic = run_testing_agent(
        workspace_path=repo,
        generated_test_files=["tests/test_cp9_gen.py"],
        preferred_runner="pytest",
        testing_mode="basic",
        modified_files=["app/owner.py", "tests/test_cp9_gen.py"],
        jira_issue_key="CP-9",
        execution_id="exec-sel-basic",
    )
    assert ev_basic.execution_status == "passed"
    assert ev_basic.testing_mode == "basic"
    assert ev_basic.effective_testing_mode == "basic"
    assert ev_basic.is_full_regression is False
    assert ev_basic.total_tests == 3  # test_cp9_gen + test_owner + test_smoke_health
    assert ev_basic.not_selected_test_count == 2  # test_vet + test_owner_integration
    assert ev_basic.skipped_tests == 0
    assert "tests/test_vet.py" not in ev_basic.test_command

    # TC05: STANDARD includes related integration tests too!
    m_std = select_tests_for_execution(
        workspace=repo,
        adapter="pytest",
        testing_mode="standard",
        modified_files=["app/owner.py", "tests/test_cp9_gen.py"],
        generated_test_files=["tests/test_cp9_gen.py"],
    )
    sel_std = {e.test_id for e in m_std.selected_tests}
    assert "tests/integration/test_owner_integration.py" in sel_std
    assert "tests/test_vet.py" not in sel_std

    # TC06: FULL executes complete suite (all 5 test files)
    ev_full = run_testing_agent(
        workspace_path=repo,
        generated_test_files=["tests/test_cp9_gen.py"],
        preferred_runner="pytest",
        testing_mode="full",
        modified_files=["app/owner.py", "tests/test_cp9_gen.py"],
        jira_issue_key="CP-9",
        execution_id="exec-sel-full",
    )
    assert ev_full.execution_status == "passed"
    assert ev_full.is_full_regression is True
    assert ev_full.total_tests == 5
    assert ev_full.not_selected_test_count == 0

    # TC14: Shared / config / build changes automatically broaden scope
    m_risk_cfg = select_tests_for_execution(
        workspace=repo,
        adapter="pytest",
        testing_mode="basic",
        modified_files=["app/security_auth.py", "app/owner.py"],
        generated_test_files=["tests/test_cp9_gen.py"],
    )
    assert m_risk_cfg.broadened is True
    assert m_risk_cfg.effective_mode == "standard"
    assert len(m_risk_cfg.broadening_reasons) >= 1

    m_risk_build = select_tests_for_execution(
        workspace=repo,
        adapter="pytest",
        testing_mode="basic",
        modified_files=["pyproject.toml", "app/owner.py"],
        generated_test_files=["tests/test_cp9_gen.py"],
    )
    assert m_risk_build.broadened is True
    assert m_risk_build.effective_mode == "full"


def test_maven_and_gradle_selective_commands_and_spring_petclinic_selection(tmp_path: Path):
    """TC07, TC08: Deterministic Java selection & selective Maven (-Dtest=...) and Gradle (--tests ...) command generation."""
    spring_repo = REPO_ROOT / "repos" / "spring-petclinic"
    if not spring_repo.is_dir():
        pytest.skip("repos/spring-petclinic not present")

    # Verify deterministic selection on real Spring PetClinic structure without mutating it
    m_maven_basic = select_tests_for_execution(
        workspace=spring_repo,
        adapter="maven",
        testing_mode="basic",
        modified_files=["src/main/java/org/springframework/samples/petclinic/owner/Owner.java"],
        generated_test_files=[],
    )
    sel_ids = {e.test_id for e in m_maven_basic.selected_tests}
    assert "org.springframework.samples.petclinic.owner.OwnerTests" in sel_ids
    assert "org.springframework.samples.petclinic.owner.OwnerControllerTests" in sel_ids
    # Unrelated tests excluded in BASIC mode!
    assert "org.springframework.samples.petclinic.vet.VetTests" not in sel_ids
    assert "org.springframework.samples.petclinic.system.I18nPropertiesSyncTest" not in sel_ids
    assert len(m_maven_basic.not_selected_tests) >= 10

    # STANDARD mode adds related integration / sibling owner & service tests
    m_maven_std = select_tests_for_execution(
        workspace=spring_repo,
        adapter="maven",
        testing_mode="standard",
        modified_files=["src/main/java/org/springframework/samples/petclinic/owner/Owner.java"],
        generated_test_files=[],
    )
    std_ids = {e.test_id for e in m_maven_std.selected_tests}
    assert len(std_ids) > len(sel_ids)
    assert "org.springframework.samples.petclinic.service.ClinicServiceTests" in std_ids

    # Verify Maven selective -Dtest=... command execution (mocking subprocess for fast deterministic assertion)
    mvn_ws = tmp_path / "mvn_ws"
    (mvn_ws / "src" / "test" / "java" / "com" / "demo").mkdir(parents=True)
    (mvn_ws / "pom.xml").write_text("<project><properties><java.version>17</java.version></properties></project>", encoding="utf-8")
    (mvn_ws / "mvnw.cmd").write_text("@echo off\n", encoding="utf-8")
    (mvn_ws / "mvnw").write_text("#!/bin/sh\n", encoding="utf-8")
    (mvn_ws / "src" / "test" / "java" / "com" / "demo" / "OwnerTests.java").write_text(
        "package com.demo;\nclass OwnerTests { @Test void ok() {} }\n", encoding="utf-8"
    )
    (mvn_ws / "src" / "test" / "java" / "com" / "demo" / "VetTests.java").write_text(
        "package com.demo;\nclass VetTests { @Test void ok() {} }\n", encoding="utf-8"
    )
    captured_cmds: list[list[str]] = []

    def _fake_mvn_run(cmd, cwd, **kwargs):
        captured_cmds.append(list(cmd))
        sf = Path(cwd) / "target" / "surefire-reports"
        sf.mkdir(parents=True, exist_ok=True)
        (sf / "TEST-com.demo.OwnerTests.xml").write_text(
            '<testsuite name="com.demo.OwnerTests" tests="1" failures="0" errors="0" skipped="0">'
            '<testcase classname="com.demo.OwnerTests" name="ok" time="0.01"/></testsuite>',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, "Tests run: 1", "")

    with (
        patch("coding_agent.agents.testing_executor._resolve_java_home", return_value=Path("C:/jdk17")),
        patch("coding_agent.agents.testing_executor._get_java_major_version", return_value=(17, "openjdk 17")),
        patch("coding_agent.agents.testing_executor._run_with_transient_retry", side_effect=_fake_mvn_run),
    ):
        ev_mvn = run_testing_agent(
            workspace_path=mvn_ws,
            generated_test_files=[],
            preferred_runner="maven",
            testing_mode="basic",
            modified_files=["src/main/java/com/demo/Owner.java"],
        )
    assert ev_mvn.execution_status == "passed"
    assert any("-Dtest=com.demo.OwnerTests" in arg for cmd in captured_cmds for arg in cmd)
    assert not any("VetTests" in arg for cmd in captured_cmds for arg in cmd)

    # TC08: Gradle selective --tests command
    gr_ws = tmp_path / "gr_ws"
    (gr_ws / "src" / "test" / "java" / "com" / "demo").mkdir(parents=True)
    (gr_ws / "build.gradle").write_text("plugins { id 'java' }\n", encoding="utf-8")
    (gr_ws / "gradlew.bat").write_text("@echo off\n", encoding="utf-8")
    (gr_ws / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
    (gr_ws / "src" / "test" / "java" / "com" / "demo" / "OwnerTests.java").write_text(
        "package com.demo;\nclass OwnerTests { @Test void ok() {} }\n", encoding="utf-8"
    )
    (gr_ws / "src" / "test" / "java" / "com" / "demo" / "VetTests.java").write_text(
        "package com.demo;\nclass VetTests { @Test void ok() {} }\n", encoding="utf-8"
    )
    gradle_cmds: list[list[str]] = []

    def _fake_gradle_run(cmd, cwd, **kwargs):
        gradle_cmds.append(list(cmd))
        tr = Path(cwd) / "build" / "test-results" / "test"
        tr.mkdir(parents=True, exist_ok=True)
        (tr / "TEST-com.demo.OwnerTests.xml").write_text(
            '<testsuite name="com.demo.OwnerTests" tests="1" failures="0" errors="0" skipped="0">'
            '<testcase classname="com.demo.OwnerTests" name="ok" time="0.01"/></testsuite>',
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, "BUILD SUCCESSFUL", "")

    with (
        patch("coding_agent.agents.testing_executor._resolve_java_home", return_value=Path("C:/jdk17")),
        patch("coding_agent.agents.testing_executor._get_java_major_version", return_value=(17, "openjdk 17")),
        patch("coding_agent.agents.testing_executor._run_with_transient_retry", side_effect=_fake_gradle_run),
    ):
        ev_gr = run_testing_agent(
            workspace_path=gr_ws,
            generated_test_files=[],
            preferred_runner="gradle",
            testing_mode="basic",
            modified_files=["src/main/java/com/demo/Owner.java"],
        )
    assert ev_gr.execution_status == "passed"
    assert any("--tests" in cmd and "com.demo.OwnerTests" in cmd for cmd in gradle_cmds)
    assert not any("VetTests" in arg for cmd in gradle_cmds for arg in cmd)


def test_orchestrator_correction_resume_fresh_ci_logs_and_ui(tmp_path: Path, monkeypatch):
    """TC10, TC11, TC12, TC13, TC15, TC16, TC17, TC18: Correction retesting, Resume mode, Cancel & Start Fresh manifest, stale/missing gates, logs, and Streamlit UI."""
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    configure_logging(service_name="orchestrator", log_dir=log_dir, level="INFO", console_enabled=False, force=True)
    try:
        repo = _create_multi_module_python_repo(tmp_path)
        journal = ExecutionJournal(tmp_path / "journal.sqlite3")
        git_service = TargetGitService(journal=journal, workspace_root=tmp_path / "exec_ws")
        coding_calls = {"n": 0}

        def _coding_runner(**kwargs):
            coding_calls["n"] += 1
            ws = Path(kwargs["workspace_path"])
            fb = kwargs.get("correction_feedback")
            if not fb:
                # First attempt breaks normalize_phone so TC10 triggers focused correction & retesting!
                (ws / "app" / "owner.py").write_text(
                    "def normalize_phone(phone: str) -> str:\n    return 'BROKEN'\n",
                    encoding="utf-8",
                )
            else:
                (ws / "app" / "owner.py").write_text(
                    "def normalize_phone(phone: str) -> str:\n    return phone.strip()\n",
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

        def _testcase_runner(**kwargs):
            ws = Path(kwargs["workspace_path"])
            (ws / "tests" / "test_cp9_generated.py").write_text(
                "from app.owner import normalize_phone\n\n"
                "def test_cp9_valid_phone():\n"
                "    assert normalize_phone('9876543210') == '9876543210'\n",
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
                created_files=["tests/test_cp9_generated.py"],
                test_framework="pytest",
                requirement_mapping={"AC1": ["tests/test_cp9_generated.py"]},
            )

        def _review_runner(**kwargs):
            return PRReviewRecord(
                review_id="rev-sel-1",
                reviewed_commit_sha=kwargs["head_commit_sha"],
                summary="Looks good.",
                verdict="approve",
                findings=[],
            )

        orch = ExecutionOrchestrator(
            journal=journal,
            git_service=git_service,
            coding_runner=_coding_runner,
            testcase_runner=_testcase_runner,
            review_runner=_review_runner,
        )
        planning = _sample_planning("CP-9")

        # Run in STANDARD mode -> first test fails -> TC10 focused correction -> passes in STANDARD mode -> mandatory CI enforced (TC16)
        run, _ = orch.start_execution(
            ExecutionStartRequest(
                planning_result=planning,
                jira_issue_key="CP-9",
                target_repo=TargetRepoConfig(local_path=str(repo), base_branch="main", test_runner="pytest"),
                testing_mode="standard",
                async_execution=False,
            )
        )
        assert run.testing_mode == "standard"
        assert run.testing_evidence is not None
        assert run.testing_evidence.execution_status == "passed"
        assert run.testing_evidence.effective_testing_mode == "standard"
        assert run.testing_evidence.is_full_regression is False
        assert len(run.correction_history) == 1
        assert run.metrics.first_pass_test_success is False
        assert run.metrics.final_test_success is True
        assert run.metrics.correction_testing_seconds > 0.0
        assert run.ci_record is not None
        assert run.ci_record.mandatory_passed is True
        assert run.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL

        # TC18: Verify selective test decisions written to centralized execution testing log
        flush_all_logs()
        tlog = log_dir / "executions" / "CP-9" / run.run_id / "testing.log"
        assert tlog.is_file()
        tlog_text = tlog.read_text(encoding="utf-8")
        assert "Test selection completed" in tlog_text
        assert "mode=standard" in tlog_text

        # TC11: Resume preserves persisted testing_mode ('standard')
        run.status = ExecutionRunStatus.INTERRUPTED
        for st in run.stages:
            if st.stage == ExecutionStageName.TESTING_AGENT:
                st.status = ExecutionStageStatus.INTERRUPTED
        journal.save_run(run)
        resumed = orch.resume_execution(run.run_id, ExecutionResumeRequest(async_execution=False))
        assert resumed.run_id == run.run_id
        assert resumed.testing_mode == "standard"
        assert resumed.testing_evidence is not None
        assert resumed.testing_evidence.effective_testing_mode == "standard"

        # Optional Run Full Regression endpoint executes FULL suite on same run_id
        client = TestClient(app)
        with patch("coding_agent.api.execution_routes.get_execution_orchestrator", return_value=orch):
            r_full = client.post(
                f"/executions/{run.run_id}/run-full-regression",
                json={"operator": "praveen", "async_execution": False},
            )
        assert r_full.status_code == 200
        full_data = r_full.json()
        assert full_data["testing_evidence"]["is_full_regression"] is True
        assert full_data["testing_evidence"]["total_tests"] == 5

        # TC12: Cancel & Start Fresh generates a brand-new manifest and fresh run_id
        fresh_resp = orch.cancel_and_start_fresh(
            run.run_id,
            ExecutionCancelAndRestartRequest(
                testing_mode="basic",
                skip_testing=False,
                skip_validation=False,
                async_execution=False,
            ),
        )
        assert fresh_resp.new_run_id != run.run_id
        assert fresh_resp.new_run.testing_mode == "basic"
        assert fresh_resp.new_run.test_selection_manifest is not None
        assert fresh_resp.new_run.test_selection_manifest.testing_mode == "basic"
        assert "tests/test_vet.py" in fresh_resp.new_run.test_selection_manifest.not_selected_tests

        # TC13 & TC17: Stale report and missing mandatory generated tests cannot satisfy testing gates
        stale_ws = tmp_path / "stale_ws"
        shutil.copytree(REPO_ROOT / "repos" / "petclinic-python", stale_ws, ignore=shutil.ignore_patterns(".git"))
        (stale_ws / "tests" / "test_missing_gen.py").write_text("# empty file with no tests\n", encoding="utf-8")
        ev_missing = run_testing_agent(
            workspace_path=stale_ws,
            generated_test_files=["tests/test_missing_gen.py"],
            preferred_runner="pytest",
            testing_mode="basic",
        )
        assert ev_missing.execution_status != "passed"
        assert ev_missing.evidence_verified is False

        # TC15: Streamlit renders Testing Mode selector in Stage 3 and selective metrics + Run Full Regression in Stage 5
        from streamlit.testing.v1 import AppTest

        at = AppTest.from_file(str(REPO_ROOT / "ui" / "app.py"), default_timeout=30)
        at.session_state["planning_result"] = planning.model_dump(mode="json")
        at.session_state["active_execution_run"] = fresh_resp.new_run.model_dump(mode="json")
        at.session_state["active_stage"] = "testing"
        at.session_state["stage_user_selected"] = True
        at.run(timeout=30)
        assert not at.exception
        metric_labels = [m.label for m in at.metric]
        assert "Selected units" in metric_labels
        assert "Not selected" in metric_labels
        assert "Skipped (runner)" in metric_labels
        assert f"run_full_regression_{fresh_resp.new_run_id}" in [b.key for b in at.button]
    finally:
        shutdown_logging()


def test_real_selective_vs_full_timing_on_python_petclinic(tmp_path: Path):
    """Live pytest BASIC vs STANDARD vs FULL execution timing on isolated Python PetClinic copy."""
    py_src = REPO_ROOT / "repos" / "petclinic-python"
    if not py_src.is_dir():
        pytest.skip("repos/petclinic-python not present")

    ws = tmp_path / "petclinic_py_bench"
    shutil.copytree(
        py_src,
        ws,
        ignore=shutil.ignore_patterns(".git", ".pytest_cache", "__pycache__", ".sdlc_artifacts"),
    )
    # Add an unrelated domain test module and a generated test to measure real BASIC vs FULL selectivity
    (ws / "tests" / "test_unrelated_billing.py").write_text(
        "def test_billing_a():\n    assert 10 * 2 == 20\n\ndef test_billing_b():\n    assert 30 + 5 == 35\n",
        encoding="utf-8",
    )
    (ws / "tests" / "test_cp9_models_gen.py").write_text(
        "from petclinic.models import Owner\n\ndef test_cp9_owner_smoke():\n    o = Owner(first_name='Ann', last_name='Lee', address='1 Main', city='NY', telephone='9876543210', owner_id=1)\n    assert o.telephone == '9876543210'\n",
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    ev_basic = run_testing_agent(
        workspace_path=ws,
        generated_test_files=["tests/test_cp9_models_gen.py"],
        preferred_runner="pytest",
        testing_mode="basic",
        modified_files=["petclinic/models.py", "tests/test_cp9_models_gen.py"],
        jira_issue_key="CP-9",
        execution_id="bench-py-basic",
    )
    basic_secs = round(time.perf_counter() - t0, 3)

    t1 = time.perf_counter()
    ev_full = run_testing_agent(
        workspace_path=ws,
        generated_test_files=["tests/test_cp9_models_gen.py"],
        preferred_runner="pytest",
        testing_mode="full",
        modified_files=["petclinic/models.py", "tests/test_cp9_models_gen.py"],
        jira_issue_key="CP-9",
        execution_id="bench-py-full",
    )
    full_secs = round(time.perf_counter() - t1, 3)

    assert ev_basic.execution_status == "passed"
    assert ev_basic.effective_testing_mode == "basic"
    assert ev_basic.is_full_regression is False
    assert ev_basic.not_selected_test_count >= 1
    assert "tests/test_unrelated_billing.py" in ev_basic.not_selected_test_identifiers
    assert ev_basic.total_tests < ev_full.total_tests

    assert ev_full.execution_status == "passed"
    assert ev_full.is_full_regression is True
    assert ev_full.not_selected_test_count == 0
    assert basic_secs > 0 and full_secs > 0
