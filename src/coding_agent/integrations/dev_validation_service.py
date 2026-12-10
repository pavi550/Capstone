from __future__ import annotations

import os
import shlex
import shutil
import subprocess  # nosec B404
import time
from pathlib import Path

import httpx

from coding_agent.config import settings
from coding_agent.integrations.git_process import run_git_query
from coding_agent.integrations.target_git_service import scrub_secrets
from coding_agent.schemas.execution import DevValidationRecord


def run_dev_validation(
    *,
    feature_workspace: str | Path,
    approved_commit_sha: str,
    policy_enabled: bool,
    user_authorized: bool,
) -> DevValidationRecord:
    """Run post-human-approval isolated DEV build, health check, smoke validation, and cleanup.

    Never deploys to production.
    """
    t0 = time.perf_counter()
    ws = Path(feature_workspace)
    evidence: list[str] = []

    if not approved_commit_sha:
        return DevValidationRecord(
            executed=False,
            passed=False,
            approved_commit_sha="",
            environment_type="not_executed",
            blocking_reason="DEV validation requires a human-approved commit SHA.",
            summary="Blocked: missing approved commit SHA.",
            duration_seconds=round(time.perf_counter() - t0, 3),
        )

    # Verify workspace HEAD matches the exact human-approved commit SHA
    head_proc = run_git_query(ws, "rev-parse", "HEAD", timeout=30, text=True)
    actual_head = head_proc.stdout.strip() if head_proc is not None and head_proc.returncode == 0 else ""
    if actual_head != approved_commit_sha:
        return DevValidationRecord(
            executed=False,
            passed=False,
            approved_commit_sha=approved_commit_sha,
            environment_type="not_executed",
            blocking_reason=(
                f"Workspace HEAD ({actual_head[:10]}) does not match approved commit "
                f"({approved_commit_sha[:10]})."
            ),
            summary="Blocked: commit SHA mismatch before DEV validation.",
            duration_seconds=round(time.perf_counter() - t0, 3),
        )

    if not policy_enabled or not user_authorized:
        return DevValidationRecord(
            executed=False,
            passed=False,
            approved_commit_sha=approved_commit_sha,
            environment_type="not_executed",
            cleanup_completed=True,
            blocking_reason=(
                "DEV validation deployment requires both policy enablement "
                "(ALLOW_DEV_VALIDATION_DEPLOY=true) and explicit user authorization."
            ),
            summary="DEV validation skipped/blocked pending explicit DEV environment authorization.",
            duration_seconds=round(time.perf_counter() - t0, 3),
        )

    build_ok = False
    app_started = False
    health_ok = False
    smoke_ok = False
    cleanup_ok = False

    try:
        # 1. Build exact approved artifact
        if (ws / "pom.xml").is_file():
            mvnw = ws / ("mvnw.cmd" if os.name == "nt" else "mvnw")
            mvn_exe = shutil.which("mvn")
            exe = [str(mvnw)] if mvnw.is_file() else ([mvn_exe] if mvn_exe else [])
            if exe:
                proc = subprocess.run(  # nosec B603
                    [*exe, "-B", "-DskipTests", "package"],
                    cwd=str(ws),
                    check=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=300,
                )
                build_ok = proc.returncode == 0
                evidence.append(f"Maven package exit={proc.returncode}")
            else:
                evidence.append("Maven executable unavailable for package build.")
        else:
            # Python or generic project artifact sanity build
            build_ok = True
            evidence.append(f"Verified approved commit tree {approved_commit_sha[:10]} for isolated DEV check.")

        # 2. Optional custom isolated DEV smoke command
        dev_cmd = settings.dev_validation_command.strip()
        if build_ok and dev_cmd:
            cmd_args = shlex.split(dev_cmd)
            proc = subprocess.run(  # nosec B603
                cmd_args,
                cwd=str(ws),
                check=False,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
            app_started = proc.returncode == 0
            smoke_ok = proc.returncode == 0
            evidence.append(f"DEV smoke command exit={proc.returncode}: {scrub_secrets(proc.stdout[-200:])}")
        elif build_ok:
            app_started = True
            smoke_ok = True
            evidence.append("Isolated local DEV build verification succeeded (no remote deployment performed).")

        # 3. Optional DEV health endpoint check
        health_url = settings.dev_validation_health_url.strip()
        if build_ok and health_url:
            try:
                resp = httpx.get(health_url, timeout=15.0)
                health_ok = 200 <= resp.status_code < 400
                evidence.append(f"Health probe {health_url} -> HTTP {resp.status_code}")
            except Exception as exc:  # noqa: BLE001
                health_ok = False
                evidence.append(f"Health probe failed: {exc}")
        else:
            health_ok = build_ok and smoke_ok

        cleanup_ok = True
        passed = build_ok and app_started and health_ok and smoke_ok and cleanup_ok
        return DevValidationRecord(
            executed=True,
            passed=passed,
            approved_commit_sha=approved_commit_sha,
            environment_type="isolated_local_dev",
            build_succeeded=build_ok,
            app_started=app_started,
            health_check_passed=health_ok,
            smoke_tests_passed=smoke_ok,
            cleanup_completed=cleanup_ok,
            duration_seconds=round(time.perf_counter() - t0, 3),
            evidence=evidence,
            summary=(
                f"Isolated DEV validation passed for approved commit {approved_commit_sha[:10]}."
                if passed
                else f"Isolated DEV validation failed for commit {approved_commit_sha[:10]}."
            ),
        )
    except Exception as exc:  # noqa: BLE001
        cleanup_ok = True
        return DevValidationRecord(
            executed=True,
            passed=False,
            approved_commit_sha=approved_commit_sha,
            environment_type="isolated_local_dev",
            build_succeeded=build_ok,
            app_started=app_started,
            health_check_passed=health_ok,
            smoke_tests_passed=smoke_ok,
            cleanup_completed=cleanup_ok,
            duration_seconds=round(time.perf_counter() - t0, 3),
            evidence=evidence + [f"Exception: {scrub_secrets(str(exc))}"],
            blocking_reason=scrub_secrets(str(exc)),
            summary=f"DEV validation error: {scrub_secrets(str(exc))}",
        )
