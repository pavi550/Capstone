from __future__ import annotations

import logging
import os
import socket
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from coding_agent.config import settings
from coding_agent.core.logging_config import (
    bind_context_for_worker,
    configure_logging,
    ensure_log_directories,
    flush_all_logs,
    get_logger,
    list_log_sources,
    log_audit_event,
    log_context,
    log_event,
    prune_expired_operational_logs,
    query_log_entries,
    redact_secrets,
    resolve_safe_log_path,
    shutdown_logging,
)
from coding_agent.core.service_manager import (
    OWNER_TAG,
    LifecycleLock,
    ProcessRecord,
    ServiceLifecycleManager,
    ServiceSpec,
)
from coding_agent.main import app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture()
def isolated_log_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    monkeypatch.setattr(settings, "log_level", "DEBUG")
    monkeypatch.setattr(settings, "log_console_enabled", False)
    monkeypatch.setattr(settings, "log_file_enabled", True)
    monkeypatch.setattr(settings, "log_json_enabled", True)
    monkeypatch.setattr(settings, "log_max_bytes", 10 * 1024 * 1024)
    monkeypatch.setattr(settings, "log_backup_count", 3)
    configure_logging(
        service_name="backend",
        log_dir=log_dir,
        level="DEBUG",
        console_enabled=False,
        file_enabled=True,
        json_enabled=True,
        force=True,
    )
    yield log_dir
    shutdown_logging()


# ----------------------------------------------------------------------
# 1. Centralized Logging Framework, Levels, Stack Traces, JSON & Rotation
# ----------------------------------------------------------------------


def test_logger_initialization_and_duplicate_handler_prevention(isolated_log_dir: Path) -> None:
    root = logging.getLogger("coding_agent")
    initial_count = len(root.handlers)
    assert initial_count >= 4
    assert (isolated_log_dir / "services").is_dir()
    assert (isolated_log_dir / "executions").is_dir()

    # Repeated calls (e.g. Streamlit reruns) must NOT duplicate handlers
    for _ in range(5):
        configure_logging(
            service_name="backend",
            log_dir=isolated_log_dir,
            level="DEBUG",
            console_enabled=False,
        )
    assert len(root.handlers) == initial_count


def test_level_filtering_and_error_stack_trace_capture(isolated_log_dir: Path) -> None:
    app_logger = get_logger("coding_agent.orchestrator")
    log_event(app_logger, logging.DEBUG, "debug diagnostic line", event_type="diag")
    log_event(app_logger, logging.INFO, "info workflow started", event_type="start")
    log_event(app_logger, logging.WARNING, "warning retrying call", event_type="warn")

    try:
        raise ValueError("simulated database failure")
    except ValueError:
        app_logger.exception("critical failure during persistence")

    flush_all_logs()

    # All levels present in application log
    all_res = query_log_entries(source="application", log_dir=isolated_log_dir, lines=100)
    messages = [e["message"] for e in all_res["entries"]]
    assert any("debug diagnostic line" in m for m in messages)
    assert any("info workflow started" in m for m in messages)
    assert any("warning retrying call" in m for m in messages)
    assert any("critical failure during persistence" in m for m in messages)

    # Filtering by WARNING excludes DEBUG & INFO
    warn_res = query_log_entries(source="application", level="WARNING", log_dir=isolated_log_dir, lines=100)
    warn_levels = {e["level"] for e in warn_res["entries"]}
    assert warn_levels <= {"WARNING", "ERROR", "CRITICAL"}
    assert "ERROR" in warn_levels

    # errors.log captures ERROR/CRITICAL with stack trace
    err_res = query_log_entries(source="errors", log_dir=isolated_log_dir, lines=50)
    assert err_res["entries"]
    err_entry = err_res["entries"][-1]
    assert err_entry["level"] == "ERROR"
    assert "ValueError: simulated database failure" in (err_entry.get("stack_trace") or "")


def test_secret_redaction_across_patterns_and_configured_secrets(
    isolated_log_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "openai_api_key", "super-secret-configured-value-9988")
    raw = (
        "OpenAI=sk-proj-ABCDEF1234567890ABCDEF123456 "
        "GitHub=ghp_1234567890abcdefghijklmnopqrstuv1234 "
        "Jira=ATATT3xFfGF0secretJiraTokenValue123456 "
        "Google=AIzaSyD123456789012345678901234567890123 "
        "Header=Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        "URL=https://alice:topsecretpass@github.com/org/repo.git "
        "EnvSecret=super-secret-configured-value-9988"
    )
    redacted = redact_secrets(raw)
    for leaked in (
        "sk-proj-ABCDEF1234567890ABCDEF123456",
        "ghp_1234567890abcdefghijklmnopqrstuv1234",
        "ATATT3xFfGF0secretJiraTokenValue123456",
        "AIzaSyD123456789012345678901234567890123",
        "eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "topsecretpass",
        "super-secret-configured-value-9988",
    ):
        assert leaked not in redacted
    assert "[REDACTED]" in redacted

    # Verify secret redaction in written text + JSON log files
    lg = get_logger("coding_agent.service.github")
    log_event(lg, logging.INFO, f"Calling API with {raw}", service="github")
    flush_all_logs()
    gh_txt = (isolated_log_dir / "services" / "github.log").read_text(encoding="utf-8")
    gh_jsonl = (isolated_log_dir / "services" / "github.jsonl").read_text(encoding="utf-8")
    assert "ghp_1234567890" not in gh_txt
    assert "ghp_1234567890" not in gh_jsonl
    assert "super-secret-configured-value-9988" not in gh_txt
    assert "[REDACTED]" in gh_txt


def test_jira_execution_isolation_and_parallel_worker_context(isolated_log_dir: Path) -> None:
    orch_logger = get_logger("coding_agent.orchestrator")

    def _run_fake_execution(jira_key: str, run_id: str) -> None:
        with log_context(
            service="orchestrator",
            jira_issue_key=jira_key,
            execution_id=run_id,
            thread_id=f"thr-{jira_key}",
            phase="orchestrator",
        ):
            log_event(orch_logger, logging.INFO, f"Pipeline started for {jira_key}")

            def _coding() -> None:
                with log_context(phase="coding_agent", agent="coding_agent"):
                    log_event(orch_logger, logging.INFO, f"Coding work exclusively for {jira_key}")

            def _testcase() -> None:
                with log_context(phase="test_case_agent", agent="test_case_agent"):
                    log_event(orch_logger, logging.INFO, f"Test generation exclusively for {jira_key}")

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(bind_context_for_worker(_coding))
                f2 = pool.submit(bind_context_for_worker(_testcase))
                f1.result()
                f2.result()

    # Run two distinct Jira issues concurrently
    with ThreadPoolExecutor(max_workers=2) as outer:
        a = outer.submit(_run_fake_execution, "CP-10", "exec-aaaaaaaaaaaa")
        b = outer.submit(_run_fake_execution, "CP-20", "exec-bbbbbbbbbbbb")
        a.result()
        b.result()

    flush_all_logs()

    cp10 = query_log_entries(
        source="execution",
        jira_key="CP-10",
        execution_id="exec-aaaaaaaaaaaa",
        log_dir=isolated_log_dir,
    )
    cp20 = query_log_entries(
        source="execution",
        jira_key="CP-20",
        execution_id="exec-bbbbbbbbbbbb",
        log_dir=isolated_log_dir,
    )
    cp10_msgs = "\n".join(e["message"] for e in cp10["entries"])
    cp20_msgs = "\n".join(e["message"] for e in cp20["entries"])

    assert "CP-10" in cp10_msgs and "CP-20" not in cp10_msgs
    assert "CP-20" in cp20_msgs and "CP-10" not in cp20_msgs
    assert "Coding work exclusively for CP-10" in cp10_msgs
    assert "Test generation exclusively for CP-10" in cp10_msgs

    # Per-phase files also created cleanly
    coding_phase = query_log_entries(
        source="execution",
        jira_key="CP-10",
        execution_id="exec-aaaaaaaaaaaa",
        phase="coding_agent",
        log_dir=isolated_log_dir,
    )
    assert any("Coding work exclusively for CP-10" in e["message"] for e in coding_phase["entries"])


def test_log_rotation_and_audit_retention_protection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_dir = tmp_path / "rot_logs"
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    configure_logging(
        service_name="backend",
        log_dir=log_dir,
        level="INFO",
        console_enabled=False,
        max_bytes=600,
        backup_count=2,
        force=True,
    )
    lg = get_logger("coding_agent.backend")
    for idx in range(30):
        log_event(lg, logging.INFO, f"Rotation payload line #{idx} " + ("X" * 60))
    log_audit_event(
        "approval_granted",
        "Approved CP-99 commit abcdef1234",
        jira_issue_key="CP-99",
        execution_id="exec-999999999999",
    )
    flush_all_logs()

    # Backup rotated file must exist
    assert (log_dir / "application.log.1").is_file()

    # Backdate both a rotated operational log and audit.log to 45 days ago
    old_mtime = time.time() - (45 * 86400)
    rot_file = log_dir / "application.log.1"
    audit_file = log_dir / "audit.log"
    os.utime(rot_file, (old_mtime, old_mtime))
    os.utime(audit_file, (old_mtime, old_mtime))

    removed = prune_expired_operational_logs(
        log_dir=log_dir,
        retention_days=30,
        active_run_ids={"exec-999999999999"},
    )
    assert "application.log.1" in removed
    assert not rot_file.exists()
    # Audit log is NEVER pruned
    assert audit_file.is_file()
    shutdown_logging()


def test_path_traversal_prevention_and_log_api_endpoints(isolated_log_dir: Path) -> None:
    ensure_log_directories(isolated_log_dir)
    with pytest.raises(ValueError):
        resolve_safe_log_path(isolated_log_dir, "../secrets.txt")
    with pytest.raises(ValueError):
        resolve_safe_log_path(isolated_log_dir, "executions/../audit.log")

    log_audit_event(
        "plan_approved",
        "HITL 1 plan approved for CP-5",
        jira_issue_key="CP-5",
        execution_id="exec-555555555555",
    )
    with log_context(jira_issue_key="CP-5", execution_id="exec-555555555555", phase="coding_agent"):
        log_event(get_logger("coding_agent.orchestrator"), logging.INFO, "API test entry for CP-5")
    flush_all_logs()

    client = TestClient(app)

    # /logs/sources lists core + discovered executions
    r_src = client.get("/logs/sources")
    assert r_src.status_code == 200
    assert any(item["jira_issue_key"] == "CP-5" for item in r_src.json()["executions"])

    # /logs/executions/{jira}/{run}
    r_exec = client.get("/logs/executions/CP-5/exec-555555555555")
    assert r_exec.status_code == 200
    assert any("API test entry for CP-5" in e["message"] for e in r_exec.json()["entries"])

    # Path traversal via API is rejected with 400
    r_bad = client.get("/logs/entries", params={"source": "execution", "jira_key": "..", "run_id": "exec-1"})
    assert r_bad.status_code == 400

    # Audit log requires operator role header
    r_audit_denied = client.get("/logs/entries", params={"source": "audit"})
    assert r_audit_denied.status_code == 403

    r_audit_ok = client.get(
        "/logs/entries",
        params={"source": "audit"},
        headers={"X-Operator-Role": "admin"},
    )
    assert r_audit_ok.status_code == 200
    assert any("HITL 1 plan approved for CP-5" in e["message"] for e in r_audit_ok.json()["entries"])

    # Sanitized download endpoint works
    r_dl = client.get("/logs/download", params={"source": "application", "format_type": "text"})
    assert r_dl.status_code == 200
    assert "API test entry for CP-5" in r_dl.text


# ----------------------------------------------------------------------
# 2. Service Lifecycle Management Tests (Isolated Ephemeral HTTP Server)
# ----------------------------------------------------------------------


def _make_dummy_server_spec(tmp_path: Path, name: str, port: int) -> ServiceSpec:
    script = tmp_path / f"dummy_{name}.py"
    script.write_text(
        "import http.server, json, sys\n"
        "port = int(sys.argv[1])\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.end_headers()\n"
        "        self.wfile.write(json.dumps({'status': 'ok'}).encode())\n"
        "    def log_message(self, *args): pass\n"
        "http.server.ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()\n",
        encoding="utf-8",
    )
    return ServiceSpec(
        name=name,
        host="127.0.0.1",
        port=port,
        health_path="/health",
        command=[sys.executable, str(script), str(port)],
        signature_tokens=[f"dummy_{name}.py"],
        log_file=str(tmp_path / "logs" / f"{name}.log"),
    )


def test_service_lifecycle_start_duplicate_restart_and_stop(tmp_path: Path) -> None:
    port_b = _free_port()
    port_f = _free_port()
    specs = {
        "backend": _make_dummy_server_spec(tmp_path, "backend", port_b),
        "frontend": _make_dummy_server_spec(tmp_path, "frontend", port_f),
    }
    mgr = ServiceLifecycleManager(
        repo_root=tmp_path,
        runtime_dir=tmp_path / "runtime",
        log_dir=tmp_path / "logs",
        service_specs=specs,
        journal_db_path=tmp_path / "missing.sqlite3",
    )

    try:
        # Start both services
        ok, msgs, statuses = mgr.start_services(timeout_seconds=15.0, check_default_imports=False)
        assert ok, f"Start failed: {msgs}"
        by_name = {s.service_name: s for s in statuses}
        assert by_name["backend"].state == "running_healthy"
        assert by_name["frontend"].state == "running_healthy"
        orig_backend_pid = by_name["backend"].pid
        assert orig_backend_pid is not None

        # Duplicate start must NOT spawn a second backend process
        ok2, msgs2, statuses2 = mgr.start_services(timeout_seconds=15.0, check_default_imports=False)
        assert ok2
        assert any("already running and healthy" in m for m in msgs2)
        assert {s.service_name: s.pid for s in statuses2}["backend"] == orig_backend_pid

        # Clean restart replaces process with a fresh healthy PID
        ok3, msgs3, statuses3 = mgr.restart_services(timeout_seconds=15.0, check_default_imports=False)
        assert ok3, f"Restart failed: {msgs3}"
        assert {s.service_name: s.state for s in statuses3}["backend"] == "running_healthy"

        # Clean stop shuts down both and cleans metadata
        ok4, msgs4, statuses4 = mgr.stop_services()
        assert ok4, f"Stop failed: {msgs4}"
        assert all(s.state == "stopped" for s in statuses4)
        assert not (tmp_path / "runtime" / "backend.json").exists()
    finally:
        mgr.stop_services(force=True)


def test_service_lifecycle_port_conflict_stale_pid_and_unrelated_process_protection(tmp_path: Path) -> None:
    # Occupy an ephemeral port with a raw socket (simulating an unrelated process)
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    blocked_port = int(blocker.getsockname()[1])

    try:
        specs = {
            "backend": _make_dummy_server_spec(tmp_path, "backend", blocked_port),
        }
        mgr = ServiceLifecycleManager(
            repo_root=tmp_path,
            runtime_dir=tmp_path / "runtime",
            log_dir=tmp_path / "logs",
            service_specs=specs,
            journal_db_path=tmp_path / "missing.sqlite3",
        )

        # Port conflict detected clearly on status & start
        st = mgr.get_service_status("backend")
        assert st.state == "port_conflict"

        ok, msgs, _ = mgr.start_services(timeout_seconds=5.0, check_default_imports=False)
        assert not ok
        assert any("already occupied" in m for m in msgs)

        # Unrelated process protection: write a bogus PID record pointing to THIS pytest process
        # whose command line does NOT match dummy_backend.py!
        bogus = ProcessRecord(
            service_name="backend",
            pid=os.getpid(),
            executable=sys.executable,
            cmdline=["unrelated"],
            port=blocked_port,
            host="127.0.0.1",
            health_url=f"http://127.0.0.1:{blocked_port}/health",
            started_at="2026-01-01T00:00:00+00:00",
            owner_tag=OWNER_TAG,
            signature_tokens=["dummy_backend.py"],
        )
        mgr.write_record(bogus)
        assert mgr.is_owned_process(bogus) is False

        # stop_services MUST remove the stale record without killing our current pytest process!
        stop_ok, stop_msgs, _ = mgr.stop_services()
        assert stop_ok
        assert any("Stale record removed" in m for m in stop_msgs)
        assert not (tmp_path / "runtime" / "backend.json").exists()
    finally:
        blocker.close()


def test_service_lifecycle_blocks_stop_during_active_execution_unless_forced(tmp_path: Path) -> None:
    db_path = tmp_path / "journal.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE execution_runs (run_id TEXT PRIMARY KEY, status TEXT)")
    conn.execute("INSERT INTO execution_runs (run_id, status) VALUES ('exec-active1', 'running')")
    conn.commit()
    conn.close()

    port = _free_port()
    mgr = ServiceLifecycleManager(
        repo_root=tmp_path,
        runtime_dir=tmp_path / "runtime",
        log_dir=tmp_path / "logs",
        service_specs={"backend": _make_dummy_server_spec(tmp_path, "backend", port)},
        journal_db_path=db_path,
    )

    ok_stop, msgs_stop, _ = mgr.stop_services(force=False)
    assert not ok_stop
    assert any("active SDLC execution" in m for m in msgs_stop)

    # Restart must abort cleanly if stop is blocked (never spawn duplicate)
    ok_restart, msgs_restart, _ = mgr.restart_services(force=False, check_default_imports=False)
    assert not ok_restart
    assert any("Restart aborted" in m for m in msgs_restart)

    # --force overrides cleanly
    ok_forced, _, _ = mgr.stop_services(force=True)
    assert ok_forced


def test_lifecycle_lock_prevents_concurrent_operation(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    lock1 = LifecycleLock(runtime_dir)
    lock2 = LifecycleLock(runtime_dir)
    with lock1, pytest.raises(RuntimeError, match="already in progress"):
        lock2.acquire()
    # Released cleanly after context exit
    with lock2:
        assert (runtime_dir / ".lifecycle.lock").is_file()


# ----------------------------------------------------------------------
# 3. Streamlit Centralized Log Viewer Integration Check
# ----------------------------------------------------------------------


def test_streamlit_centralized_log_viewer_renders_without_errors(isolated_log_dir: Path) -> None:
    from streamlit.testing.v1 import AppTest

    log_event(get_logger("coding_agent.frontend"), logging.INFO, "Streamlit viewer smoke entry")
    log_event(get_logger("coding_agent.orchestrator"), logging.WARNING, "Sample warning entry")
    flush_all_logs()

    at = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "ui" / "app.py"), default_timeout=20)
    at.session_state["dashboard_execution_mode"] = "Centralized Log Viewer"
    at.run()
    assert not at.exception, f"Unexpected Streamlit exception: {at.exception}"

    # Verify viewer title and metrics rendered cleanly
    titles = [t.value for t in at.title]
    assert any("Centralized Log Viewer" in t for t in titles)
    assert list_log_sources(log_dir=isolated_log_dir)["streams"]
