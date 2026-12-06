from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from uuid import uuid4

from coding_agent.agents.coding_executor import run_coding_agent
from coding_agent.agents.pr_review_executor import run_pr_review_agent
from coding_agent.agents.testcase_generator import run_test_case_agent
from coding_agent.agents.testing_executor import classify_test_failure, run_testing_agent
from coding_agent.agents.validation_executor import run_validation_agent
from coding_agent.config import settings
from coding_agent.core.errors import GovernanceViolationError, WorkspaceIsolationError
from coding_agent.core.execution_journal import (
    ExecutionJournal,
    default_stage_records,
    get_execution_journal,
)
from coding_agent.core.logging_config import (
    bind_context_for_worker,
    get_logger,
    log_audit_event,
    log_context,
    log_event,
)
from coding_agent.core.ui_status import evaluate_final_approval_prerequisites
from coding_agent.integrations.dev_validation_service import run_dev_validation
from coding_agent.integrations.github_pr_service import (
    GitHubPRService,
    classify_ci_failure,
    evaluate_ci_check_records,
)
from coding_agent.integrations.target_git_service import (
    TargetGitService,
    resolve_target_repo_config,
    scrub_secrets,
    validate_jira_issue_key,
)
from coding_agent.knowledge.context_service import build_repository_context_bundle
from coding_agent.schemas.execution import (
    AgentWorkOutput,
    CICheckRecord,
    CIRunRecord,
    CorrectionAttemptRecord,
    ExecutionAuthorizeRequest,
    ExecutionMetricsSnapshot,
    ExecutionRunRecord,
    ExecutionRunStatus,
    ExecutionStageName,
    ExecutionStageStatus,
    ExecutionStartRequest,
    HumanApprovalRecord,
    HumanPRReviewRequest,
    PRReviewRecord,
    StageExecutionRecord,
    compute_plan_digest,
    utc_now_iso,
)
from coding_agent.schemas.scoring import ScoringInput
from coding_agent.stages.scoring.service import evaluate_scoring

logger = get_logger("coding_agent.orchestrator")
github_service_logger = get_logger("coding_agent.service.github")
ci_service_logger = get_logger("coding_agent.service.ci")


class ExecutionOrchestrator:
    """End-to-end 16-stage automated enterprise SDLC execution orchestrator after plan GO."""

    def __init__(
        self,
        *,
        journal: ExecutionJournal | None = None,
        git_service: TargetGitService | None = None,
        pr_service: GitHubPRService | None = None,
        coding_runner: Callable[..., AgentWorkOutput] = run_coding_agent,
        testcase_runner: Callable[..., AgentWorkOutput] = run_test_case_agent,
        testing_runner: Callable[..., Any] = run_testing_agent,
        validation_runner: Callable[..., Any] = run_validation_agent,
        review_runner: Callable[..., PRReviewRecord] = run_pr_review_agent,
        dev_validation_runner: Callable[..., Any] = run_dev_validation,
    ) -> None:
        self.journal = journal or get_execution_journal()
        self.git_service = git_service or TargetGitService(journal=self.journal)
        self.pr_service = pr_service or GitHubPRService()
        self.coding_runner = coding_runner
        self.testcase_runner = testcase_runner
        self.testing_runner = testing_runner
        self.validation_runner = validation_runner
        self.review_runner = review_runner
        self.dev_validation_runner = dev_validation_runner
        self._active_threads: dict[str, threading.Thread] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Stage helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _stage(run: ExecutionRunRecord, name: ExecutionStageName) -> StageExecutionRecord:
        for s in run.stages:
            if s.stage == name:
                return s
        raise KeyError(f"Unknown stage {name}")

    def _start_stage(self, run: ExecutionRunRecord, name: ExecutionStageName, summary: str = "") -> float:
        st = self._stage(run, name)
        st.status = ExecutionStageStatus.RUNNING
        st.invalidated = False
        st.started_at = utc_now_iso()
        st.completed_at = None
        st.attempt += 1
        st.error = None
        st.current_activity = summary or f"Executing {st.label}"
        if summary:
            st.summary = summary
        run.current_stage = name
        self.journal.save_run(run)
        self.journal.append_event(run.run_id, name.value, "info", summary or f"Started {st.label}.")
        log_event(
            logger,
            logging.INFO,
            summary or f"Started {st.label}.",
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=name.value,
            agent=name.value,
            event_type="stage_started",
            extra_data={"attempt": st.attempt},
        )
        return time.perf_counter()

    def _finish_stage(
        self,
        run: ExecutionRunRecord,
        name: ExecutionStageName,
        t0: float,
        *,
        status: ExecutionStageStatus = ExecutionStageStatus.COMPLETED,
        summary: str = "",
        error: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> float:
        st = self._stage(run, name)
        elapsed = round(max(time.perf_counter() - t0, 0.0), 3)
        st.status = status
        st.invalidated = False
        st.completed_at = utc_now_iso()
        st.duration_seconds = round((st.duration_seconds or 0.0) + elapsed, 3)
        st.current_activity = ""
        if summary:
            st.summary = summary
        st.error = error
        if metadata:
            st.metadata.update(metadata)
        self.journal.save_run(run)
        level = "error" if status in {ExecutionStageStatus.FAILED, ExecutionStageStatus.BLOCKED} else "info"
        self.journal.append_event(run.run_id, name.value, level, error or summary or f"Finished {st.label}.")
        log_lvl = (
            logging.ERROR
            if status in {ExecutionStageStatus.FAILED, ExecutionStageStatus.BLOCKED}
            else (logging.WARNING if status == ExecutionStageStatus.SKIPPED else logging.INFO)
        )
        log_event(
            logger,
            log_lvl,
            error or summary or f"Finished {st.label}.",
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=name.value,
            agent=name.value,
            event_type="stage_finished",
            duration_ms=round(elapsed * 1000.0, 2),
            extra_data={"status": status.value, **(metadata or {})},
        )
        return elapsed

    def _check_cancelled(self, run: ExecutionRunRecord) -> bool:
        if self.journal.is_cancelled(run.run_id):
            run.cancel_requested = True
            run.status = ExecutionRunStatus.CANCELLED
            run.completed_at = utc_now_iso()
            run.failure_reason = "Execution cancelled by user."
            for st in run.stages:
                if st.status == ExecutionStageStatus.RUNNING:
                    st.status = ExecutionStageStatus.CANCELLED
                    st.completed_at = utc_now_iso()
            self.journal.save_run(run)
            self.journal.append_event(run.run_id, run.current_stage.value, "warning", "Execution cancelled.")
            log_event(
                logger,
                logging.WARNING,
                "Execution cancelled by user.",
                service="orchestrator",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=run.current_stage.value,
                event_type="execution_cancelled",
            )
            return True
        return False

    # ------------------------------------------------------------------
    # GO Trigger (Section 3)
    # ------------------------------------------------------------------

    def start_execution(self, request: ExecutionStartRequest) -> tuple[ExecutionRunRecord, bool]:
        """Validate approved plan + permissions, deduplicate repeated clicks, and start execution.

        Returns (run_record, created_new).
        """
        planning = request.planning_result
        if planning.approval is None or planning.approval.status != "approved":
            raise GovernanceViolationError(
                "GO execution can only start after the implementation plan has been approved."
            )

        computed_digest = compute_plan_digest(
            planning.requirement, planning.plan, planning.breakdown
        )
        if request.plan_digest and request.plan_digest.strip() != computed_digest:
            raise GovernanceViolationError(
                "Approved implementation plan digest mismatch. Re-approve the modified plan before clicking GO."
            )

        # Resolve & validate Jira issue key
        raw_jira = (
            (request.jira_issue_key or "").strip()
            or (planning.jira_ticket.key if planning.jira_ticket else "").strip()
        )
        if not raw_jira:
            # Extract prefix like "CP-2:" from title if present
            title = planning.requirement.title.strip()
            if ":" in title:
                candidate = title.split(":", 1)[0].strip()
                try:
                    raw_jira = validate_jira_issue_key(candidate)
                except ValueError:
                    raw_jira = ""
        if not raw_jira:
            raise ValueError(
                "A valid Jira issue key (e.g., CP-2) is required to create the Jira-based feature branch."
            )
        jira_key = validate_jira_issue_key(raw_jira)
        jira_url = request.jira_issue_url or (planning.jira_ticket.url if planning.jira_ticket else None)

        # Resolve and validate target repository separation & base branch
        target_cfg = resolve_target_repo_config(request.target_repo)
        self.git_service.resolve_and_validate_target_repo(target_cfg)

        idem_key = (
            (request.idempotency_key or "").strip()
            or hashlib.sha256(f"{jira_key}:{computed_digest}:{target_cfg.local_path}".encode()).hexdigest()[:32]
        )

        # Prevent duplicate execution caused by repeated GO clicks
        with self._lock:
            existing = self.journal.find_active_by_idempotency(
                idempotency_key=idem_key,
                plan_digest=computed_digest,
                jira_issue_key=jira_key,
            )
            if existing is not None:
                self.journal.append_event(
                    existing.run_id,
                    ExecutionStageName.PLAN_APPROVAL.value,
                    "info",
                    "Duplicate GO click detected; returning existing active execution run.",
                )
                return existing, False

            run_id = f"exec-{uuid4().hex[:12]}"
            stages = default_stage_records()
            now = utc_now_iso()
            plan_metrics = planning.execution_metrics
            req_secs = float(plan_metrics.requirement_analysis_seconds) if plan_metrics else None
            plan_gen_secs = (
                round(
                    float(plan_metrics.task_breakdown_seconds)
                    + float(plan_metrics.implementation_planning_seconds),
                    3,
                )
                if plan_metrics
                else None
            )
            stage_by_name = {s.stage: s for s in stages}
            # Populate Phases 1-4 from verified planning & GO records
            s_req = stage_by_name[ExecutionStageName.REQUIREMENT_ANALYSIS]
            s_req.status = ExecutionStageStatus.COMPLETED
            s_req.started_at = now
            s_req.completed_at = now
            s_req.attempt = 1
            s_req.duration_seconds = req_secs
            s_req.summary = f"Analyzed requirement '{planning.requirement.title}'."

            s_plan = stage_by_name[ExecutionStageName.IMPLEMENTATION_PLAN]
            s_plan.status = ExecutionStageStatus.COMPLETED
            s_plan.started_at = now
            s_plan.completed_at = now
            s_plan.attempt = 1
            s_plan.duration_seconds = plan_gen_secs
            s_plan.summary = (
                f"Generated plan with {len(planning.plan.implementation_steps)} step(s) and "
                f"{len(planning.breakdown.tasks)} task(s)."
            )

            s_app = stage_by_name[ExecutionStageName.PLAN_APPROVAL]
            s_app.status = ExecutionStageStatus.COMPLETED
            s_app.started_at = planning.approval.requested_at or now
            s_app.completed_at = planning.approval.decided_at or now
            s_app.attempt = 1
            s_app.summary = f"Approved by {planning.approval.reviewer or 'reviewer'} (digest={computed_digest[:12]})."

            s_go = stage_by_name[ExecutionStageName.GO_INITIATION]
            s_go.status = ExecutionStageStatus.COMPLETED
            s_go.started_at = now
            s_go.completed_at = now
            s_go.attempt = 1
            s_go.summary = (
                f"GO verified for {jira_key} -> target={target_cfg.local_path} (base={target_cfg.base_branch})."
            )

            auth = request.authorization.model_copy(
                update={
                    "authorized_at": request.authorization.authorized_at or now,
                    "authorized_by": request.authorization.authorized_by
                    or planning.approval.reviewer
                    or "operator",
                }
            )
            req_checks = list(request.required_ci_checks) or [
                c.strip() for c in settings.required_ci_checks.split(",") if c.strip()
            ]
            perm_skipped = list(request.permitted_skipped_ci_checks) or [
                c.strip() for c in settings.permitted_skipped_ci_checks.split(",") if c.strip()
            ]
            require_remote = (
                request.require_remote_ci
                if request.require_remote_ci is not None
                else settings.require_remote_ci
            )
            run = ExecutionRunRecord(
                run_id=run_id,
                idempotency_key=idem_key,
                thread_id=planning.thread_id,
                jira_issue_key=jira_key,
                jira_issue_url=jira_url,
                jira_actual_status=request.jira_actual_status or "Unknown",
                jira_ticket=planning.jira_ticket,
                requirement=planning.requirement,
                approved_plan=planning.plan,
                task_breakdown=planning.breakdown,
                plan_digest=computed_digest,
                target_repo=target_cfg,
                authorization=auth,
                max_correction_attempts=(
                    request.max_correction_attempts
                    if request.max_correction_attempts is not None
                    else settings.max_correction_attempts
                ),
                allow_local_offline_ci_fallback=request.allow_local_offline_ci_fallback,
                require_remote_ci=require_remote,
                required_ci_checks=req_checks,
                permitted_skipped_ci_checks=perm_skipped,
                continue_on_test_validation_failure=request.continue_on_test_validation_failure,
                skip_testing_and_validation=request.skip_testing_and_validation,
                execution_classification=(
                    "diagnostic_skipped_local_gates"
                    if (request.skip_testing_and_validation or request.continue_on_test_validation_failure)
                    else "standard_benchmark"
                ),
                status=ExecutionRunStatus.QUEUED,
                current_stage=ExecutionStageName.BRANCH_CREATION,
                stages=stages,
                metrics=ExecutionMetricsSnapshot(
                    requirement_analysis_seconds=req_secs,
                    plan_generation_seconds=plan_gen_secs,
                ),
            )
            self.journal.create_run(run)
            self.journal.append_event(
                run.run_id,
                ExecutionStageName.PLAN_APPROVAL.value,
                "info",
                f"GO triggered for {jira_key}; starting automated SDLC workflow.",
                {"plan_digest": computed_digest[:16], "target_repo": target_cfg.local_path},
            )

            if request.async_execution:
                self._launch_background(run.run_id, self._execute_pipeline_from_branch)
                return self.journal.get_run(run.run_id) or run, True

        self._execute_pipeline_from_branch(run.run_id)
        return self.journal.get_run(run.run_id) or run, True

    def _launch_background(self, run_id: str, fn: Callable[[str], None]) -> None:
        thread = threading.Thread(
            target=fn,
            args=(run_id,),
            name=f"sdlc-exec-{run_id}",
            daemon=True,
        )
        with self._lock:
            self._active_threads[run_id] = thread
        thread.start()

    # ------------------------------------------------------------------
    # Main automated pipeline: Branch -> Parallel -> Integrate -> Test -> Validate -> Commit -> Push -> PR -> CI -> Review -> Human Gate
    # ------------------------------------------------------------------

    def _execute_pipeline_from_branch(self, run_id: str) -> None:
        run = self.journal.get_run(run_id, include_events=False)
        if run is None:
            return
        with log_context(
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="orchestrator",
        ):
            self._execute_pipeline_from_branch_body(run)

    def _execute_pipeline_from_branch_body(self, run: ExecutionRunRecord) -> None:
        run.status = ExecutionRunStatus.RUNNING
        self.journal.save_run(run)
        log_event(
            logger,
            logging.INFO,
            f"Starting automated SDLC pipeline for {run.jira_issue_key} ({run.run_id}).",
            event_type="pipeline_started",
            extra_data={"target_repo": run.target_repo.local_path, "plan_digest": run.plan_digest[:16]},
        )

        try:
            # --- Stage 2: Feature Branch & Isolated Worktrees ---
            if self._check_cancelled(run):
                return
            t0 = self._start_stage(
                run,
                ExecutionStageName.BRANCH_CREATION,
                f"Creating Jira feature branch for {run.jira_issue_key} and isolated worktrees.",
            )
            bw = self.git_service.prepare_feature_branch_and_workspaces(
                run_id=run.run_id,
                jira_issue_key=run.jira_issue_key,
                target_cfg=run.target_repo,
            )
            run.branch_workspace = bw
            run.metrics.branch_creation_seconds = self._finish_stage(
                run,
                ExecutionStageName.BRANCH_CREATION,
                t0,
                summary=f"Branch '{bw.feature_branch}' ready at base {bw.base_commit_sha[:10]}.",
                metadata={"feature_branch": bw.feature_branch, "base_commit_sha": bw.base_commit_sha},
            )

            # Gather repository context once for both parallel agents
            repo_bundle = build_repository_context_bundle(
                requirement=run.requirement,
                target_repo_path=bw.target_repo_path,
                refresh_github=False,
            )

            # --- Stages 3 & 4: Parallel Coding Agent & Test Case Agent ---
            if self._check_cancelled(run):
                return
            if not self._run_parallel_development(run, repo_bundle):
                return

            # --- Stage 5: Code & Test Integration ---
            if self._check_cancelled(run):
                return
            if not self._run_integration(run):
                # Attempt bounded conflict resolution via Coding Agent if conflicts occurred
                integ = run.integration_result
                if integ and integ.conflicting_files and len(run.correction_history) < run.max_correction_attempts:
                    self._apply_targeted_correction(
                        run=run,
                        phase="pre_pr",
                        responsible="coding_agent",
                        reasons=[
                            f"Resolve conflicting edits with Test Case Agent on: {', '.join(integ.conflicting_files)}"
                        ],
                        repo_bundle=repo_bundle,
                    )
                    if not self._run_integration(run):
                        self._fail_run(run, "Integration conflict remained unresolved after correction.")
                        return
                else:
                    self._fail_run(
                        run,
                        integ.summary if integ else "Code and test integration failed.",
                        blocked=bool(integ and integ.protected_file_violations),
                    )
                    return

            # --- Stages 6 & 7 + Pre-PR Bounded Correction Loop ---
            if self._check_cancelled(run):
                return
            if not self._run_testing_validation_and_pre_pr_corrections(run, repo_bundle):
                return

            # --- Stage 8: Verified Git Commit ---
            if self._check_cancelled(run):
                return
            self._run_git_commit(run, attempt=1)

            # --- Stages 9 -> 14: Push, PR, CI, Review, Post-Review Correction, Human Gate ---
            self._continue_from_publication(run.run_id)

        except (GovernanceViolationError, WorkspaceIsolationError) as exc:
            self._fail_run(run, scrub_secrets(str(exc)), blocked=True)
        except Exception as exc:  # noqa: BLE001
            self._fail_run(run, f"{type(exc).__name__}: {scrub_secrets(str(exc))}", blocked=False)

    def _run_parallel_development(self, run: ExecutionRunRecord, repo_bundle: Any) -> bool:
        bw = run.branch_workspace
        assert bw is not None
        input_digest = hashlib.sha256(
            f"{run.plan_digest}:{bw.base_commit_sha}".encode()
        ).hexdigest()

        coding_st = self._stage(run, ExecutionStageName.CODING_AGENT)
        test_st = self._stage(run, ExecutionStageName.TEST_CASE_AGENT)
        coding_st.status = ExecutionStageStatus.RUNNING
        coding_st.started_at = utc_now_iso()
        coding_st.attempt += 1
        test_st.status = ExecutionStageStatus.RUNNING
        test_st.started_at = utc_now_iso()
        test_st.attempt += 1
        run.current_stage = ExecutionStageName.CODING_AGENT
        self.journal.save_run(run)
        self.journal.append_event(
            run.run_id,
            "parallel_development",
            "info",
            "Starting Coding Agent and Test Case Agent concurrently in isolated worktrees.",
        )

        # Check persisted completed outputs for recovery reuse
        reusable_coding = self.journal.get_reusable_child_output(
            run_id=run.run_id,
            child_name="coding_agent",
            expected_input_digest=input_digest,
        )
        reusable_testcase = self.journal.get_reusable_child_output(
            run_id=run.run_id,
            child_name="test_case_agent",
            expected_input_digest=input_digest,
        )

        wall_t0 = time.perf_counter()
        timings: dict[str, tuple[float, float]] = {}

        def _record_child_completion(child_stage: ExecutionStageName, out: AgentWorkOutput) -> None:
            """Update and persist an individual parallel agent's status immediately upon completion."""
            with self._lock:
                st_rec = self._stage(run, child_stage)
                st_rec.completed_at = out.completed_at
                st_rec.duration_seconds = out.duration_seconds
                st_rec.status = (
                    ExecutionStageStatus.COMPLETED
                    if out.status == "completed"
                    else ExecutionStageStatus.FAILED
                )
                st_rec.error = out.error
                st_rec.provider = out.provider or None
                st_rec.model = out.model or None
                st_rec.prompt_tokens = out.prompt_tokens
                st_rec.completion_tokens = out.completion_tokens
                st_rec.modified_files = sorted(set(out.modified_files + out.created_files))
                st_rec.current_activity = ""
                if child_stage == ExecutionStageName.CODING_AGENT:
                    run.coding_output = out
                    st_rec.summary = (
                        f"Modified {len(out.modified_files)}, created {len(out.created_files)} file(s)."
                        if out.status == "completed"
                        else (out.error or "Coding Agent failed.")
                    )
                else:
                    run.testcase_output = out
                    st_rec.summary = (
                        f"Generated {len(out.created_files) + len(out.modified_files)} test file(s) "
                        f"({out.test_framework or 'generic'})."
                        if out.status == "completed"
                        else (out.error or "Test Case Agent failed.")
                    )
                if out.status == "completed":
                    self.journal.save_child_output(
                        run_id=run.run_id,
                        child_name=out.agent_name,
                        input_digest=input_digest,
                        output=out,
                    )
                self.journal.save_run(run)
                self.journal.append_event(
                    run.run_id,
                    child_stage.value,
                    "info" if out.status == "completed" else "error",
                    f"{st_rec.label} finished independently ({out.status}) in {out.duration_seconds:.2f}s.",
                )

        def _exec_coding() -> AgentWorkOutput:
            with log_context(
                service="orchestrator",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.CODING_AGENT.value,
                agent="coding_agent",
            ):
                log_event(logger, logging.INFO, "Coding Agent started in isolated worktree.", event_type="agent_started")
                s0 = time.perf_counter()
                if reusable_coding is not None:
                    res = reusable_coding
                else:
                    res = self.coding_runner(
                        run_id=run.run_id,
                        jira_issue_key=run.jira_issue_key,
                        requirement=run.requirement,
                        approved_plan=run.approved_plan,
                        task_breakdown=run.task_breakdown,
                        repository_context_summary=repo_bundle.summary,
                        relevant_source_files=repo_bundle.relevant_source_files,
                        coding_standards=repo_bundle.coding_standards,
                        security_policies=run.approved_plan.security_considerations,
                        workspace_path=bw.coding_workspace_path,
                        base_commit_sha=bw.base_commit_sha,
                        git_service=self.git_service,
                    )
                timings["coding"] = (s0, time.perf_counter())
                _record_child_completion(ExecutionStageName.CODING_AGENT, res)
                log_event(
                    logger,
                    logging.INFO if res.status == "completed" else logging.ERROR,
                    f"Coding Agent finished ({res.status}) in {res.duration_seconds:.2f}s.",
                    event_type="agent_finished",
                    duration_ms=round(res.duration_seconds * 1000.0, 2),
                )
                return res

        def _exec_testcase() -> AgentWorkOutput:
            with log_context(
                service="orchestrator",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.TEST_CASE_AGENT.value,
                agent="test_case_agent",
            ):
                log_event(
                    logger,
                    logging.INFO,
                    "Test Case Agent started in isolated worktree.",
                    event_type="agent_started",
                )
                s0 = time.perf_counter()
                if reusable_testcase is not None:
                    res = reusable_testcase
                else:
                    res = self.testcase_runner(
                        run_id=run.run_id,
                        jira_issue_key=run.jira_issue_key,
                        requirement=run.requirement,
                        approved_plan=run.approved_plan,
                        repository_context_summary=repo_bundle.summary,
                        relevant_test_files=repo_bundle.relevant_test_files,
                        coding_standards=repo_bundle.coding_standards,
                        security_policies=run.approved_plan.security_considerations,
                        workspace_path=bw.testcase_workspace_path,
                        base_commit_sha=bw.base_commit_sha,
                        git_service=self.git_service,
                    )
                timings["testcase"] = (s0, time.perf_counter())
                _record_child_completion(ExecutionStageName.TEST_CASE_AGENT, res)
                log_event(
                    logger,
                    logging.INFO if res.status == "completed" else logging.ERROR,
                    f"Test Case Agent finished ({res.status}) in {res.duration_seconds:.2f}s.",
                    event_type="agent_finished",
                    duration_ms=round(res.duration_seconds * 1000.0, 2),
                )
                return res

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="sdlc-parallel") as pool:
            fut_coding = pool.submit(bind_context_for_worker(_exec_coding))
            fut_testcase = pool.submit(bind_context_for_worker(_exec_testcase))
            coding_out = fut_coding.result()
            testcase_out = fut_testcase.result()

        wall_elapsed = round(time.perf_counter() - wall_t0, 3)
        c_start, c_end = timings["coding"]
        t_start, t_end = timings["testcase"]
        overlap = round(max(0.0, min(c_end, t_end) - max(c_start, t_start)), 3)

        run.metrics.coding_agent_seconds = coding_out.duration_seconds
        run.metrics.test_case_agent_seconds = testcase_out.duration_seconds
        run.metrics.parallel_wall_seconds = wall_elapsed
        run.metrics.parallel_overlap_seconds = overlap
        p_tokens = [t for t in (coding_out.prompt_tokens, testcase_out.prompt_tokens) if t is not None]
        c_tokens = [t for t in (coding_out.completion_tokens, testcase_out.completion_tokens) if t is not None]
        if p_tokens:
            run.metrics.prompt_tokens = (run.metrics.prompt_tokens or 0) + sum(p_tokens)
        if c_tokens:
            run.metrics.completion_tokens = (run.metrics.completion_tokens or 0) + sum(c_tokens)
        if run.metrics.prompt_tokens is not None or run.metrics.completion_tokens is not None:
            run.metrics.total_tokens = (run.metrics.prompt_tokens or 0) + (run.metrics.completion_tokens or 0)
        costs = [c for c in (coding_out.estimated_cost_usd, testcase_out.estimated_cost_usd) if c is not None]
        if costs:
            run.metrics.provider_cost_usd = round((run.metrics.provider_cost_usd or 0.0) + sum(costs), 6)
        self.journal.save_run(run)
        self.journal.append_event(
            run.run_id,
            "parallel_development",
            "info" if (coding_out.status == "completed" and testcase_out.status == "completed") else "error",
            f"Parallel phase finished in {wall_elapsed:.2f}s (overlap={overlap:.2f}s). "
            f"Coding={coding_out.status}, TestCase={testcase_out.status}.",
        )

        if coding_out.status != "completed" or testcase_out.status != "completed":
            errs = [e for e in (coding_out.error, testcase_out.error) if e]
            self._fail_run(run, "Parallel development failed: " + " | ".join(errs))
            return False
        return True

    def _run_integration(self, run: ExecutionRunRecord) -> bool:
        bw = run.branch_workspace
        assert bw is not None
        assert run.coding_output is not None and run.testcase_output is not None
        t0 = self._start_stage(
            run,
            ExecutionStageName.CODE_TEST_INTEGRATION,
            "Integrating isolated Coding Agent and Test Case Agent changes into feature workspace.",
        )
        coding_files = sorted(
            set(run.coding_output.modified_files + run.coding_output.created_files + run.coding_output.deleted_files)
        )
        testcase_files = sorted(
            set(
                run.testcase_output.modified_files
                + run.testcase_output.created_files
                + run.testcase_output.deleted_files
            )
        )
        integ = self.git_service.integrate_agent_worktrees(
            feature_workspace=bw.feature_workspace_path,
            coding_workspace=bw.coding_workspace_path,
            testcase_workspace=bw.testcase_workspace_path,
            base_commit_sha=bw.base_commit_sha,
            coding_files=coding_files,
            testcase_files=testcase_files,
        )
        run.integration_result = integ
        run.metrics.integration_seconds = self._finish_stage(
            run,
            ExecutionStageName.CODE_TEST_INTEGRATION,
            t0,
            status=ExecutionStageStatus.COMPLETED if integ.succeeded else ExecutionStageStatus.FAILED,
            summary=integ.summary,
            error=None if integ.succeeded else integ.summary,
            metadata={"artifact_digest": integ.artifact_digest[:16], "files": len(integ.integrated_files)},
        )
        return integ.succeeded

    def _run_testing_and_validation_once(self, run: ExecutionRunRecord) -> tuple[bool, list[str], str]:
        """Run Testing Agent and Validation Agent on the integrated feature workspace.

        Returns (all_passed, failure_reasons, responsible_agent).
        """
        bw = run.branch_workspace
        assert bw is not None and run.integration_result is not None
        gen_test_files = list(
            set(
                (run.testcase_output.created_files if run.testcase_output else [])
                + (run.testcase_output.modified_files if run.testcase_output else [])
            )
        )

        # Stage 9: Testing Agent (deterministic — zero LLM calls)
        t_test = self._start_stage(
            run,
            ExecutionStageName.TESTING_AGENT,
            "Executing build, unit, generated, and regression test suites on integrated feature workspace.",
        )
        test_ev = self.testing_runner(
            workspace_path=bw.feature_workspace_path,
            generated_test_files=gen_test_files,
            preferred_runner=run.target_repo.test_runner,
            expected_branch=bw.feature_branch,
            artifact_digest=run.integration_result.artifact_digest,
        )
        # Refresh integrated diff/digest in case repo formatter (e.g. spring-javaformat:apply) adjusted formatting
        if run.integration_result is not None:
            mod, cre, dele, diff, digest = self.git_service.collect_worktree_changes(
                bw.feature_workspace_path, bw.base_commit_sha
            )
            run.integration_result.integrated_files = sorted(set(mod + cre + dele))
            run.integration_result.unified_diff = diff
            run.integration_result.artifact_digest = digest
            test_ev.artifact_digest = digest
        run.testing_evidence = test_ev
        test_ok = (
            test_ev.execution_status == "passed"
            and test_ev.build_succeeded
            and test_ev.evidence_verified
            and test_ev.failed_tests == 0
        )
        test_stage_status = (
            ExecutionStageStatus.COMPLETED
            if test_ok
            else (
                ExecutionStageStatus.BLOCKED
                if test_ev.execution_status in {"blocked", "timed_out"}
                else ExecutionStageStatus.FAILED
            )
        )
        run.metrics.testing_seconds = round(
            run.metrics.testing_seconds
            + self._finish_stage(
                run,
                ExecutionStageName.TESTING_AGENT,
                t_test,
                status=test_stage_status,
                summary=(
                    f"{test_ev.passed_tests}/{test_ev.total_tests} passed "
                    f"({test_ev.failed_tests} failed, verified={test_ev.evidence_verified}, "
                    f"classification={test_ev.failure_classification})."
                ),
                error=None if test_ok else "; ".join(test_ev.failure_details[:3]) or "Testing failed.",
                metadata={
                    "adapter": test_ev.adapter,
                    "exit_code": test_ev.exit_code,
                    "failure_classification": test_ev.failure_classification,
                },
            ),
            3,
        )

        # Stage 10: Validation Agent (deterministic — consumes verified Testing Agent evidence)
        t_val = self._start_stage(
            run,
            ExecutionStageName.VALIDATION_AGENT,
            "Validating test evidence, artifact integrity, security guardrails, secrets, and traceability.",
        )
        val_ev = self.validation_runner(
            workspace_path=bw.feature_workspace_path,
            requirement=run.requirement,
            integration=run.integration_result,
            testing_evidence=test_ev,
            coding_mapping=run.coding_output.requirement_mapping if run.coding_output else None,
            testcase_mapping=run.testcase_output.requirement_mapping if run.testcase_output else None,
            expected_branch=bw.feature_branch,
        )
        run.validation_evidence = val_ev
        val_stage_status = (
            ExecutionStageStatus.COMPLETED
            if val_ev.mandatory_gates_passed
            else (
                ExecutionStageStatus.BLOCKED
                if val_ev.status == "blocked"
                else ExecutionStageStatus.FAILED
            )
        )
        run.metrics.validation_seconds = round(
            run.metrics.validation_seconds
            + self._finish_stage(
                run,
                ExecutionStageName.VALIDATION_AGENT,
                t_val,
                status=val_stage_status,
                summary=val_ev.summary,
                error=None if val_ev.mandatory_gates_passed else "; ".join(val_ev.blocking_reasons),
            ),
            3,
        )

        # Capture first-pass evaluation score on initial run before any corrections
        if run.metrics.first_pass_score is None:
            first_score = self._compute_scoring_snapshot(run)
            run.metrics.first_pass_score = first_score.get("overall_weighted_score")
            self.journal.save_run(run)

        if test_ok and val_ev.mandatory_gates_passed:
            return True, [], "coding_agent"

        reasons = list(test_ev.failure_details) + list(val_ev.blocking_reasons)
        failure_cls, responsible = classify_test_failure(
            failure_details=reasons,
            logs_excerpt=test_ev.logs_excerpt,
            generated_test_files=gen_test_files,
            build_succeeded=test_ev.build_succeeded,
            failed_tests=test_ev.failed_tests,
            exit_code=test_ev.exit_code,
        )
        if (
            test_ev.failure_classification
            in {
                "infrastructure_error",
                "policy_violation",
                "timeout",
                "missing_report",
                "stale_report",
                "no_tests_discovered",
            }
            or failure_cls in {"infrastructure_error", "policy_violation"}
        ):
            responsible = "blocked"
        return False, reasons or ["Mandatory testing or validation gate failed."], responsible

    def _run_testing_validation_and_pre_pr_corrections(
        self,
        run: ExecutionRunRecord,
        repo_bundle: Any,
    ) -> bool:
        if run.skip_testing_and_validation:
            now = utc_now_iso()
            for stage_name, note in (
                (
                    ExecutionStageName.TESTING_AGENT,
                    "Temporarily skipped (skip_testing_and_validation=true); proceeding directly to Git Commit.",
                ),
                (
                    ExecutionStageName.VALIDATION_AGENT,
                    "Temporarily skipped (skip_testing_and_validation=true); secret & protected-file guards stay enforced at Commit.",
                ),
            ):
                st = self._stage(run, stage_name)
                st.mandatory = False
                st.status = ExecutionStageStatus.SKIPPED
                st.started_at = now
                st.completed_at = now
                st.duration_seconds = 0.0
                st.summary = note
                self.journal.append_event(run.run_id, stage_name.value, "warning", note)
            self.journal.save_run(run)
            return True

        passed, reasons, responsible = self._run_testing_and_validation_once(run)
        while not passed and len(run.correction_history) < run.max_correction_attempts:
            if self._check_cancelled(run):
                return False
            if responsible == "blocked":
                self._fail_run(
                    run,
                    "Blocked by environment, policy, or non-correctable test runner failure "
                    "(Coding/Test Case Agent not invoked): " + "; ".join(reasons[:2]),
                    blocked=True,
                )
                return False
            self._apply_targeted_correction(
                run=run,
                phase="pre_pr",
                responsible=responsible,
                reasons=reasons,
                repo_bundle=repo_bundle,
            )
            if not self._run_integration(run):
                self._fail_run(run, "Integration failed after pre-PR correction attempt.")
                return False
            passed, reasons, responsible = self._run_testing_and_validation_once(run)
            if run.correction_history:
                run.correction_history[-1].resolved = passed
                self.journal.save_run(run)

        if not passed:
            # Never bypass secret scanning or protected-file violations even in dev/workflow-testing mode
            has_hard_security_block = bool(
                run.validation_evidence
                and (
                    run.validation_evidence.secret_findings
                    or run.validation_evidence.protected_file_violations
                )
            )
            if run.continue_on_test_validation_failure and not has_hard_security_block:
                self.journal.append_event(
                    run.run_id,
                    ExecutionStageName.VALIDATION_AGENT.value,
                    "warning",
                    "Dev/workflow-testing override enabled (continue_on_test_validation_failure=true): "
                    "Testing/Validation failures remain recorded honestly, continuing to Phases 11–19.",
                )
                return True
            self._fail_run(
                run,
                "Mandatory pre-PR testing/validation failed and correction budget "
                f"({run.max_correction_attempts}) is exhausted: {'; '.join(reasons[:3])}",
                blocked=True,
            )
            return False
        return True

    def _apply_targeted_correction(
        self,
        *,
        run: ExecutionRunRecord,
        phase: str,
        responsible: str,
        reasons: list[str],
        repo_bundle: Any,
        apply_directly_to_feature: bool = False,
    ) -> CorrectionAttemptRecord:
        bw = run.branch_workspace
        assert bw is not None
        attempt_no = len(run.correction_history) + 1
        started = utc_now_iso()
        t0 = time.perf_counter()
        self.journal.append_event(
            run.run_id,
            ExecutionStageName.REVIEW_CORRECTION.value,
            "warning",
            f"Starting {phase} correction attempt #{attempt_no} routed to '{responsible}'.",
            {"reasons": reasons[:5]},
        )

        target_ws_coding = bw.feature_workspace_path if apply_directly_to_feature else bw.coding_workspace_path
        target_ws_test = bw.feature_workspace_path if apply_directly_to_feature else bw.testcase_workspace_path
        base_ref = run.current_commit_sha if (apply_directly_to_feature and run.current_commit_sha) else bw.base_commit_sha

        if responsible in {"coding_agent", "both"}:
            coding_out = self.coding_runner(
                run_id=run.run_id,
                jira_issue_key=run.jira_issue_key,
                requirement=run.requirement,
                approved_plan=run.approved_plan,
                task_breakdown=run.task_breakdown,
                repository_context_summary=repo_bundle.summary,
                relevant_source_files=repo_bundle.relevant_source_files,
                coding_standards=repo_bundle.coding_standards,
                security_policies=run.approved_plan.security_considerations,
                workspace_path=target_ws_coding,
                base_commit_sha=base_ref,
                git_service=self.git_service,
                correction_feedback=reasons,
            )
            run.coding_output = coding_out
            run.metrics.coding_agent_seconds = round(
                run.metrics.coding_agent_seconds + coding_out.duration_seconds, 3
            )

        if responsible in {"test_case_agent", "both"}:
            test_out = self.testcase_runner(
                run_id=run.run_id,
                jira_issue_key=run.jira_issue_key,
                requirement=run.requirement,
                approved_plan=run.approved_plan,
                repository_context_summary=repo_bundle.summary,
                relevant_test_files=repo_bundle.relevant_test_files,
                coding_standards=repo_bundle.coding_standards,
                security_policies=run.approved_plan.security_considerations,
                workspace_path=target_ws_test,
                base_commit_sha=base_ref,
                git_service=self.git_service,
                correction_feedback=reasons,
            )
            run.testcase_output = test_out
            run.metrics.test_case_agent_seconds = round(
                run.metrics.test_case_agent_seconds + test_out.duration_seconds, 3
            )

        if apply_directly_to_feature:
            mod, cre, dele, diff, digest = self.git_service.collect_worktree_changes(
                bw.feature_workspace_path, bw.base_commit_sha
            )
            if run.integration_result is not None:
                run.integration_result.integrated_files = sorted(set(mod + cre + dele))
                run.integration_result.unified_diff = diff
                run.integration_result.artifact_digest = digest

        record = CorrectionAttemptRecord(
            attempt_number=attempt_no,
            phase=phase,  # type: ignore[arg-type]
            responsible_agent=responsible,  # type: ignore[arg-type]
            trigger_reasons=reasons[:10],
            started_at=started,
            completed_at=utc_now_iso(),
            duration_seconds=round(time.perf_counter() - t0, 3),
            summary=f"Applied correction #{attempt_no} via {responsible}.",
        )
        run.correction_history.append(record)
        run.metrics.correction_cycles = len(run.correction_history)
        self.journal.save_run(run)
        return record

    def _run_git_commit(self, run: ExecutionRunRecord, *, attempt: int = 1) -> None:
        bw = run.branch_workspace
        assert bw is not None and run.integration_result is not None
        t0 = self._start_stage(
            run,
            ExecutionStageName.GIT_COMMIT,
            f"Creating verified Git commit (attempt #{attempt}) on '{bw.feature_branch}'.",
        )
        commit = self.git_service.commit_verified_changes(
            feature_workspace=bw.feature_workspace_path,
            target_cfg=run.target_repo,
            expected_branch=bw.feature_branch,
            expected_files=run.integration_result.integrated_files,
            expected_artifact_digest=run.integration_result.artifact_digest,
            jira_issue_key=run.jira_issue_key,
            summary=run.requirement.title,
            attempt=attempt,
        )
        run.commits.append(commit)
        run.current_commit_sha = commit.commit_sha
        run.metrics.commit_count = len(run.commits)

        # Invalidate stale CI, review & approval receipts whenever PR/branch head revision changes (Section 16)
        if run.ci_record and run.ci_record.commit_sha != commit.commit_sha:
            run.ci_record.stale = True
            for ci_item in run.ci_history:
                if ci_item.commit_sha != commit.commit_sha:
                    ci_item.stale = True
            ci_st = self._stage(run, ExecutionStageName.CI_VERIFICATION)
            if ci_st.status == ExecutionStageStatus.COMPLETED:
                ci_st.invalidated = True
                ci_st.status = ExecutionStageStatus.PENDING
                ci_st.summary = f"Invalidated by new commit {commit.commit_sha[:10]}; awaiting fresh CI."
        for rev in run.review_history:
            if rev.reviewed_commit_sha != commit.commit_sha:
                rev.stale = True
        if run.latest_review and run.latest_review.reviewed_commit_sha != commit.commit_sha:
            run.latest_review.stale = True
            rev_st = self._stage(run, ExecutionStageName.REVIEW_AGENT)
            if rev_st.status == ExecutionStageStatus.COMPLETED:
                rev_st.invalidated = True
                rev_st.status = ExecutionStageStatus.PENDING
                rev_st.summary = f"Invalidated by new commit {commit.commit_sha[:10]}; awaiting fresh review."
        if run.human_approval and run.human_approval.bound_commit_sha != commit.commit_sha:
            self._invalidate_human_approval(
                run,
                f"New commit {commit.commit_sha[:10]} replaced reviewed commit {run.human_approval.bound_commit_sha[:10]}.",
            )

        elapsed = self._finish_stage(
            run,
            ExecutionStageName.GIT_COMMIT,
            t0,
            summary=f"Committed {commit.commit_sha[:10]} ({len(commit.changed_files)} files): {commit.commit_message}",
            metadata={"commit_sha": commit.commit_sha, "changed_files": commit.changed_files},
        )
        run.metrics.commit_and_push_seconds = round(run.metrics.commit_and_push_seconds + elapsed, 3)
        self.journal.save_run(run)

    # ------------------------------------------------------------------
    # Publication, PR, CI, Review, Post-Review Correction, Human Gate
    # ------------------------------------------------------------------

    def _continue_from_publication(self, run_id: str, *, skip_remote_publication: bool = False) -> None:
        run = self.journal.get_run(run_id, include_events=False)
        if run is None:
            return
        with log_context(
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase="publication",
        ):
            self._continue_from_publication_body(run, skip_remote_publication=skip_remote_publication)

    def _continue_from_publication_body(
        self,
        run: ExecutionRunRecord,
        *,
        skip_remote_publication: bool = False,
    ) -> None:
        bw = run.branch_workspace
        assert bw is not None and run.current_commit_sha is not None

        try:
            # --- Stage 9: Git Push ---
            if not skip_remote_publication:
                t_push = self._start_stage(
                    run,
                    ExecutionStageName.GIT_PUSH,
                    f"Checking authorization and pushing '{bw.feature_branch}' to '{run.target_repo.git_remote}'.",
                )
                push_rec = self.git_service.push_feature_branch(
                    feature_workspace=bw.feature_workspace_path,
                    target_cfg=run.target_repo,
                    branch_name=bw.feature_branch,
                    expected_head_sha=run.current_commit_sha,
                    policy_enabled=settings.allow_remote_git_push,
                    user_authorized=run.authorization.authorize_branch_push,
                    previous_published_sha=(
                        run.push_record.published_commit_sha if run.push_record else None
                    ),
                )
                run.push_record = push_rec
                if not push_rec.pushed:
                    if not run.authorization.authorize_branch_push and settings.allow_remote_git_push:
                        self._finish_stage(
                            run,
                            ExecutionStageName.GIT_PUSH,
                            t_push,
                            status=ExecutionStageStatus.AWAITING_AUTHORIZATION,
                            summary=push_rec.blocking_reason or "Awaiting explicit user push authorization.",
                        )
                        run.status = ExecutionRunStatus.AWAITING_AUTHORIZATION
                        self.journal.save_run(run)
                        return
                    # Policy disabled or offline remote -> mark skipped/local and continue into local PR/CI/Review if allowed
                    self._finish_stage(
                        run,
                        ExecutionStageName.GIT_PUSH,
                        t_push,
                        status=ExecutionStageStatus.SKIPPED,
                        summary=push_rec.blocking_reason or "Remote push skipped under current policy.",
                    )
                else:
                    elapsed = self._finish_stage(
                        run,
                        ExecutionStageName.GIT_PUSH,
                        t_push,
                        summary=f"Pushed and verified {push_rec.remote}/{push_rec.branch_name} @ {run.current_commit_sha[:10]}.",
                    )
                    log_event(
                        github_service_logger,
                        logging.INFO,
                        f"Pushed feature branch '{push_rec.branch_name}' to '{push_rec.remote}' @ {run.current_commit_sha[:10]}.",
                        service="github",
                        phase=ExecutionStageName.GIT_PUSH.value,
                        event_type="git_push_completed",
                    )
                    run.metrics.commit_and_push_seconds = round(
                        run.metrics.commit_and_push_seconds + elapsed, 3
                    )

            # --- Stage 10: Pull Request Creation / Update ---
            t_pr = self._start_stage(
                run,
                ExecutionStageName.PR_CREATION,
                f"Creating or updating Pull Request for '{bw.feature_branch}' -> '{bw.base_branch}'.",
            )
            pr_rec = self.pr_service.create_or_update_pull_request(
                run=run,
                policy_enabled=settings.allow_github_pr_creation and bool(run.push_record and run.push_record.pushed),
                user_authorized=run.authorization.authorize_pr_creation and not skip_remote_publication,
            )
            run.pull_request = pr_rec
            if pr_rec.created:
                log_event(
                    github_service_logger,
                    logging.INFO,
                    f"Pull Request #{pr_rec.pr_number} {'updated' if pr_rec.reused_existing else 'created'} for {run.jira_issue_key}: {pr_rec.pr_url}",
                    service="github",
                    phase=ExecutionStageName.PR_CREATION.value,
                    event_type="pr_created_or_updated",
                    extra_data={"pr_number": pr_rec.pr_number},
                )
                run.metrics.pr_creation_seconds = round(
                    run.metrics.pr_creation_seconds
                    + self._finish_stage(
                        run,
                        ExecutionStageName.PR_CREATION,
                        t_pr,
                        summary=f"PR #{pr_rec.pr_number} {'reused/updated' if pr_rec.reused_existing else 'created'}: {pr_rec.pr_url}",
                        metadata={"pr_number": pr_rec.pr_number, "pr_url": pr_rec.pr_url},
                    ),
                    3,
                )
            else:
                self._finish_stage(
                    run,
                    ExecutionStageName.PR_CREATION,
                    t_pr,
                    status=ExecutionStageStatus.SKIPPED,
                    summary=pr_rec.blocking_reason or "PR draft prepared locally (remote creation not authorized/enabled).",
                )

            # --- Stage 14: Mandatory CI Verification + Bounded CI Failure Correction Loop ---
            if not self._run_ci_with_correction_loop(run):
                return

            # --- Stage 15 & 16: Review Agent (only after mandatory CI passes) + Post-Review Correction ---
            if not self._run_review_and_correction_loop(run):
                return

            # --- Stage 17: Pause at Human Review & Approval Gate ---
            self._enter_human_approval_gate(run)

        except (GovernanceViolationError, WorkspaceIsolationError) as exc:
            self._fail_run(run, scrub_secrets(str(exc)), blocked=True)
        except Exception as exc:  # noqa: BLE001
            self._fail_run(run, f"{type(exc).__name__}: {scrub_secrets(str(exc))}")

    def _build_local_ci_record(self, run: ExecutionRunRecord, head_sha: str, attempt_no: int) -> CIRunRecord:
        test_ev = run.testing_evidence
        val_ev = run.validation_evidence
        test_ok = bool(
            test_ev
            and test_ev.evidence_verified
            and test_ev.build_succeeded
            and test_ev.failed_tests == 0
        )
        checks: list[CICheckRecord] = [
            CICheckRecord(
                check_name="application-build",
                workflow_name="local_independent_policy",
                category="application_build",
                mandatory=True,
                status="completed",
                conclusion="success" if (test_ev and test_ev.build_succeeded) else "failure",
                commit_sha=head_sha,
                duration_seconds=test_ev.duration_seconds if test_ev else None,
                failure_summary="" if (test_ev and test_ev.build_succeeded) else "Build failed.",
            ),
            CICheckRecord(
                check_name="unit-and-regression-tests",
                workflow_name="local_independent_policy",
                category="unit_regression_testing",
                mandatory=True,
                status="completed",
                conclusion="success" if test_ok else "failure",
                commit_sha=head_sha,
                duration_seconds=test_ev.duration_seconds if test_ev else None,
                failure_summary="; ".join(test_ev.failure_details[:2]) if (test_ev and not test_ok) else "",
            ),
        ]
        if val_ev:
            for gate in val_ev.gates:
                checks.append(
                    CICheckRecord(
                        check_name=gate.gate_name,
                        workflow_name="local_independent_policy",
                        category="guardrail_policy",
                        mandatory=gate.mandatory,
                        status="completed",
                        conclusion="success" if gate.passed else "failure",
                        commit_sha=head_sha,
                        failure_summary="" if gate.passed else gate.details,
                    )
                )
        ci_rec = evaluate_ci_check_records(
            checks=checks,
            commit_sha=head_sha,
            repository=f"{run.target_repo.github_owner}/{run.target_repo.github_repo}".strip("/"),
            pr_number=run.pull_request.pr_number if run.pull_request else None,
            base_commit_sha=run.branch_workspace.base_commit_sha if run.branch_workspace else "",
            required_check_names=run.required_ci_checks,
            permitted_skipped_checks=run.permitted_skipped_ci_checks,
            attempt_number=attempt_no,
            mode="local_independent_policy",
            logs_excerpt=test_ev.logs_excerpt if test_ev else "",
        )
        ci_rec.independent_verification_evidence = [
            f"commit:{head_sha[:10]}",
            f"tests_passed:{test_ev.passed_tests if test_ev else 0}",
            f"validation_gates:{bool(val_ev and val_ev.mandatory_gates_passed)}",
        ]
        return ci_rec

    def _poll_remote_ci(self, run: ExecutionRunRecord, head_sha: str, attempt_no: int) -> CIRunRecord:
        deadline = time.perf_counter() + float(settings.ci_poll_timeout_seconds)
        poll_interval = float(settings.ci_poll_interval_seconds)
        last_rec: CIRunRecord | None = None
        while True:
            if self._check_cancelled(run):
                return CIRunRecord(
                    status="blocked",
                    mode="github_actions",
                    commit_sha=head_sha,
                    attempt_number=attempt_no,
                    mandatory_passed=False,
                    summary="CI monitoring cancelled by user.",
                )
            try:
                ci_rec = self.pr_service.inspect_ci_checks(
                    target_cfg=run.target_repo,
                    head_commit_sha=head_sha,
                    pr_number=run.pull_request.pr_number if run.pull_request else None,
                    base_commit_sha=run.branch_workspace.base_commit_sha if run.branch_workspace else "",
                    required_check_names=run.required_ci_checks,
                    permitted_skipped_checks=run.permitted_skipped_ci_checks,
                    attempt_number=attempt_no,
                )
            except Exception as exc:  # noqa: BLE001
                log_event(
                    ci_service_logger,
                    logging.ERROR,
                    f"GitHub CI query failed for {run.jira_issue_key} @ {head_sha[:10]}: {scrub_secrets(str(exc))}",
                    service="ci",
                    phase=ExecutionStageName.CI_VERIFICATION.value,
                    event_type="ci_poll_error",
                )
                ci_rec = CIRunRecord(
                    status="unavailable",
                    mode="github_actions",
                    commit_sha=head_sha,
                    attempt_number=attempt_no,
                    failure_classification="infrastructure_error",
                    mandatory_passed=False,
                    summary=f"GitHub CI query failed: {scrub_secrets(str(exc))}",
                )
            last_rec = ci_rec
            run.ci_record = ci_rec
            ci_st = self._stage(run, ExecutionStageName.CI_VERIFICATION)
            ci_st.current_activity = ci_rec.summary
            ci_st.summary = ci_rec.summary
            self.journal.save_run(run)

            if ci_rec.status in {"passed", "failed", "blocked", "unavailable"}:
                return ci_rec
            if time.perf_counter() >= deadline:
                ci_rec.status = "blocked"
                ci_rec.summary = (
                    f"CI monitoring timed out after {settings.ci_poll_timeout_seconds}s while checks "
                    f"remained incomplete ({ci_rec.running_checks} running, {ci_rec.queued_checks} queued)."
                )
                return ci_rec
            time.sleep(min(poll_interval, max(deadline - time.perf_counter(), 0.05)))
        return last_rec  # pragma: no cover

    def _run_ci_verification(self, run: ExecutionRunRecord) -> bool:
        t0 = self._start_stage(
            run,
            ExecutionStageName.CI_VERIFICATION,
            "Monitoring mandatory Pull Request CI checks for the current commit revision.",
        )
        head_sha = run.current_commit_sha or ""
        pr_created = bool(run.pull_request and run.pull_request.created)
        attempt_no = len(run.ci_history) + 1

        use_remote = pr_created and (self.pr_service.is_configured or run.require_remote_ci)
        if use_remote:
            if not self.pr_service.is_configured:
                ci_rec = CIRunRecord(
                    status="blocked",
                    mode="github_actions",
                    commit_sha=head_sha,
                    attempt_number=attempt_no,
                    failure_classification="missing_credentials",
                    mandatory_passed=False,
                    summary=(
                        "Remote CI is mandatory (require_remote_ci=true) but GITHUB_TOKEN is not configured. "
                        "Refusing to silently fall back to local verification."
                    ),
                )
            else:
                ci_rec = self._poll_remote_ci(run, head_sha, attempt_no)
        elif run.require_remote_ci:
            ci_rec = CIRunRecord(
                status="blocked",
                mode="github_actions",
                commit_sha=head_sha,
                attempt_number=attempt_no,
                failure_classification="policy_violation",
                mandatory_passed=False,
                summary="Remote CI is mandatory (require_remote_ci=true), but no remote Pull Request exists.",
            )
        else:
            ci_rec = self._build_local_ci_record(run, head_sha, attempt_no)

        run.ci_record = ci_rec
        run.ci_history.append(ci_rec)
        if ci_rec.queue_seconds is not None:
            run.metrics.ci_queue_seconds = round(
                (run.metrics.ci_queue_seconds or 0.0) + ci_rec.queue_seconds, 3
            )

        elapsed = self._finish_stage(
            run,
            ExecutionStageName.CI_VERIFICATION,
            t0,
            status=(
                ExecutionStageStatus.COMPLETED
                if ci_rec.mandatory_passed
                else (
                    ExecutionStageStatus.BLOCKED
                    if ci_rec.status in {"blocked", "pending", "queued", "unavailable"}
                    else ExecutionStageStatus.FAILED
                )
            ),
            summary=ci_rec.summary,
            error=None if ci_rec.mandatory_passed else ci_rec.summary,
            metadata={
                "commit_sha": head_sha,
                "mode": ci_rec.mode,
                "total_checks": ci_rec.total_checks,
                "passed_checks": ci_rec.passed_checks,
                "failed_checks": ci_rec.failed_checks,
                "missing_mandatory": ci_rec.missing_mandatory_checks,
            },
        )
        run.metrics.ci_execution_seconds = round((run.metrics.ci_execution_seconds or 0.0) + elapsed, 3)
        if not ci_rec.mandatory_passed:
            run.metrics.ci_failure_count += 1
        self.journal.save_run(run)
        return ci_rec.mandatory_passed

    def _run_ci_with_correction_loop(self, run: ExecutionRunRecord) -> bool:
        """Enforce mandatory pre-review CI gate with bounded CI failure correction cycle (Section 14 & 15)."""
        bw = run.branch_workspace
        assert bw is not None
        passed = self._run_ci_verification(run)
        if passed:
            return True

        repo_bundle = build_repository_context_bundle(
            requirement=run.requirement,
            target_repo_path=bw.target_repo_path,
            refresh_github=False,
        )

        # Never bypass remote GitHub CI when a PR exists or remote CI is mandatory (Requirement 9)
        pr_created = bool(run.pull_request and run.pull_request.created)
        if (
            not passed
            and run.continue_on_test_validation_failure
            and not run.require_remote_ci
            and not pr_created
        ):
            if run.ci_record is not None:
                run.ci_record.mandatory_passed = True
                run.ci_record.summary = (
                    run.ci_record.summary
                    + " [Dev/workflow-testing override active: proceeding to Review Agent with failures recorded]"
                )
                self.journal.save_run(run)
            return True

        if (
            not passed
            and run.skip_testing_and_validation
            and not pr_created
            and not run.require_remote_ci
        ):
            # Diagnostic offline run (no PR published yet): record CI as blocked/pending-remote-CI;
            # Review Agent runs ONLY if remote CI passed or no remote PR exists and user is inspecting locally,
            # while Human Approval remains strictly gated by evaluate_final_approval_prerequisites (Req 17)!
            if run.ci_record is not None:
                run.ci_record.status = "pending"
                run.ci_record.mandatory_passed = False
                run.ci_record.summary = (
                    "Local Testing/Validation skipped and no remote GitHub PR published yet; "
                    "mandatory CI verification is pending (final human approval remains disabled)."
                )
                self.journal.save_run(run)
            ci_st = self._stage(run, ExecutionStageName.CI_VERIFICATION)
            ci_st.status = ExecutionStageStatus.BLOCKED
            ci_st.summary = (
                "Pending GitHub CI verification (enable Git Push + PR Creation to run real PR CI checks)."
            )
            self.journal.save_run(run)
            self.journal.append_event(
                run.run_id,
                ExecutionStageName.CI_VERIFICATION.value,
                "warning",
                "Local Testing/Validation skipped without published PR; advancing to diagnostic AI Review while keeping Final Approval blocked until mandatory CI passes.",
            )
            return True

        while not passed:
            ci = run.ci_record
            cls = ci.failure_classification if ci else "infrastructure_error"
            # Infrastructure / auth / permission errors must NOT be routed as coding defects
            if cls in {"infrastructure_error", "missing_credentials", "permission_error", "policy_violation"}:
                self._fail_run(
                    run,
                    f"CI gate blocked ({cls}): {ci.summary if ci else 'Unknown CI block'}",
                    blocked=True,
                )
                return False

            if len(run.correction_history) >= run.max_correction_attempts:
                self._fail_run(
                    run,
                    f"Mandatory CI failed ({ci.summary if ci else 'unknown'}) and correction budget "
                    f"({run.max_correction_attempts}) is exhausted.",
                    blocked=True,
                )
                return False

            _, responsible = classify_ci_failure(
                ci.checks if ci else [],
                ci.workflow_logs_excerpt if ci else "",
            )
            reasons = [
                f"CI check '{c.check_name}' failed: {c.failure_summary or c.conclusion}"
                for c in (ci.checks if ci else [])
                if c.mandatory and c.conclusion not in {"success", None}
            ] or [ci.summary if ci else "Mandatory CI check failed"]

            t_corr = self._start_stage(
                run,
                ExecutionStageName.REVIEW_CORRECTION,
                f"Applying CI failure correction ({cls}) routed to '{responsible}' on '{bw.feature_branch}'.",
            )
            corr_rec = self._apply_targeted_correction(
                run=run,
                phase="ci_failure",
                responsible=responsible,
                reasons=reasons,
                repo_bundle=repo_bundle,
                apply_directly_to_feature=True,
            )
            corr_rec.failure_classification = cls

            # Re-run local tests & validation before pushing correction commit (unless temporarily skipped)
            if not run.skip_testing_and_validation:
                local_ok, val_reasons, _ = self._run_testing_and_validation_once(run)
                if not local_ok:
                    self._finish_stage(
                        run,
                        ExecutionStageName.REVIEW_CORRECTION,
                        t_corr,
                        status=ExecutionStageStatus.FAILED,
                        error="; ".join(val_reasons[:3]),
                    )
                    self._fail_run(run, "Local tests/validation failed during CI correction attempt.", blocked=True)
                    return False

            # New correction commit on SAME feature branch -> automatically invalidates old CI/Review/Approval
            self._run_git_commit(run, attempt=len(run.commits) + 1)
            corr_rec.resulting_commit_sha = run.current_commit_sha

            if run.push_record and run.push_record.pushed and run.current_commit_sha:
                run.push_record = self.git_service.push_feature_branch(
                    feature_workspace=bw.feature_workspace_path,
                    target_cfg=run.target_repo,
                    branch_name=bw.feature_branch,
                    expected_head_sha=run.current_commit_sha,
                    policy_enabled=settings.allow_remote_git_push,
                    user_authorized=run.authorization.authorize_branch_push,
                    previous_published_sha=run.push_record.published_commit_sha,
                )
            if run.pull_request and run.pull_request.created:
                run.pull_request = self.pr_service.create_or_update_pull_request(
                    run=run,
                    policy_enabled=settings.allow_github_pr_creation,
                    user_authorized=run.authorization.authorize_pr_creation,
                )

            run.metrics.ci_rerun_count += 1
            self._finish_stage(
                run,
                ExecutionStageName.REVIEW_CORRECTION,
                t_corr,
                summary=f"CI correction commit {(run.current_commit_sha or '')[:10]} pushed; monitoring fresh CI.",
            )
            passed = self._run_ci_verification(run)
            corr_rec.resolved = passed
            self.journal.save_run(run)

        return True

    def refresh_ci_status(self, run_id: str) -> ExecutionRunRecord:
        """Manually refresh CI checks for an existing run without dispatching duplicate workflows."""
        run = self.journal.get_run(run_id)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")
        head_sha = run.current_commit_sha or ""
        if not head_sha:
            return run
        if run.pull_request and run.pull_request.created and self.pr_service.is_configured:
            ci_rec = self.pr_service.inspect_ci_checks(
                target_cfg=run.target_repo,
                head_commit_sha=head_sha,
                pr_number=run.pull_request.pr_number,
                base_commit_sha=run.branch_workspace.base_commit_sha if run.branch_workspace else "",
                required_check_names=run.required_ci_checks,
                permitted_skipped_checks=run.permitted_skipped_ci_checks,
                attempt_number=len(run.ci_history) + 1,
            )
            run.ci_record = ci_rec
            run.ci_history.append(ci_rec)
            self.journal.save_run(run)
            self.journal.append_event(
                run.run_id,
                ExecutionStageName.CI_VERIFICATION.value,
                "info",
                f"Refreshed CI status on {head_sha[:10]}: {ci_rec.status}.",
            )
        return self.journal.get_run(run_id) or run

    def _run_review_and_correction_loop(self, run: ExecutionRunRecord) -> bool:
        bw = run.branch_workspace
        assert bw is not None
        repo_bundle = build_repository_context_bundle(
            requirement=run.requirement,
            target_repo_path=bw.target_repo_path,
            refresh_github=False,
        )

        while True:
            if self._check_cancelled(run):
                return False

            t_rev = self._start_stage(
                run,
                ExecutionStageName.REVIEW_AGENT,
                f"Reviewing exact commit revision {(run.current_commit_sha or '')[:10]}.",
            )
            head_sha = run.current_commit_sha or ""
            review_diff = run.integration_result.unified_diff if run.integration_result else ""
            review_files = run.integration_result.integrated_files if run.integration_result else []

            # Fetch live PR state from GitHub whenever a remote PR exists (never review outdated local diff)
            if (
                run.pull_request
                and run.pull_request.created
                and run.pull_request.pr_number is not None
                and self.pr_service.is_configured
            ):
                live_pr = self.pr_service.fetch_live_pr_state(
                    target_cfg=run.target_repo,
                    pr_number=run.pull_request.pr_number,
                )
                head_sha = live_pr.get("head_commit_sha") or head_sha
                review_diff = live_pr.get("unified_diff") or review_diff
                review_files = live_pr.get("files") or review_files
                run.current_commit_sha = head_sha
                run.pull_request.head_commit_sha = head_sha

            review = self.review_runner(
                jira_issue_key=run.jira_issue_key,
                requirement=run.requirement,
                approved_plan=run.approved_plan,
                head_commit_sha=head_sha,
                base_commit_sha=bw.base_commit_sha,
                unified_diff=review_diff,
                modified_files=review_files,
                testing_evidence=run.testing_evidence,
                validation_evidence=run.validation_evidence,
                ci_record=run.ci_record,
                correction_history=run.correction_history,
                pr_number=run.pull_request.pr_number if run.pull_request else None,
                pr_url=run.pull_request.pr_url if run.pull_request else None,
            )

            # Publish AI review comments to PR if policy + authorization allow (COMMENT only)
            if run.pull_request and run.pull_request.created and run.pull_request.pr_number is not None:
                published, comment_ids = self.pr_service.publish_ai_review(
                    target_cfg=run.target_repo,
                    pr_number=run.pull_request.pr_number,
                    head_commit_sha=head_sha,
                    review=review,
                    unified_diff=review_diff,
                    policy_enabled=settings.allow_github_pr_review_comments,
                    user_authorized=run.authorization.authorize_pr_review_comments,
                )
                review.published_to_pr = published
                review.published_comment_ids = comment_ids

            run.review_history.append(review)
            run.latest_review = review
            run.metrics.ai_review_seconds = round(
                run.metrics.ai_review_seconds + review.duration_seconds, 3
            )
            run.metrics.review_comment_count = sum(len(r.findings) for r in run.review_history)
            run.metrics.valid_review_findings = sum(r.confirmed_count for r in run.review_history)
            run.metrics.invalid_review_findings = sum(r.unverified_count for r in run.review_history)

            self._finish_stage(
                run,
                ExecutionStageName.REVIEW_AGENT,
                t_rev,
                summary=(
                    f"AI Review verdict='{review.verdict}' on {head_sha[:10]} "
                    f"({review.confirmed_count} confirmed, {review.unverified_count} unverified)."
                ),
            )

            actionable = [
                f for f in review.findings if f.actionable and f.severity in {"critical", "high"}
            ]
            if not actionable:
                # Mark review_correction skipped if never needed
                corr_st = self._stage(run, ExecutionStageName.REVIEW_CORRECTION)
                if corr_st.status == ExecutionStageStatus.PENDING:
                    corr_st.status = ExecutionStageStatus.SKIPPED
                    corr_st.summary = "No actionable critical/high AI review defects required correction."
                    self.journal.save_run(run)
                return True

            if len(run.correction_history) >= run.max_correction_attempts:
                self._fail_run(
                    run,
                    f"AI Review identified {len(actionable)} actionable critical/high defect(s) and "
                    f"bounded correction limit ({run.max_correction_attempts}) is exhausted.",
                    blocked=True,
                )
                return False

            # --- Stage 13: Post-Review Correction Cycle (same feature branch & PR!) ---
            t_corr = self._start_stage(
                run,
                ExecutionStageName.REVIEW_CORRECTION,
                f"Addressing {len(actionable)} actionable AI review finding(s) on existing branch '{bw.feature_branch}'.",
            )
            agents_needed = {f.responsible_agent for f in actionable}
            responsible = "both" if len(agents_needed) > 1 else next(iter(agents_needed))
            reasons = [
                f"[{f.severity.upper()}] {f.file_path}:{f.line_number or ''} — {f.description} "
                f"(Fix: {f.recommended_correction})"
                for f in actionable
            ]
            corr_rec = self._apply_targeted_correction(
                run=run,
                phase="post_review",
                responsible=responsible,
                reasons=reasons,
                repo_bundle=repo_bundle,
                apply_directly_to_feature=True,
            )

            # Re-execute tests & validation on the corrected feature branch (unless temporarily skipped)
            if not run.skip_testing_and_validation:
                passed, val_reasons, _ = self._run_testing_and_validation_once(run)
                if not passed:
                    self._finish_stage(
                        run,
                        ExecutionStageName.REVIEW_CORRECTION,
                        t_corr,
                        status=ExecutionStageStatus.FAILED,
                        error="; ".join(val_reasons[:3]),
                    )
                    self._fail_run(run, "Testing/validation failed during review correction cycle.", blocked=True)
                    return False

            # New correction commit on existing feature branch
            self._run_git_commit(run, attempt=len(run.commits) + 1)
            corr_rec.resulting_commit_sha = run.current_commit_sha
            corr_rec.resolved = True

            # Push updated branch & update existing PR if originally published
            if run.push_record and run.push_record.pushed and run.current_commit_sha:
                run.push_record = self.git_service.push_feature_branch(
                    feature_workspace=bw.feature_workspace_path,
                    target_cfg=run.target_repo,
                    branch_name=bw.feature_branch,
                    expected_head_sha=run.current_commit_sha,
                    policy_enabled=settings.allow_remote_git_push,
                    user_authorized=run.authorization.authorize_branch_push,
                    previous_published_sha=run.push_record.published_commit_sha,
                )
            if run.pull_request and run.pull_request.created:
                run.pull_request = self.pr_service.create_or_update_pull_request(
                    run=run,
                    policy_enabled=settings.allow_github_pr_creation,
                    user_authorized=run.authorization.authorize_pr_creation,
                )

            self._finish_stage(
                run,
                ExecutionStageName.REVIEW_CORRECTION,
                t_corr,
                summary=f"Correction commit {(run.current_commit_sha or '')[:10]} created; re-verifying CI & Review.",
            )
            # Re-verify CI after post-review correction commit (Requirement 14)
            if not self._run_ci_with_correction_loop(run):
                return False
            # Loop continues to re-review the updated head commit SHA

    @staticmethod
    def _compute_review_digest(review: PRReviewRecord | None) -> str:
        if review is None:
            return ""
        payload = {
            "review_id": review.review_id,
            "reviewed_commit_sha": review.reviewed_commit_sha,
            "verdict": review.verdict,
            "findings": [
                {
                    "id": f.finding_id,
                    "severity": f.severity,
                    "file": f.file_path,
                    "line": f.line_number,
                    "confirmed": f.confirmed,
                    "actionable": f.actionable,
                }
                for f in review.findings
            ],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _sign_approval_record(run: ExecutionRunRecord, rec: HumanApprovalRecord) -> str:
        payload = {
            "approval_id": rec.approval_id,
            "run_id": run.run_id,
            "thread_id": run.thread_id or "",
            "jira_issue_key": run.jira_issue_key,
            "repository": rec.repository,
            "feature_branch": rec.feature_branch,
            "pr_number": rec.pr_number,
            "bound_commit_sha": rec.bound_commit_sha,
            "bound_artifact_digest": rec.bound_artifact_digest,
            "bound_plan_digest": rec.bound_plan_digest,
            "bound_review_digest": rec.bound_review_digest,
            "bound_ci_identity": rec.bound_ci_identity,
            "reviewer": rec.reviewer or "",
            "reviewer_identity_type": rec.reviewer_identity_type,
            "decision": rec.decision,
            "decided_at": rec.decided_at or "",
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def _invalidate_human_approval(self, run: ExecutionRunRecord, reason: str) -> None:
        if run.human_approval is None:
            return
        prev = run.human_approval.model_copy(update={"stale": True, "invalidation_reason": reason})
        if (prev.decision != "pending" or prev.approval_id) and not any(
            h.approval_id and h.approval_id == prev.approval_id for h in run.human_approval_history
        ):
            run.human_approval_history.append(prev)
        run.human_approval.stale = True
        run.human_approval.invalidation_reason = reason
        ha_st = self._stage(run, ExecutionStageName.HUMAN_APPROVAL)
        if ha_st.status in {ExecutionStageStatus.COMPLETED, ExecutionStageStatus.AWAITING_HUMAN_APPROVAL}:
            ha_st.invalidated = True
            ha_st.status = ExecutionStageStatus.PENDING
            ha_st.summary = f"Approval invalidated: {reason}"
        log_audit_event(
            "approval_invalidated",
            f"Human approval invalidated for {run.jira_issue_key} ({run.run_id}): {reason}",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=ExecutionStageName.HUMAN_APPROVAL.value,
            level=logging.WARNING,
            extra_data={"approval_id": prev.approval_id, "reason": reason},
        )

    def _enter_human_approval_gate(self, run: ExecutionRunRecord) -> None:
        now = utc_now_iso()
        # Evaluate pre-approval quality snapshot so Quality metrics & gates are ready for HITL 2 (no circular dependency)
        pre_report = self._compute_scoring_snapshot(run)
        run.metrics.scoring_report = pre_report
        score_val = pre_report.get("overall_weighted_score")
        if run.metrics.first_pass_score is None and score_val is not None:
            run.metrics.first_pass_score = score_val
        if score_val is not None:
            run.metrics.final_score = score_val

        # Archive any prior non-pending approval record before opening a fresh approval request
        if (
            run.human_approval is not None
            and run.human_approval.decision != "pending"
            and not any(
                h.approval_id and h.approval_id == run.human_approval.approval_id
                for h in run.human_approval_history
            )
        ):
            run.human_approval_history.append(run.human_approval.model_copy(deep=True))

        st = self._stage(run, ExecutionStageName.HUMAN_APPROVAL)
        st.status = ExecutionStageStatus.AWAITING_HUMAN_APPROVAL
        st.invalidated = False
        st.started_at = now
        st.attempt += 1
        st.summary = (
            f"Awaiting human PR review & approval bound to commit {(run.current_commit_sha or '')[:10]} "
            "(PR is never auto-merged)."
        )
        run.current_stage = ExecutionStageName.HUMAN_APPROVAL
        run.status = ExecutionRunStatus.AWAITING_HUMAN_APPROVAL

        ci = run.ci_record
        ci_identity = ""
        if ci is not None:
            ci_identity = (
                f"{ci.mode}:{ci.workflow_run_id or ci.attempt_number}:{(ci.commit_sha or '')[:12]}"
            )
        repo_ident = (
            (run.pull_request.repository if run.pull_request and run.pull_request.repository else "")
            or run.target_repo.local_path
        )
        run.human_approval = HumanApprovalRecord(
            approval_id=f"hap-{uuid4().hex[:12]}",
            decision="pending",
            bound_commit_sha=run.current_commit_sha or "",
            bound_artifact_digest=(
                run.integration_result.artifact_digest if run.integration_result else ""
            ),
            bound_plan_digest=run.plan_digest,
            bound_review_id=run.latest_review.review_id if run.latest_review else "",
            bound_review_digest=self._compute_review_digest(run.latest_review),
            bound_ci_attempt=ci.attempt_number if ci else 0,
            bound_ci_identity=ci_identity,
            repository=repo_ident,
            feature_branch=run.branch_workspace.feature_branch if run.branch_workspace else "",
            pr_number=run.pull_request.pr_number if run.pull_request else None,
            requested_at=now,
            stale=False,
        )
        self.journal.save_run(run)
        self.journal.append_event(
            run.run_id,
            ExecutionStageName.HUMAN_APPROVAL.value,
            "info",
            st.summary,
            {
                "approval_id": run.human_approval.approval_id,
                "bound_commit_sha": run.current_commit_sha,
                "bound_artifact_digest": run.human_approval.bound_artifact_digest,
            },
        )
        log_audit_event(
            "approval_requested",
            f"HITL 2 human approval requested for {run.jira_issue_key} commit {(run.current_commit_sha or '')[:10]}.",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=ExecutionStageName.HUMAN_APPROVAL.value,
            extra_data={
                "approval_id": run.human_approval.approval_id,
                "bound_commit_sha": run.current_commit_sha,
                "bound_artifact_digest": run.human_approval.bound_artifact_digest,
                "pr_number": run.human_approval.pr_number,
            },
        )

    # ------------------------------------------------------------------
    # Authorization resume & Human PR Approval Gate (Sections 13, 20, 21, 23)
    # ------------------------------------------------------------------

    def authorize_and_resume_publication(
        self,
        run_id: str,
        request: ExecutionAuthorizeRequest,
        *,
        async_execution: bool = True,
    ) -> ExecutionRunRecord:
        run = self.journal.get_run(run_id)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")
        if run.status != ExecutionRunStatus.AWAITING_AUTHORIZATION:
            raise GovernanceViolationError(
                f"Execution run '{run_id}' is not awaiting external write authorization (status={run.status.value})."
            )
        run.authorization.authorize_branch_push = request.authorize_branch_push
        run.authorization.authorize_pr_creation = request.authorize_pr_creation
        run.authorization.authorize_pr_review_comments = request.authorize_pr_review_comments
        run.authorization.authorize_dev_validation = request.authorize_dev_validation
        run.authorization.authorized_by = request.authorized_by
        run.authorization.authorized_at = utc_now_iso()
        run.status = ExecutionRunStatus.RUNNING
        self.journal.save_run(run)
        self.journal.append_event(
            run.run_id,
            ExecutionStageName.GIT_PUSH.value,
            "info",
            f"External publication authorization updated by {request.authorized_by}; resuming workflow.",
        )

        skip_remote = not request.authorize_branch_push
        if async_execution:
            self._launch_background(
                run.run_id,
                lambda rid: self._continue_from_publication(rid, skip_remote_publication=skip_remote),
            )
            return self.journal.get_run(run.run_id) or run

        self._continue_from_publication(run.run_id, skip_remote_publication=skip_remote)
        return self.journal.get_run(run.run_id) or run

    def submit_human_pr_review(
        self,
        run_id: str,
        review_req: HumanPRReviewRequest,
        *,
        async_execution: bool = False,
    ) -> ExecutionRunRecord:
        run = self.journal.get_run(run_id)
        if run is None:
            raise ValueError(f"Execution run '{run_id}' not found.")
        if run.status != ExecutionRunStatus.AWAITING_HUMAN_APPROVAL or run.human_approval is None:
            raise GovernanceViolationError(
                f"Execution run '{run_id}' is not awaiting human approval (status={run.status.value})."
            )

        # Bind human approval strictly to the exact PR head commit SHA, artifact digest & prerequisites
        if run.human_approval.decision != "pending":
            log_audit_event(
                "duplicate_approval_rejected",
                f"Duplicate HITL 2 approval rejected for {run.jira_issue_key} ({run.run_id}).",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={"reviewer": review_req.reviewer, "existing_decision": run.human_approval.decision},
            )
            raise GovernanceViolationError(
                f"Duplicate approval submission rejected: decision '{run.human_approval.decision}' was already recorded."
            )
        expected_sha = run.current_commit_sha or run.human_approval.bound_commit_sha
        if review_req.head_commit_sha.strip() != expected_sha:
            log_audit_event(
                "stale_approval_rejected",
                f"Stale HITL 2 approval rejected for {run.jira_issue_key}: commit mismatch.",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={
                    "reviewer": review_req.reviewer,
                    "submitted_sha": review_req.head_commit_sha.strip()[:12],
                    "expected_sha": expected_sha[:12],
                },
            )
            raise GovernanceViolationError(
                f"Stale approval rejected: submitted commit '{review_req.head_commit_sha[:10]}' does not "
                f"match current PR head commit '{expected_sha[:10]}'. Review the latest revision."
            )
        current_art_digest = (
            run.integration_result.artifact_digest if run.integration_result else ""
        )
        if (
            review_req.expected_artifact_digest
            and current_art_digest
            and review_req.expected_artifact_digest.strip() != current_art_digest
        ):
            log_audit_event(
                "stale_approval_rejected",
                f"Stale HITL 2 approval rejected for {run.jira_issue_key}: artifact digest mismatch.",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={"reviewer": review_req.reviewer},
            )
            raise GovernanceViolationError(
                "Stale approval rejected: submitted artifact digest does not match current integrated artifact."
            )
        if review_req.decision in {"request_changes", "reject"} and not review_req.comments.strip():
            action_label = "Request Changes" if review_req.decision == "request_changes" else "Reject"
            raise GovernanceViolationError(
                f"{action_label} requires reviewer comments explaining the reason or requested edits."
            )
        if review_req.decision == "approve":
            if not review_req.acknowledged_review:
                raise GovernanceViolationError(
                    "Final approval requires explicit review acknowledgement."
                )
            can_approve, unmet = evaluate_final_approval_prerequisites(run)
            if not can_approve:
                raise GovernanceViolationError(
                    "Final approval blocked by unmet mandatory prerequisites: " + "; ".join(unmet)
                )

        now = utc_now_iso()
        waiting_secs = 0.0
        if run.human_approval.requested_at:
            try:
                req_dt = datetime.fromisoformat(run.human_approval.requested_at)
                now_dt = datetime.fromisoformat(now)
                waiting_secs = round(max((now_dt - req_dt).total_seconds(), 0.0), 3)
            except ValueError:
                waiting_secs = 0.0

        if not run.human_approval.approval_id:
            run.human_approval.approval_id = f"hap-{uuid4().hex[:12]}"
        run.human_approval.decision = review_req.decision
        run.human_approval.reviewer = review_req.reviewer
        run.human_approval.reviewer_identity_type = review_req.reviewer_identity_type
        run.human_approval.acknowledged_review = review_req.acknowledged_review
        run.human_approval.comments = review_req.comments.strip()
        run.human_approval.decided_at = now
        run.human_approval.waiting_seconds = waiting_secs
        run.human_approval.active_review_seconds = review_req.active_review_seconds
        run.human_approval.human_modification_seconds = review_req.human_modification_seconds
        run.human_approval.accepted_ai_findings = review_req.accepted_ai_findings
        run.human_approval.disputed_ai_findings = review_req.disputed_ai_findings
        run.human_approval.stale = False
        run.human_approval.signature = self._sign_approval_record(run, run.human_approval)
        run.human_approval_history.append(run.human_approval.model_copy(deep=True))

        run.metrics.human_approval_waiting_seconds = round(
            run.metrics.human_approval_waiting_seconds + waiting_secs, 3
        )
        run.metrics.human_active_review_seconds = round(
            run.metrics.human_active_review_seconds + review_req.active_review_seconds, 3
        )
        run.metrics.human_modification_seconds = round(
            run.metrics.human_modification_seconds + review_req.human_modification_seconds, 3
        )
        run.metrics.human_accepted_ai_findings += review_req.accepted_ai_findings
        run.metrics.human_disputed_ai_findings += review_req.disputed_ai_findings

        st = self._stage(run, ExecutionStageName.HUMAN_APPROVAL)
        st.completed_at = now
        st.duration_seconds = waiting_secs

        if review_req.decision == "reject":
            if run.metrics.first_pass_human_accepted is None:
                run.metrics.first_pass_human_accepted = False
            run.metrics.final_human_accepted = False
            run.metrics.human_rejection_reasons.append(review_req.comments.strip())
            st.status = ExecutionStageStatus.FAILED
            st.summary = f"Rejected by {review_req.reviewer}: {review_req.comments.strip()}"
            run.status = ExecutionRunStatus.REJECTED
            run.failure_reason = st.summary
            self.journal.save_run(run)
            log_audit_event(
                "approval_rejected",
                f"HITL 2 rejected by {review_req.reviewer} for {run.jira_issue_key} ({expected_sha[:10]}).",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={
                    "approval_id": run.human_approval.approval_id,
                    "reviewer": review_req.reviewer,
                    "signature": run.human_approval.signature[:16],
                },
            )
            self._run_scoring_and_reporting(run, final_status=ExecutionRunStatus.REJECTED)
            return self.journal.get_run(run.run_id) or run

        if review_req.decision == "request_changes":
            log_audit_event(
                "changes_requested",
                f"HITL 2 changes requested by {review_req.reviewer} for {run.jira_issue_key} ({expected_sha[:10]}).",
                jira_issue_key=run.jira_issue_key,
                execution_id=run.run_id,
                thread_id=run.thread_id,
                phase=ExecutionStageName.HUMAN_APPROVAL.value,
                level=logging.WARNING,
                extra_data={
                    "approval_id": run.human_approval.approval_id,
                    "reviewer": review_req.reviewer,
                    "trigger_correction": review_req.trigger_correction,
                },
            )
            run.metrics.human_requested_changes_count += 1
            if run.metrics.first_pass_human_accepted is None:
                run.metrics.first_pass_human_accepted = False
            self._invalidate_human_approval(run, f"Changes requested by {review_req.reviewer}")
            if review_req.trigger_correction and review_req.comments.strip() and run.branch_workspace is not None:
                run.metrics.human_correction_cycles += 1
                st.status = ExecutionStageStatus.RETRYING
                st.summary = f"Changes requested by {review_req.reviewer}; running correction cycle."
                run.status = ExecutionRunStatus.RUNNING
                self.journal.save_run(run)
                self.journal.append_event(
                    run.run_id,
                    ExecutionStageName.HUMAN_APPROVAL.value,
                    "warning",
                    f"Human reviewer {review_req.reviewer} requested changes; starting automated correction.",
                )
                repo_bundle = build_repository_context_bundle(
                    requirement=run.requirement,
                    target_repo_path=run.branch_workspace.target_repo_path,
                    refresh_github=False,
                )
                # Route genuine test-only feedback to test_case_agent; application changes to coding_agent
                comment_lower = review_req.comments.lower()
                test_only_tokens = ("src/test/", "test_", "junit", "pytest", "unit test", "test case")
                app_tokens = ("src/main/", "controller", "service", "entity", "model", "validator", "endpoint")
                responsible_agent = (
                    "test_case_agent"
                    if any(tok in comment_lower for tok in test_only_tokens)
                    and not any(tok in comment_lower for tok in app_tokens)
                    else "coding_agent"
                )
                t_corr = self._start_stage(
                    run,
                    ExecutionStageName.REVIEW_CORRECTION,
                    f"Applying human-requested changes from {review_req.reviewer} via {responsible_agent} on '{run.branch_workspace.feature_branch}'.",
                )
                corr_rec = self._apply_targeted_correction(
                    run=run,
                    phase="human_changes",
                    responsible=responsible_agent,
                    reasons=[f"Human reviewer ({review_req.reviewer}) requested: {review_req.comments.strip()}"],
                    repo_bundle=repo_bundle,
                    apply_directly_to_feature=True,
                )
                if not run.skip_testing_and_validation:
                    passed, val_reasons, _ = self._run_testing_and_validation_once(run)
                    if not passed and not run.continue_on_test_validation_failure:
                        self._finish_stage(
                            run,
                            ExecutionStageName.REVIEW_CORRECTION,
                            t_corr,
                            status=ExecutionStageStatus.FAILED,
                            error="; ".join(val_reasons[:3]),
                        )
                        self._fail_run(run, "Testing/validation failed during human-requested correction.", blocked=True)
                        return self.journal.get_run(run.run_id) or run
                self._run_git_commit(run, attempt=len(run.commits) + 1)
                corr_rec.resulting_commit_sha = run.current_commit_sha
                corr_rec.resolved = True
                self._finish_stage(
                    run,
                    ExecutionStageName.REVIEW_CORRECTION,
                    t_corr,
                    summary=f"Applied human-requested changes in commit {(run.current_commit_sha or '')[:10]}.",
                )
                self._continue_from_publication(
                    run.run_id,
                    skip_remote_publication=not (run.push_record and run.push_record.pushed),
                )
                return self.journal.get_run(run.run_id) or run

            st.status = ExecutionStageStatus.BLOCKED
            st.summary = f"Changes requested by {review_req.reviewer}: {review_req.comments.strip()}"
            run.status = ExecutionRunStatus.CHANGES_REQUESTED
            self.journal.save_run(run)
            self.journal.append_event(
                run.run_id,
                ExecutionStageName.HUMAN_APPROVAL.value,
                "warning",
                st.summary,
            )
            return self.journal.get_run(run.run_id) or run

        # Approved! Record acceptance metrics and proceed to DEV Validation -> Scoring & Reporting
        if run.metrics.first_pass_human_accepted is None:
            run.metrics.first_pass_human_accepted = True
        run.metrics.final_human_accepted = True
        st.status = ExecutionStageStatus.COMPLETED
        st.summary = (
            f"Approved by {review_req.reviewer} for commit {expected_sha[:10]} "
            "(PR ready for manual merge; auto-merge disabled)."
        )
        run.status = ExecutionRunStatus.RUNNING
        self.journal.save_run(run)
        self.journal.append_event(run.run_id, ExecutionStageName.HUMAN_APPROVAL.value, "info", st.summary)
        log_audit_event(
            "approval_granted",
            f"HITL 2 approved by {review_req.reviewer} for {run.jira_issue_key} commit {expected_sha[:10]}.",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=ExecutionStageName.HUMAN_APPROVAL.value,
            extra_data={
                "approval_id": run.human_approval.approval_id,
                "reviewer": review_req.reviewer,
                "bound_commit_sha": expected_sha,
                "signature": run.human_approval.signature[:16],
            },
        )

        if async_execution:
            self._launch_background(run.run_id, self._execute_post_approval)
            return self.journal.get_run(run.run_id) or run

        self._execute_post_approval(run.run_id)
        return self.journal.get_run(run.run_id) or run

    def _execute_post_approval(self, run_id: str) -> None:
        run = self.journal.get_run(run_id, include_events=False)
        if run is None or run.branch_workspace is None:
            return
        with log_context(
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=ExecutionStageName.DEV_VALIDATION.value,
        ):
            self._execute_post_approval_body(run)

    def _execute_post_approval_body(self, run: ExecutionRunRecord) -> None:
        assert run.branch_workspace is not None
        try:
            # --- Stage 15: Final DEV Validation ---
            t_dev = self._start_stage(
                run,
                ExecutionStageName.DEV_VALIDATION,
                f"Running isolated DEV validation for approved commit {(run.current_commit_sha or '')[:10]}.",
            )
            dev_rec = self.dev_validation_runner(
                feature_workspace=run.branch_workspace.feature_workspace_path,
                approved_commit_sha=run.current_commit_sha or "",
                policy_enabled=settings.allow_dev_validation_deploy,
                user_authorized=run.authorization.authorize_dev_validation,
            )
            run.dev_validation = dev_rec
            dev_status = (
                ExecutionStageStatus.COMPLETED
                if dev_rec.passed
                else (
                    ExecutionStageStatus.SKIPPED
                    if not dev_rec.executed
                    else ExecutionStageStatus.FAILED
                )
            )
            run.metrics.dev_validation_seconds = self._finish_stage(
                run,
                ExecutionStageName.DEV_VALIDATION,
                t_dev,
                status=dev_status,
                summary=dev_rec.summary,
                error=dev_rec.blocking_reason if dev_status == ExecutionStageStatus.FAILED else None,
            )

            # Cleanup auxiliary parallel worktrees while retaining feature worktree evidence
            self.git_service.cleanup_auxiliary_worktrees(
                run.branch_workspace.target_repo_path,
                run.run_id,
            )

            final_status = (
                ExecutionRunStatus.FAILED
                if dev_status == ExecutionStageStatus.FAILED
                else ExecutionRunStatus.COMPLETED
            )
            self._run_scoring_and_reporting(run, final_status=final_status)
        except Exception as exc:  # noqa: BLE001
            self._fail_run(run, f"Post-approval error ({type(exc).__name__}): {scrub_secrets(str(exc))}")

    def _compute_scoring_snapshot(self, run: ExecutionRunRecord) -> dict[str, Any]:
        test_ev = run.testing_evidence
        val_ev = run.validation_evidence
        ci = run.ci_record
        rev = run.latest_review

        # Requirement 18: mark skipped evaluation criteria as unevaluated unless equivalent
        # independently verified CI evidence is available!
        ci_verified = bool(
            ci and ci.mode == "github_actions" and ci.mandatory_passed and not ci.stale
        )
        ci_categories = {c.category for c in (ci.checks if ci_verified and ci else []) if c.conclusion == "success"}
        unevaluated: list[str] = []

        if run.skip_testing_and_validation and val_ev is None:
            func_ratio: float | None = None
            unevaluated.append("functional_completeness")
        else:
            total_ac = max(len(run.requirement.acceptance_criteria), 1)
            mapped_ac = (
                sum(1 for vals in val_ev.requirement_traceability.values() if vals)
                if val_ev
                else 0
            )
            func_ratio = min(1.0, mapped_ac / total_ac) if val_ev else None
            if func_ratio is None:
                unevaluated.append("functional_completeness")

        if test_ev is not None and test_ev.evidence_verified:
            tests_total: int | None = test_ev.total_tests
            tests_passed: int | None = test_ev.passed_tests
            tests_failed = test_ev.failed_tests
            line_cov = test_ev.line_coverage_percent
        elif ci_verified and ("unit_regression_testing" in ci_categories or "application_build" in ci_categories):
            tests_total = max(ci.passed_checks, 1) if ci else None
            tests_passed = ci.passed_checks if ci else None
            tests_failed = ci.failed_checks if ci else 0
            line_cov = None
        else:
            tests_total = None
            tests_passed = None
            tests_failed = 0
            line_cov = None
            unevaluated.append("testing")

        if val_ev is not None:
            crit_sec = sum(1 for f in val_ev.security_findings if f.get("severity") == "critical") + len(
                val_ev.secret_findings
            )
            high_sec = sum(1 for f in val_ev.security_findings if f.get("severity") == "high")
            maint_count: int | None = len(val_ev.static_findings)
            qual_violations: int | None = len(val_ev.static_findings)
        else:
            crit_sec = 0
            high_sec = 0
            if ci_verified and "code_quality_lint" in ci_categories:
                qual_violations = 0
                maint_count = 0
            else:
                qual_violations = None
                maint_count = None
                unevaluated.extend(["code_quality", "maintainability"])
            if not (ci_verified and ("sast_security" in ci_categories or "secret_scanning" in ci_categories)):
                unevaluated.append("security")

        run.unevaluated_criteria = sorted(set(unevaluated))
        scoring_in = ScoringInput(
            requirement_title=run.requirement.title,
            implementation_artifact_id=(
                run.integration_result.artifact_digest[:16]
                if run.integration_result and run.integration_result.artifact_digest
                else run.run_id
            ),
            functional_completeness_ratio=func_ratio,
            tests_total=tests_total,
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            line_coverage_percent=line_cov,
            new_quality_violations=qual_violations,
            verified_critical_security_findings=crit_sec,
            high_security_findings=high_sec,
            maintainability_violations=maint_count,
            reviewer_agreement_ratio=rev.agreement_ratio if rev else None,
            plan_approved=True,
            upstream_contains_mock=False,
        )
        scored = evaluate_scoring(scoring_in, is_mock=False)
        payload = json.loads(scored.model_dump_json())
        payload["execution_classification"] = run.execution_classification
        payload["benchmark_eligible"] = run.execution_classification == "standard_benchmark"
        payload["unevaluated_criteria"] = run.unevaluated_criteria
        return payload

    def _run_scoring_and_reporting(
        self,
        run: ExecutionRunRecord,
        *,
        final_status: ExecutionRunStatus,
    ) -> None:
        t0 = self._start_stage(
            run,
            ExecutionStageName.SCORING_REPORTING,
            "Computing final quality scores, productivity metrics, and research evidence report.",
        )
        report = self._compute_scoring_snapshot(run)
        run.metrics.scoring_report = report
        run.metrics.final_score = report.get("overall_weighted_score")

        # Separate automated execution duration from human waiting/review/modification effort
        m = run.metrics
        m.automated_execution_seconds = round(
            m.branch_creation_seconds
            + m.parallel_wall_seconds
            + m.integration_seconds
            + m.testing_seconds
            + m.validation_seconds
            + m.commit_and_push_seconds
            + m.pr_creation_seconds
            + (m.ci_queue_seconds or 0.0)
            + (m.ci_execution_seconds or 0.0)
            + m.ai_review_seconds
            + m.dev_validation_seconds,
            3,
        )
        try:
            created_dt = datetime.fromisoformat(run.created_at)
            now_dt = datetime.fromisoformat(utc_now_iso())
            m.total_end_to_end_seconds = round(max((now_dt - created_dt).total_seconds(), 0.0), 3)
        except ValueError:
            m.total_end_to_end_seconds = round(
                m.automated_execution_seconds + m.human_approval_waiting_seconds, 3
            )

        run.status = final_status
        run.completed_at = utc_now_iso()
        self._finish_stage(
            run,
            ExecutionStageName.SCORING_REPORTING,
            t0,
            summary=(
                f"First-pass score={m.first_pass_score}, final score={m.final_score}; "
                f"automated={m.automated_execution_seconds}s, human_active={m.human_active_review_seconds}s."
            ),
        )

    def _fail_run(self, run: ExecutionRunRecord, reason: str, *, blocked: bool = False) -> None:
        run.status = ExecutionRunStatus.BLOCKED if blocked else ExecutionRunStatus.FAILED
        run.failure_reason = reason
        if blocked and reason not in run.blocking_reasons:
            run.blocking_reasons.append(reason)
        run.completed_at = utc_now_iso()
        for st in run.stages:
            if st.status == ExecutionStageStatus.RUNNING:
                st.status = ExecutionStageStatus.BLOCKED if blocked else ExecutionStageStatus.FAILED
                st.completed_at = utc_now_iso()
                st.error = reason
        self.journal.save_run(run)
        self.journal.append_event(run.run_id, run.current_stage.value, "error", reason)
        log_event(
            logger,
            logging.ERROR,
            reason,
            service="orchestrator",
            jira_issue_key=run.jira_issue_key,
            execution_id=run.run_id,
            thread_id=run.thread_id,
            phase=run.current_stage.value,
            event_type="execution_blocked" if blocked else "execution_failed",
        )


_default_orchestrator: ExecutionOrchestrator | None = None


def get_execution_orchestrator() -> ExecutionOrchestrator:
    global _default_orchestrator
    if _default_orchestrator is None:
        _default_orchestrator = ExecutionOrchestrator()
    return _default_orchestrator
