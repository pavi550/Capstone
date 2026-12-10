from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from coding_agent.config import REPO_ROOT, settings
from coding_agent.core.execution_journal import ExecutionJournal
from coding_agent.core.ui_status import (
    compute_workflow_progress,
    evaluate_final_approval_prerequisites,
    render_status_pill_html,
    status_style,
)
from coding_agent.graph.execution_orchestrator import ExecutionOrchestrator
from coding_agent.integrations.github_pr_service import (
    GitHubPRService,
    build_pull_request_body,
    classify_ci_failure,
    evaluate_ci_check_records,
)
from coding_agent.integrations.target_git_service import TargetGitService
from coding_agent.main import app
from coding_agent.schemas.execution import (
    AgentWorkOutput,
    CICheckRecord,
    CIRunRecord,
    ExecutionAuthorization,
    ExecutionRunStatus,
    ExecutionStageName,
    ExecutionStageStatus,
    ExecutionStartRequest,
    PRReviewRecord,
    PullRequestRecord,
    TargetRepoConfig,
    compute_plan_digest,
    utc_now_iso,
)
from coding_agent.schemas.planning import (
    ApprovalState,
    DevelopmentTask,
    ExecutionMetrics,
    ImplementationPlan,
    JiraTicketRef,
    PlanningResult,
    RequirementAnalysis,
    RequirementInput,
    TaskBreakdown,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_standalone_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "app_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _approved_plan(jira_key: str = "CP-7") -> PlanningResult:
    return PlanningResult(
        requirement=RequirementInput(
            title=f"{jira_key}: Add subtract helper",
            description="Implement subtract(a, b) with tests.",
            acceptance_criteria=["subtract(5, 3) returns 2"],
            testing_criteria=["Unit test for subtract"],
        ),
        jira_ticket=JiraTicketRef(key=jira_key, url=f"https://example.atlassian.net/browse/{jira_key}", created=False),
        analysis=RequirementAnalysis(
            summary="Add subtract function.",
            functional_requirements=["subtract(a, b)"],
            non_functional_requirements=[],
            ambiguities=[],
            assumptions=[],
            clarification_questions=[],
            testing_requirements=["test subtract"],
            testing_gaps=[],
        ),
        breakdown=TaskBreakdown(
            tasks=[DevelopmentTask(task_id="T1", title="Add subtract", description="Add subtract", dependencies=[])]
        ),
        plan=ImplementationPlan(
            technical_approach="Add subtract to calc.py",
            architecture_changes=[],
            implementation_steps=["Add subtract function"],
            testing_strategy=["Run pytest"],
            security_considerations=[],
            risks=[],
        ),
        execution_metrics=ExecutionMetrics(
            total_execution_seconds=1.5,
            requirement_analysis_seconds=0.4,
            task_breakdown_seconds=0.5,
            implementation_planning_seconds=0.6,
        ),
        thread_id="thread-cp7",
        approval=ApprovalState(status="approved", reviewer="lead"),
    )


def test_status_colour_convention_and_ci_evaluation_rules():
    assert status_style("completed")[0] == "#16A34A"
    assert status_style("passed")[0] == "#16A34A"
    assert status_style("running")[0] == "#2563EB"
    assert status_style("awaiting_human_approval")[0] == "#D97706"
    assert status_style("retrying")[0] == "#D97706"
    assert status_style("failed")[0] == "#DC2626"
    assert status_style("blocked")[0] == "#DC2626"
    assert status_style("cancelled")[0] == "#9333EA"
    assert status_style("pending")[0] == "#9CA3AF"
    pill = render_status_pill_html("passed")
    assert "#16A34A" in pill and "PASSED" in pill

    # Missing mandatory check blocks CI gate; older commit SHA ignored
    ci = evaluate_ci_check_records(
        checks=[
            CICheckRecord(check_name="build", status="completed", conclusion="success", commit_sha="newsha"),
            CICheckRecord(check_name="unit-tests", status="completed", conclusion="success", commit_sha="oldsha"),
        ],
        commit_sha="newsha",
        required_check_names=["build", "unit-tests"],
    )
    assert ci.mandatory_passed is False
    assert ci.missing_mandatory_checks == ["unit-tests"]

    # Skipped mandatory check fails unless explicitly permitted
    ci_skip_fail = evaluate_ci_check_records(
        checks=[CICheckRecord(check_name="security-scan", status="completed", conclusion="skipped", commit_sha="sha1")],
        commit_sha="sha1",
        required_check_names=["security-scan"],
    )
    assert ci_skip_fail.mandatory_passed is False

    ci_skip_ok = evaluate_ci_check_records(
        checks=[CICheckRecord(check_name="security-scan", status="completed", conclusion="skipped", commit_sha="sha1")],
        commit_sha="sha1",
        required_check_names=["security-scan"],
        permitted_skipped_checks=["security-scan"],
    )
    assert ci_skip_ok.mandatory_passed is True

    # Failure classification separates infra/auth errors from coding defects
    infra_cls, _ = classify_ci_failure(
        [CICheckRecord(check_name="ci", status="completed", conclusion="failure", failure_summary="503 Service Unavailable")]
    )
    assert infra_cls == "infrastructure_error"


def test_mandatory_ci_gate_blocks_review_until_ci_correction_passes_and_invalidates_old_ci(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    repo = _init_standalone_repo(tmp_path)
    journal = ExecutionJournal(tmp_path / "journal.sqlite3")
    git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "ws")

    monkeypatch.setattr(settings, "allow_remote_git_push", False)
    monkeypatch.setattr(settings, "allow_github_pr_creation", True)
    monkeypatch.setattr(settings, "ci_poll_interval_seconds", 0.1)

    observed_mid_parallel: dict[str, str] = {}
    review_commits_seen: list[str] = []
    coding_calls = {"n": 0}

    def fast_coding_runner(**kwargs) -> AgentWorkOutput:
        coding_calls["n"] += 1
        ws = Path(kwargs["workspace_path"])
        started = utc_now_iso()
        if coding_calls["n"] == 1:
            (ws / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n\n"
                "def subtract(a: int, b: int) -> int:\n    return a - b\n",
                encoding="utf-8",
            )
        else:
            (ws / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n\n"
                "def subtract(a: int, b: int) -> int:\n"
                '    """Return a minus b."""\n'
                "    return a - b\n",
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
            duration_seconds=0.02,
            modified_files=mod,
            created_files=cre,
            deleted_files=dele,
            unified_diff=diff,
            artifact_digest=digest,
            decisions=["Implemented subtract"],
            requirement_mapping={"AC1": ["calc.py"]},
            provider="sim",
            model="sim-coder",
        )

    def slower_testcase_runner(**kwargs) -> AgentWorkOutput:
        ws = Path(kwargs["workspace_path"])
        started = utc_now_iso()
        # Wait up to 3s for fast_coding_runner to persist COMPLETED in SQLite while we are still RUNNING
        deadline = time.perf_counter() + 3.0
        while time.perf_counter() < deadline:
            snap = journal.get_run(kwargs["run_id"], include_events=False)
            if snap is not None:
                for st in snap.stages:
                    if st.stage in {ExecutionStageName.CODING_AGENT, ExecutionStageName.TEST_CASE_AGENT}:
                        observed_mid_parallel[st.stage.value] = st.status.value
                if observed_mid_parallel.get("coding_agent") == ExecutionStageStatus.COMPLETED.value:
                    break
            time.sleep(0.05)
        (ws / "test_subtract.py").write_text(
            "from calc import subtract\n\n\ndef test_subtract():\n    assert subtract(5, 3) == 2\n",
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
            duration_seconds=0.18,
            modified_files=mod,
            created_files=cre,
            deleted_files=dele,
            unified_diff=diff,
            artifact_digest=digest,
            decisions=["Added subtract test"],
            requirement_mapping={"AC1": ["test_subtract.py"]},
            test_framework="pytest",
            provider="sim",
            model="sim-tester",
        )

    def review_runner(**kwargs) -> PRReviewRecord:
        review_commits_seen.append(kwargs["head_commit_sha"])
        return PRReviewRecord(
            review_id="rev-after-ci",
            reviewed_commit_sha=kwargs["head_commit_sha"],
            verdict="approve",
            summary="Clean after CI passed.",
            findings=[],
            confirmed_count=0,
            unverified_count=0,
            agreement_ratio=1.0,
            duration_seconds=0.02,
        )

    class SimulatedRemoteCIService(GitHubPRService):
        def __init__(self) -> None:
            super().__init__(token="dummy-token-for-sim")
            self.ci_calls = 0

        def create_or_update_pull_request(self, *, run, policy_enabled, user_authorized) -> PullRequestRecord:
            return PullRequestRecord(
                created=True,
                reused_existing=bool(run.pull_request and run.pull_request.created),
                pr_number=77,
                pr_url="https://github.com/org/app/pull/77",
                repository="org/app",
                title="CP-7: Add subtract helper",
                base_branch="main",
                base_commit_sha=run.branch_workspace.base_commit_sha,
                head_branch=run.branch_workspace.feature_branch,
                head_commit_sha=run.current_commit_sha or "",
                status="open",
            )

        def fetch_live_pr_state(self, *, target_cfg, pr_number):
            return {
                "pr_number": pr_number,
                "pr_url": "https://github.com/org/app/pull/77",
                "state": "open",
                "head_commit_sha": "",
                "base_commit_sha": "",
                "unified_diff": "",
                "files": [],
                "commits": [],
            }

        def inspect_ci_checks(self, *, target_cfg, head_commit_sha, **kwargs) -> CIRunRecord:
            self.ci_calls += 1
            if self.ci_calls == 1:
                # First poll: running (blue)
                return evaluate_ci_check_records(
                    checks=[
                        CICheckRecord(
                            check_name="ruff-lint",
                            workflow_name="CI",
                            status="running",
                            conclusion=None,
                            commit_sha=head_commit_sha,
                        )
                    ],
                    commit_sha=head_commit_sha,
                    required_check_names=["ruff-lint"],
                )
            if self.ci_calls == 2:
                # Commit #1 fails mandatory lint check -> triggers CI correction cycle!
                return evaluate_ci_check_records(
                    checks=[
                        CICheckRecord(
                            check_name="ruff-lint",
                            workflow_name="CI",
                            status="completed",
                            conclusion="failure",
                            commit_sha=head_commit_sha,
                            failure_summary="Missing docstring in subtract()",
                        )
                    ],
                    commit_sha=head_commit_sha,
                    required_check_names=["ruff-lint"],
                )
            # Commit #2 passes mandatory lint check!
            return evaluate_ci_check_records(
                checks=[
                    CICheckRecord(
                        check_name="ruff-lint",
                        workflow_name="CI",
                        status="completed",
                        conclusion="success",
                        commit_sha=head_commit_sha,
                        duration_seconds=3.2,
                    )
                ],
                commit_sha=head_commit_sha,
                required_check_names=["ruff-lint"],
            )

    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_svc,
        pr_service=SimulatedRemoteCIService(),
        coding_runner=fast_coding_runner,
        testcase_runner=slower_testcase_runner,
        review_runner=review_runner,
    )

    plan = _approved_plan("CP-7")
    req = ExecutionStartRequest(
        planning_result=plan,
        plan_digest=compute_plan_digest(plan.requirement, plan.plan, plan.breakdown),
        jira_issue_key="CP-7",
        jira_actual_status="In Progress",
        target_repo=TargetRepoConfig(local_path=str(repo), github_owner="org", github_repo="app"),
        authorization=ExecutionAuthorization(authorize_pr_creation=True),
        require_remote_ci=True,
        required_ci_checks=["ruff-lint"],
        async_execution=False,
    )

    run, _ = orch.start_execution(req)

    # 1. Parallel independent live status update verified
    assert observed_mid_parallel.get("coding_agent") == ExecutionStageStatus.COMPLETED.value
    assert observed_mid_parallel.get("test_case_agent") == ExecutionStageStatus.RUNNING.value

    # 2. CI failed on Commit #1 -> Review Agent did NOT run on Commit #1 -> CI correction created Commit #2
    assert len(run.commits) == 2
    assert run.metrics.ci_failure_count == 1
    assert run.metrics.ci_rerun_count == 1
    assert len(run.ci_history) == 2
    assert run.ci_history[0].stale is True
    assert run.ci_history[1].stale is False
    assert run.ci_history[1].mandatory_passed is True

    # 3. Review Agent ran ONLY on Commit #2 (after mandatory CI passed!)
    assert review_commits_seen == [run.commits[1].commit_sha]
    assert run.status == ExecutionRunStatus.AWAITING_HUMAN_APPROVAL

    # 4. Progress is < 100% until final approval + completion; prerequisites satisfied for approval
    prog = compute_workflow_progress(run)
    assert 0.0 < prog.progress_percent < 100.0
    can_approve, unmet = evaluate_final_approval_prerequisites(run)
    assert can_approve is True, f"Unmet: {unmet}"


def test_jira_overview_api_and_streamlit_dashboard_render():
    client = TestClient(app)
    resp = client.get("/executions/jira-overview", params={"include_live_jira": False})
    assert resp.status_code == 200
    payload = resp.json()
    assert "total_issues" in payload and "rows" in payload

    at = AppTest.from_file(str(REPO_ROOT / "ui" / "app.py"), default_timeout=20)
    at.session_state["jira_overview_data"] = {
        "total_issues": 1,
        "total_executions": 1,
        "running_count": 0,
        "completed_count": 0,
        "failed_count": 0,
        "blocked_count": 0,
        "approval_pending_count": 1,
        "jira_connected": False,
        "rows": [
            {
                "jira_issue_key": "CP-7",
                "jira_summary": "Add subtract helper",
                "jira_status": "In Progress",
                "sdlc_status": "awaiting_human_approval",
                "current_phase": "17. Human Review & Approval",
                "run_id": "exec-demo-1",
                "historical_run_count": 1,
                "progress_percent": 82.0,
                "target_repository": "repos/demo",
                "feature_branch": "feature/CP-7",
                "pr_number": 77,
                "pr_url": "https://github.com/org/app/pull/77",
                "ci_status": "passed",
                "started_at": "2026-12-06T10:00:00+00:00",
                "updated_at": "2026-12-06T10:02:00+00:00",
                "elapsed_seconds": 120.0,
                "failure_or_blocking_reason": "",
            }
        ],
    }
    at.run()
    assert not at.exception
    assert any("Jira SDLC Overview Dashboard" in sub.value for sub in at.subheader)


def test_diagnostic_skip_local_testing_enforces_pr_ci_routing_and_strict_human_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    repo = _init_standalone_repo(tmp_path)
    journal = ExecutionJournal(tmp_path / "journal.sqlite3")
    git_svc = TargetGitService(journal=journal, workspace_root=tmp_path / "ws")

    monkeypatch.setattr(settings, "allow_remote_git_push", False)
    monkeypatch.setattr(settings, "allow_github_pr_creation", True)
    monkeypatch.setattr(settings, "ci_poll_interval_seconds", 0.05)

    # 1. Verify CI failure classification separates test syntax, app code, and Maven dependency/infra errors
    cls_test, owner_test = classify_ci_failure(
        [
            CICheckRecord(
                check_name="maven-test",
                status="completed",
                conclusion="failure",
                failure_summary="default-testCompile: src/test/java/PetTests.java:37 unclosed string literal",
            )
        ]
    )
    assert cls_test == "test_defect" and owner_test == "test_case_agent"

    cls_dep, _ = classify_ci_failure(
        [
            CICheckRecord(
                check_name="maven-build",
                status="completed",
                conclusion="failure",
                failure_summary="Could not resolve dependencies for project spring-petclinic",
            )
        ]
    )
    assert cls_dep == "infrastructure_error"

    testcase_calls = {"n": 0}
    review_commits: list[str] = []

    def coding_runner(**kwargs) -> AgentWorkOutput:
        ws = Path(kwargs["workspace_path"])
        (ws / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def subtract(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
        )
        mod, cre, dele, diff, digest = git_svc.collect_worktree_changes(ws, kwargs["base_commit_sha"])
        return AgentWorkOutput(
            agent_name="coding_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=utc_now_iso(),
            completed_at=utc_now_iso(),
            duration_seconds=0.02,
            modified_files=mod,
            created_files=cre,
            deleted_files=dele,
            unified_diff=diff,
            artifact_digest=digest,
            decisions=["Implemented subtract"],
            requirement_mapping={"AC1": ["calc.py"]},
            provider="sim",
            model="sim",
        )

    def testcase_runner(**kwargs) -> AgentWorkOutput:
        testcase_calls["n"] += 1
        ws = Path(kwargs["workspace_path"])
        (ws / "test_subtract.py").write_text(
            f"# pass {testcase_calls['n']}\nfrom calc import subtract\n\n"
            "def test_subtract():\n    assert subtract(5, 3) == 2\n",
            encoding="utf-8",
        )
        mod, cre, dele, diff, digest = git_svc.collect_worktree_changes(ws, kwargs["base_commit_sha"])
        return AgentWorkOutput(
            agent_name="test_case_agent",
            status="completed",
            workspace_path=str(ws),
            base_commit_sha=kwargs["base_commit_sha"],
            started_at=utc_now_iso(),
            completed_at=utc_now_iso(),
            duration_seconds=0.02,
            modified_files=mod,
            created_files=cre,
            deleted_files=dele,
            unified_diff=diff,
            artifact_digest=digest,
            decisions=["Generated test_subtract"],
            requirement_mapping={"AC1": ["test_subtract.py"]},
            test_framework="pytest",
            provider="sim",
            model="sim",
        )

    def review_runner(**kwargs) -> PRReviewRecord:
        review_commits.append(kwargs["head_commit_sha"])
        return PRReviewRecord(
            review_id="rev-diag-1",
            reviewed_commit_sha=kwargs["head_commit_sha"],
            verdict="approve",
            summary="Clean after CI passed.",
            findings=[],
            confirmed_count=0,
            unverified_count=0,
            agreement_ratio=1.0,
            duration_seconds=0.02,
        )

    pr_bodies: list[str] = []

    class DiagPRService(GitHubPRService):
        def __init__(self) -> None:
            super().__init__(token="dummy-sim-token")
            self.ci_attempt = 0

        def create_or_update_pull_request(self, *, run, policy_enabled, user_authorized) -> PullRequestRecord:
            body = build_pull_request_body(run)
            pr_bodies.append(body)
            return PullRequestRecord(
                created=True,
                reused_existing=len(pr_bodies) > 1,
                pr_number=88,
                pr_url="https://github.com/org/app/pull/88",
                repository="org/app",
                title="CP-9: Diagnostic skip local testing",
                base_branch="main",
                base_commit_sha=run.branch_workspace.base_commit_sha,
                head_branch=run.branch_workspace.feature_branch,
                head_commit_sha=run.current_commit_sha or "",
                status="open",
                body_markdown=body,
            )

        def fetch_live_pr_state(self, *, target_cfg, pr_number):
            return {"pr_number": pr_number, "head_commit_sha": "", "unified_diff": "", "files": []}

        def inspect_ci_checks(self, *, target_cfg, head_commit_sha, **kwargs) -> CIRunRecord:
            self.ci_attempt += 1
            if self.ci_attempt == 1:
                # Commit #1 fails CI due to generated test syntax -> must route to Test Case Agent!
                return evaluate_ci_check_records(
                    checks=[
                        CICheckRecord(
                            check_name="junit-tests",
                            workflow_name="CI",
                            status="completed",
                            conclusion="failure",
                            commit_sha=head_commit_sha,
                            failure_summary="default-testCompile: src/test/java/FooTests.java unclosed string literal",
                        )
                    ],
                    commit_sha=head_commit_sha,
                    required_check_names=["junit-tests"],
                )
            # Commit #2 passes CI
            return evaluate_ci_check_records(
                checks=[
                    CICheckRecord(
                        check_name="junit-tests",
                        workflow_name="CI",
                        status="completed",
                        conclusion="success",
                        commit_sha=head_commit_sha,
                    )
                ],
                commit_sha=head_commit_sha,
                required_check_names=["junit-tests"],
            )

    orch = ExecutionOrchestrator(
        journal=journal,
        git_service=git_svc,
        pr_service=DiagPRService(),
        coding_runner=coding_runner,
        testcase_runner=testcase_runner,
        review_runner=review_runner,
    )

    plan = _approved_plan("CP-9")
    run, _ = orch.start_execution(
        ExecutionStartRequest(
            planning_result=plan,
            plan_digest=compute_plan_digest(plan.requirement, plan.plan, plan.breakdown),
            jira_issue_key="CP-9",
            target_repo=TargetRepoConfig(local_path=str(repo), github_owner="org", github_repo="app"),
            authorization=ExecutionAuthorization(authorize_pr_creation=True),
            skip_testing_and_validation=True,
            required_ci_checks=["junit-tests"],
            async_execution=False,
        )
    )

    # Diagnostic classification + skipped phases verified
    assert run.execution_classification == "diagnostic_skipped_local_gates"
    st_map = {s.stage: s.status for s in run.stages}
    assert st_map[ExecutionStageName.TESTING_AGENT] == ExecutionStageStatus.SKIPPED
    assert st_map[ExecutionStageName.VALIDATION_AGENT] == ExecutionStageStatus.SKIPPED

    # PR body explicitly notes local testing & validation were skipped and verification is pending through CI
    assert pr_bodies and "verification pending through GitHub CI" in pr_bodies[0]
    assert "Diagnostic Execution Notice" in pr_bodies[0]

    # CI test-syntax failure routed to Test Case Agent (2 calls), created Commit #2 on same PR #88
    assert testcase_calls["n"] == 2
    assert len(run.commits) == 2
    assert run.pull_request is not None and run.pull_request.reused_existing is True
    # Review Agent ran ONLY on Commit #2 AFTER CI passed!
    assert review_commits == [run.commits[1].commit_sha]

    # Final human approval IS enabled now that GitHub CI passed + AI Review passed
    can_approve, unmet = evaluate_final_approval_prerequisites(run)
    assert can_approve is True, unmet

    # Verify AI review alone CANNOT enable approval if CI is not passed
    unverified_ci_run = run.model_copy(
        update={"ci_record": run.ci_record.model_copy(update={"mandatory_passed": False, "status": "pending"})}
    )
    can_approve_without_ci, reasons = evaluate_final_approval_prerequisites(unverified_ci_run)
    assert can_approve_without_ci is False
    assert any("Mandatory CI" in r for r in reasons)

    # Complete approval and verify skipped criteria are explicitly marked unevaluated + not benchmark eligible
    from coding_agent.schemas.execution import HumanPRReviewRequest

    done = orch.submit_human_pr_review(
        run.run_id,
        HumanPRReviewRequest(decision="approve", head_commit_sha=run.current_commit_sha, reviewer="lead"),
    )
    assert done.status == ExecutionRunStatus.COMPLETED
    assert done.metrics.scoring_report.get("benchmark_eligible") is False
    assert "functional_completeness" in done.unevaluated_criteria
    assert "security" in done.unevaluated_criteria
