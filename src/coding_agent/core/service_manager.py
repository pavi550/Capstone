from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import logging
import os
import shutil
import signal
import socket
import sqlite3
import subprocess  # nosec B404
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

import requests

from coding_agent.config import settings
from coding_agent.core.logging_config import (
    configure_logging,
    ensure_log_directories,
    get_logger,
    log_event,
    query_log_entries,
    resolve_source_log_file,
)

OWNER_TAG = "capstone-agentic-sdlc"
logger = get_logger("coding_agent.lifecycle")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def resolve_repo_root(explicit_root: str | Path | None = None) -> Path:
    if explicit_root is not None:
        return Path(explicit_root).resolve()
    return Path(__file__).resolve().parents[3]


def resolve_python_executable(repo_root: Path) -> Path:
    candidates = (
        [repo_root / ".venv" / "Scripts" / "python.exe", repo_root / "venv" / "Scripts" / "python.exe"]
        if os.name == "nt"
        else [repo_root / ".venv" / "bin" / "python", repo_root / "venv" / "bin" / "python"]
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return Path(sys.executable)


@dataclass
class ServiceSpec:
    name: str
    host: str
    port: int
    health_path: str
    command: list[str]
    signature_tokens: list[str]
    log_file: str
    url: str = ""

    def __post_init__(self) -> None:
        if not self.url:
            self.url = f"http://{self.host}:{self.port}"

    @property
    def health_url(self) -> str:
        return f"http://{self.host}:{self.port}{self.health_path}"


@dataclass
class ProcessRecord:
    service_name: str
    pid: int
    executable: str
    cmdline: list[str]
    port: int
    host: str
    health_url: str
    started_at: str
    owner_tag: str = OWNER_TAG
    signature_tokens: list[str] = field(default_factory=list)
    log_file: str = ""
    create_time: float | None = None
    children: list[int] = field(default_factory=list)


@dataclass
class ServiceStatus:
    service_name: str
    state: str  # running_healthy | running_unhealthy | starting | stopped | port_conflict | unknown
    pid: int | None
    port: int
    url: str
    health_url: str
    started_at: str | None = None
    uptime_seconds: float | None = None
    log_file: str = ""
    message: str = ""
    health_payload: dict[str, Any] | None = None


def build_default_service_specs(
    repo_root: Path,
    *,
    python_exe: Path | None = None,
    backend_host: str | None = None,
    backend_port: int | None = None,
    frontend_host: str | None = None,
    frontend_port: int | None = None,
    log_dir: Path | None = None,
    reload_backend: bool = False,
) -> dict[str, ServiceSpec]:
    py = str(python_exe or resolve_python_executable(repo_root))
    b_host = backend_host or settings.backend_host
    b_port = int(backend_port if backend_port is not None else settings.backend_port)
    f_host = frontend_host or settings.frontend_host
    f_port = int(frontend_port if frontend_port is not None else settings.frontend_port)
    resolved_log_dir = (log_dir or (repo_root / settings.log_dir)).resolve()

    backend_cmd = [
        py,
        "-m",
        "uvicorn",
        "coding_agent.main:app",
        "--host",
        b_host,
        "--port",
        str(b_port),
    ]
    if reload_backend:
        backend_cmd.append("--reload")

    frontend_cmd = [
        py,
        "-m",
        "streamlit",
        "run",
        str(repo_root / "ui" / "app.py"),
        "--server.address",
        f_host,
        "--server.port",
        str(f_port),
        "--server.headless",
        "true",
    ]

    return {
        "backend": ServiceSpec(
            name="backend",
            host=b_host,
            port=b_port,
            health_path="/health",
            command=backend_cmd,
            signature_tokens=["uvicorn", "coding_agent.main:app"],
            log_file=str(resolved_log_dir / "backend.log"),
        ),
        "frontend": ServiceSpec(
            name="frontend",
            host=f_host,
            port=f_port,
            health_path="/_stcore/health",
            command=frontend_cmd,
            signature_tokens=["streamlit", "ui/app.py"],
            log_file=str(resolved_log_dir / "frontend.log"),
        ),
    }


def is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) == 0:
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    with contextlib.suppress(ChildProcessError, OSError):
        reaped_pid, _ = os.waitpid(pid, os.WNOHANG)
        if reaped_pid == pid:
            return False
    stat_path = Path(f"/proc/{int(pid)}/stat")
    if stat_path.is_file():
        with contextlib.suppress(OSError, IndexError):
            state_token = stat_path.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()[0]
            if state_token in {"Z", "X", "x"}:
                return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def get_process_create_time(pid: int) -> float | None:
    """Return OS-level process creation timestamp (immune to PID reuse)."""
    if not is_pid_running(pid):
        return None
    if os.name == "nt":
        class _FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            creation = _FILETIME()
            exit_ft = _FILETIME()
            kernel_ft = _FILETIME()
            user_ft = _FILETIME()
            if kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_ft),
                ctypes.byref(kernel_ft),
                ctypes.byref(user_ft),
            ) == 0:
                return None
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            # Convert 100-ns ticks since 1601-01-01 to Unix epoch seconds
            return (ticks / 10_000_000.0) - 11644473600.0
        finally:
            kernel32.CloseHandle(handle)
    stat_path = Path(f"/proc/{int(pid)}/stat")
    if stat_path.is_file():
        with contextlib.suppress(OSError, ValueError, IndexError):
            parts = stat_path.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
            return float(parts[19])
    return None


def get_process_executable(pid: int) -> str | None:
    """Return the OS-level executable image path for a running PID."""
    if not is_pid_running(pid):
        return None
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            buf_size = ctypes.c_uint32(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size)) != 0:
                return buf.value
            return None
        finally:
            kernel32.CloseHandle(handle)
    exe_link = Path(f"/proc/{int(pid)}/exe")
    with contextlib.suppress(OSError):
        if exe_link.exists():
            return str(exe_link.resolve())
    return None


def get_process_cmdline(pid: int) -> str | None:
    """Return the OS command line string for a PID if inspectable, else None."""
    if not is_pid_running(pid):
        return None
    if os.name == "nt":
        ps_exe = shutil.which("powershell")
        if not ps_exe:
            return None
        try:
            proc = subprocess.run(  # nosec B603
                [
                    ps_exe,
                    "-NoProfile",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            out = (proc.stdout or "").strip()
            return out or None
        except Exception:  # noqa: BLE001
            return None
    proc_path = Path(f"/proc/{int(pid)}/cmdline")
    if proc_path.is_file():
        try:
            raw = proc_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            return raw or None
        except OSError:
            return None
    ps_unix = shutil.which("ps")
    if not ps_unix:
        return None
    try:
        proc = subprocess.run(  # nosec B603
            [ps_unix, "-p", str(int(pid)), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        out = (proc.stdout or "").strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


def is_port_listening(host: str, port: int, timeout: float = 0.5) -> bool:
    clean_host = host.strip()
    is_wildcard_v4 = clean_host.split(".") == ["0", "0", "0", "0"]
    probe_host = "127.0.0.1" if (clean_host in {"::", ""} or is_wildcard_v4) else clean_host
    try:
        with socket.create_connection((probe_host, int(port)), timeout=timeout):
            return True
    except OSError:
        pass
    # Fallback bind probe catches listening sockets with full accept queues or busy ports
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            elif os.name != "nt":
                # Ignore TIME_WAIT leftovers from a just-stopped server while still failing on active listeners.
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((probe_host, int(port)))
            return False
    except OSError:
        return True


def http_health_check(url: str, timeout: float = 2.0) -> tuple[bool, dict[str, Any] | None, str | None]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        return False, None, f"Unsupported health check URL scheme: {parsed.scheme!r}"
    try:
        resp = requests.get(url, timeout=timeout)
        status = int(resp.status_code)
        body = (resp.text or "").strip()
        if 200 <= status < 300:
            payload: dict[str, Any] | None = None
            if body.startswith("{"):
                with contextlib.suppress(json.JSONDecodeError):
                    payload = json.loads(body)
            elif body:
                payload = {"body": body[:200]}
            return True, payload, None
        return False, None, f"HTTP {status}"
    except requests.RequestException as exc:
        return False, None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, None, str(exc)


class LifecycleLock:
    """Atomic file lock preventing duplicate concurrent start/stop/restart operations."""

    def __init__(self, runtime_dir: Path, stale_seconds: float = 120.0) -> None:
        self.lock_path = runtime_dir / ".lifecycle.lock"
        self.stale_seconds = stale_seconds
        self._acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump({"pid": os.getpid(), "acquired_at": _utc_now_iso()}, handle)
                self._acquired = True
                return
            except FileExistsError:
                if self._reclaim_if_stale():
                    continue
                raise RuntimeError(
                    f"Another service lifecycle command is already in progress ({self.lock_path})."
                ) from None

    def _reclaim_if_stale(self) -> bool:
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            owner_pid = int(data.get("pid", 0))
            if owner_pid > 0 and is_pid_running(owner_pid):
                return False
        except Exception:  # noqa: BLE001
            try:
                age = time.time() - self.lock_path.stat().st_mtime
                if age < self.stale_seconds:
                    return False
            except OSError:
                return True
        with contextlib.suppress(OSError):
            self.lock_path.unlink()
        return True

    def release(self) -> None:
        if self._acquired:
            with contextlib.suppress(OSError):
                self.lock_path.unlink()
            self._acquired = False

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.release()


class ServiceLifecycleManager:
    """Cross-platform lifecycle manager for Capstone FastAPI backend & Streamlit frontend."""

    def __init__(
        self,
        *,
        repo_root: str | Path | None = None,
        runtime_dir: str | Path | None = None,
        log_dir: str | Path | None = None,
        service_specs: dict[str, ServiceSpec] | None = None,
        journal_db_path: str | Path | None = None,
        cmdline_inspector: Any | None = None,
        pid_checker: Any | None = None,
    ) -> None:
        self.repo_root = resolve_repo_root(repo_root)
        self.runtime_dir = (
            Path(runtime_dir).resolve()
            if runtime_dir is not None
            else (self.repo_root / settings.runtime_dir).resolve()
        )
        self.log_dir = (
            Path(log_dir).resolve()
            if log_dir is not None
            else (self.repo_root / settings.log_dir).resolve()
        )
        self.journal_db_path = (
            Path(journal_db_path).resolve()
            if journal_db_path is not None
            else (self.repo_root / settings.execution_db_path).resolve()
        )
        self.specs = service_specs or build_default_service_specs(
            self.repo_root,
            log_dir=self.log_dir,
        )
        self._cmdline_inspector = cmdline_inspector or get_process_cmdline
        self._pid_checker = pid_checker or is_pid_running

    # ------------------------------------------------------------------
    # Metadata & ownership helpers
    # ------------------------------------------------------------------

    def record_path(self, service_name: str) -> Path:
        return self.runtime_dir / f"{service_name}.json"

    def write_record(self, record: ProcessRecord) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        target = self.record_path(record.service_name)
        tmp = self.runtime_dir / f".{record.service_name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(asdict(record), indent=2), encoding="utf-8")
        os.replace(tmp, target)

    def read_record(self, service_name: str) -> ProcessRecord | None:
        path = self.record_path(service_name)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return ProcessRecord(**raw)
        except Exception:  # noqa: BLE001
            return None

    def remove_record(self, service_name: str) -> None:
        with contextlib.suppress(OSError):
            self.record_path(service_name).unlink()

    def is_owned_process(self, record: ProcessRecord) -> bool:
        """Verify PID is alive and belongs to the expected Capstone service (never unrelated processes)."""
        if record.owner_tag != OWNER_TAG:
            return False
        if not self._pid_checker(record.pid):
            return False
        live_cmd = self._cmdline_inspector(record.pid)
        if live_cmd:
            normalized = live_cmd.replace("\\", "/").lower()
            tokens = [t.replace("\\", "/").lower() for t in record.signature_tokens if t]
            if not tokens:
                return False
            return all(tok in normalized for tok in tokens)

        # Fallback when WMI/cmdline inspection is restricted (e.g., Windows AppContainer sandbox):
        # require BOTH exact OS kernel process creation time match AND executable basename match.
        if record.create_time is None:
            return False
        live_ct = get_process_create_time(record.pid)
        if live_ct is None or abs(live_ct - record.create_time) > 0.05:
            return False
        live_exe = get_process_executable(record.pid)
        if live_exe and record.executable:
            return Path(live_exe).name.lower() == Path(record.executable).name.lower()
        return False

    # ------------------------------------------------------------------
    # Active execution detection (prevent accidental mid-run termination)
    # ------------------------------------------------------------------

    def detect_active_executions(self) -> list[str]:
        active_ids: list[str] = []
        # 1. Check live SQLite execution journal if present
        if self.journal_db_path.is_file():
            try:
                conn = sqlite3.connect(str(self.journal_db_path), timeout=2.0)
                try:
                    rows = conn.execute(
                        "SELECT run_id FROM execution_runs WHERE status IN ('queued', 'running', 'retrying')"
                    ).fetchall()
                    active_ids.extend(str(r[0]) for r in rows if r and r[0])
                finally:
                    conn.close()
            except sqlite3.Error:
                pass
        # 2. Also inspect backend /health/details active_executions counter
        backend = self.specs.get("backend")
        if backend and not active_ids:
            details_url = f"http://{backend.host}:{backend.port}/health/details"
            ok, payload, _ = http_health_check(details_url, timeout=1.5)
            if ok and isinstance(payload, dict):
                count = int(payload.get("active_executions") or 0)
                if count > 0:
                    active_ids.append(f"{count}-active-backend-run(s)")
        return active_ids

    # ------------------------------------------------------------------
    # Status inspection
    # ------------------------------------------------------------------

    def get_service_status(self, service_name: str) -> ServiceStatus:
        spec = self.specs[service_name]
        record = self.read_record(service_name)
        port_open = is_port_listening(spec.host, spec.port)

        if record is not None:
            owned = self.is_owned_process(record)
            if owned:
                healthy, payload, err = http_health_check(spec.health_url, timeout=2.0)
                uptime = None
                with contextlib.suppress(ValueError):
                    started = datetime.fromisoformat(record.started_at)
                    uptime = round(max((datetime.now(UTC) - started).total_seconds(), 0.0), 1)
                if healthy:
                    return ServiceStatus(
                        service_name=service_name,
                        state="running_healthy",
                        pid=record.pid,
                        port=spec.port,
                        url=spec.url,
                        health_url=spec.health_url,
                        started_at=record.started_at,
                        uptime_seconds=uptime,
                        log_file=record.log_file or spec.log_file,
                        message="Healthy",
                        health_payload=payload,
                    )
                return ServiceStatus(
                    service_name=service_name,
                    state="running_unhealthy" if port_open else "starting",
                    pid=record.pid,
                    port=spec.port,
                    url=spec.url,
                    health_url=spec.health_url,
                    started_at=record.started_at,
                    uptime_seconds=uptime,
                    log_file=record.log_file or spec.log_file,
                    message=f"Process alive (PID {record.pid}) but health check failed: {err or 'unready'}",
                )
            # Record exists but PID is dead or reused by unrelated process
            stale_msg = (
                f"Stale PID record ({record.pid}) no longer belongs to Capstone {service_name}."
            )
            if port_open:
                return ServiceStatus(
                    service_name=service_name,
                    state="port_conflict",
                    pid=None,
                    port=spec.port,
                    url=spec.url,
                    health_url=spec.health_url,
                    log_file=spec.log_file,
                    message=f"{stale_msg} Port {spec.port} is occupied by another process.",
                )
            return ServiceStatus(
                service_name=service_name,
                state="stopped",
                pid=None,
                port=spec.port,
                url=spec.url,
                health_url=spec.health_url,
                log_file=spec.log_file,
                message=stale_msg,
            )

        if port_open:
            healthy, payload, _ = http_health_check(spec.health_url, timeout=1.5)
            return ServiceStatus(
                service_name=service_name,
                state="port_conflict",
                pid=None,
                port=spec.port,
                url=spec.url,
                health_url=spec.health_url,
                log_file=spec.log_file,
                message=(
                    f"Port {spec.port} is already in use by an unmanaged process"
                    + (" (responds to health endpoint)." if healthy else ".")
                ),
                health_payload=payload,
            )

        return ServiceStatus(
            service_name=service_name,
            state="stopped",
            pid=None,
            port=spec.port,
            url=spec.url,
            health_url=spec.health_url,
            log_file=spec.log_file,
            message="Stopped",
        )

    def get_all_statuses(self) -> list[ServiceStatus]:
        order = [name for name in ("backend", "frontend") if name in self.specs]
        for name in self.specs:
            if name not in order:
                order.append(name)
        return [self.get_service_status(name) for name in order]

    # ------------------------------------------------------------------
    # Start / Stop / Restart
    # ------------------------------------------------------------------

    def validate_environment(self, *, check_default_imports: bool = True) -> list[str]:
        issues: list[str] = []
        py = resolve_python_executable(self.repo_root)
        if not py.is_file():
            issues.append(f"Python executable not found: {py}")
        if check_default_imports:
            missing: list[str] = []
            for mod in ("fastapi", "uvicorn", "streamlit", "defusedxml", "coding_agent.main"):
                try:
                    __import__(mod)
                except Exception as exc:  # noqa: BLE001
                    missing.append(mod)
                    issues.append(f"Required module '{mod}' is not importable: {exc}")
            if missing:
                issues.append(
                    f"Install missing project dependencies with: {py} -m pip install -e \".[dev]\""
                )
        return issues

    def _spawn_service(
        self,
        spec: ServiceSpec,
        *,
        debug: bool = False,
        extra_env: dict[str, str] | None = None,
    ) -> ProcessRecord:
        ensure_log_directories(self.log_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        console_log = self.log_dir / f"{spec.name}_startup.log"

        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["LOG_DIR"] = str(self.log_dir)
        env["RUNTIME_DIR"] = str(self.runtime_dir)
        env["CAPSTONE_SERVICE_OWNER"] = OWNER_TAG
        if debug:
            env["LOG_LEVEL"] = "DEBUG"
        if extra_env:
            env.update(extra_env)

        popen_kwargs: dict[str, Any] = {
            "cwd": str(self.repo_root),
            "env": env,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        else:
            popen_kwargs["start_new_session"] = True

        with console_log.open("a", encoding="utf-8") as log_handle:
            proc = subprocess.Popen(  # nosec B603
                spec.command,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                **popen_kwargs,
            )

        kernel_create_time = get_process_create_time(proc.pid)
        rec = ProcessRecord(
            service_name=spec.name,
            pid=proc.pid,
            executable=str(spec.command[0]),
            cmdline=list(spec.command),
            port=spec.port,
            host=spec.host,
            health_url=spec.health_url,
            started_at=_utc_now_iso(),
            owner_tag=OWNER_TAG,
            signature_tokens=list(spec.signature_tokens),
            log_file=spec.log_file,
            create_time=kernel_create_time,
        )
        self.write_record(rec)
        log_event(
            logger,
            logging.INFO,
            f"Spawned service '{spec.name}' (PID {proc.pid}) on {spec.host}:{spec.port}.",
            service="lifecycle",
            event_type="service_spawned",
            extra_data={"service_name": spec.name, "pid": proc.pid, "port": spec.port},
        )
        return rec

    def _wait_for_health(self, record: ProcessRecord, timeout_seconds: float) -> tuple[bool, str]:
        deadline = time.monotonic() + max(timeout_seconds, 1.0)
        last_err = "health check did not succeed before timeout"
        while time.monotonic() < deadline:
            if not self._pid_checker(record.pid):
                return False, f"Process {record.pid} exited prematurely during startup."
            ok, _, err = http_health_check(record.health_url, timeout=1.5)
            if ok:
                return True, "Healthy"
            last_err = err or last_err
            time.sleep(0.35)
        return False, f"Timed out after {timeout_seconds:.1f}s waiting for {record.health_url}: {last_err}"

    def _terminate_owned_record(self, record: ProcessRecord, *, graceful_timeout: float = 8.0) -> tuple[bool, str]:
        if not self.is_owned_process(record):
            self.remove_record(record.service_name)
            return True, f"Stale record removed (PID {record.pid} is not an active Capstone {record.service_name})."

        pid = record.pid
        log_event(
            logger,
            logging.INFO,
            f"Stopping service '{record.service_name}' (PID {pid}).",
            service="lifecycle",
            event_type="service_stopping",
            extra_data={"service_name": record.service_name, "pid": pid},
        )
        if os.name == "nt":
            # Graceful termination first, then tree-kill fallback strictly for verified owned PID
            taskkill_exe = shutil.which("taskkill")
            if taskkill_exe:
                with contextlib.suppress(Exception):
                    subprocess.run(  # nosec B603
                        [taskkill_exe, "/PID", str(pid), "/T"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
        else:
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)

        deadline = time.monotonic() + graceful_timeout
        while time.monotonic() < deadline:
            if not self._pid_checker(pid):
                self.remove_record(record.service_name)
                return True, f"Stopped {record.service_name} (PID {pid}) gracefully."
            time.sleep(0.25)

        # Escalate only after timeout — still strictly verified owned PID
        if self.is_owned_process(record):
            if os.name == "nt":
                taskkill_exe = shutil.which("taskkill")
                if taskkill_exe:
                    with contextlib.suppress(Exception):
                        subprocess.run(  # nosec B603
                            [taskkill_exe, "/PID", str(pid), "/T", "/F"],
                            capture_output=True,
                            text=True,
                            timeout=5,
                            check=False,
                        )
                if self._pid_checker(pid):
                    PROCESS_TERMINATE = 0x0001
                    kernel32 = ctypes.windll.kernel32
                    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
                    if handle:
                        try:
                            kernel32.TerminateProcess(handle, 1)
                        finally:
                            kernel32.CloseHandle(handle)
            else:
                with contextlib.suppress(OSError):
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
            time.sleep(0.4)

        still_alive = self._pid_checker(pid)
        if not still_alive:
            self.remove_record(record.service_name)
            return True, f"Force-stopped {record.service_name} (PID {pid}) after graceful timeout."
        return False, f"Failed to stop {record.service_name} (PID {pid})."

    def start_services(
        self,
        *,
        services: list[str] | None = None,
        debug: bool = False,
        timeout_seconds: float = 45.0,
        check_default_imports: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[bool, list[str], list[ServiceStatus]]:
        messages: list[str] = []
        order = services or [name for name in ("backend", "frontend") if name in self.specs]
        ensure_log_directories(self.log_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)

        env_issues = self.validate_environment(check_default_imports=check_default_imports)
        if env_issues:
            return False, env_issues, self.get_all_statuses()

        started_this_call: list[ProcessRecord] = []
        try:
            with LifecycleLock(self.runtime_dir):
                for name in order:
                    if name not in self.specs:
                        raise ValueError(f"Unknown service '{name}'.")
                    st = self.get_service_status(name)
                    if st.state == "running_healthy":
                        messages.append(
                            f"{name}: already running and healthy (PID {st.pid}) at {st.url}."
                        )
                        continue
                    if st.state == "port_conflict":
                        raise RuntimeError(
                            f"{name}: cannot start because port {st.port} is already occupied by another process. "
                            f"Stop the conflicting process or configure a different port."
                        )
                    if st.state == "stopped" and self.read_record(name) is not None:
                        self.remove_record(name)
                        messages.append(f"{name}: cleaned up stale PID metadata before start.")

                    rec = self._spawn_service(self.specs[name], debug=debug, extra_env=extra_env)
                    started_this_call.append(rec)
                    ok, detail = self._wait_for_health(rec, timeout_seconds=timeout_seconds)
                    if not ok:
                        raise RuntimeError(f"{name}: startup health check failed — {detail}")
                    messages.append(
                        f"{name}: started and healthy (PID {rec.pid}) at {self.specs[name].url}."
                    )
                return True, messages, self.get_all_statuses()
        except Exception as exc:  # noqa: BLE001
            messages.append(f"ERROR: {exc}")
            # Roll back ONLY processes launched during this call
            for rec in reversed(started_this_call):
                _, rb_msg = self._terminate_owned_record(rec, graceful_timeout=5.0)
                messages.append(f"Rollback {rec.service_name}: {rb_msg}")
            return False, messages, self.get_all_statuses()

    def stop_services(
        self,
        *,
        services: list[str] | None = None,
        force: bool = False,
        graceful_timeout: float = 8.0,
    ) -> tuple[bool, list[str], list[ServiceStatus]]:
        messages: list[str] = []
        order = services or [name for name in ("frontend", "backend") if name in self.specs]

        try:
            with LifecycleLock(self.runtime_dir):
                active = self.detect_active_executions()
                if active and not force:
                    messages.append(
                        f"WARNING: {len(active)} active SDLC execution(s) detected ({', '.join(active[:5])}). "
                        "Shutdown aborted to prevent interrupting active work. Re-run with --force to override."
                    )
                    return False, messages, self.get_all_statuses()

                all_ok = True
                for name in order:
                    rec = self.read_record(name)
                    if rec is None:
                        st = self.get_service_status(name)
                        if st.state == "port_conflict":
                            messages.append(
                                f"{name}: port {st.port} is held by an unmanaged process; refusing to kill unrelated process."
                            )
                        else:
                            messages.append(f"{name}: already stopped.")
                        continue
                    ok, msg = self._terminate_owned_record(rec, graceful_timeout=graceful_timeout)
                    messages.append(f"{name}: {msg}")
                    if not ok:
                        all_ok = False
                return all_ok, messages, self.get_all_statuses()
        except Exception as exc:  # noqa: BLE001
            messages.append(f"ERROR: {exc}")
            return False, messages, self.get_all_statuses()

    def restart_services(
        self,
        *,
        services: list[str] | None = None,
        debug: bool = False,
        force: bool = False,
        timeout_seconds: float = 45.0,
        check_default_imports: bool = True,
    ) -> tuple[bool, list[str], list[ServiceStatus]]:
        stop_ok, stop_msgs, statuses = self.stop_services(services=services, force=force)
        if not stop_ok:
            return False, [*stop_msgs, "Restart aborted because stop did not complete cleanly."], statuses
        start_ok, start_msgs, statuses = self.start_services(
            services=services,
            debug=debug,
            timeout_seconds=timeout_seconds,
            check_default_imports=check_default_imports,
        )
        return start_ok, [*stop_msgs, *start_msgs], statuses


def _print_statuses(statuses: list[ServiceStatus], log_dir: Path) -> None:
    print("\nCapstone Service Status")
    print("=" * 72)
    for st in statuses:
        pid_txt = str(st.pid) if st.pid else "-"
        uptime_txt = f"{st.uptime_seconds:.0f}s" if st.uptime_seconds is not None else "-"
        print(
            f"  {st.service_name:<10} state={st.state:<18} pid={pid_txt:<8} "
            f"port={st.port:<6} uptime={uptime_txt:<8} url={st.url}"
        )
        if st.message and st.message != "Healthy":
            print(f"             note: {st.message}")
    print(f"  {'mcp':<10} state={'on_demand_stdio':<18} note=GitHub/Jira MCP servers spawn per-call over stdio")
    print(f"\n  Log directory: {log_dir}")
    print("=" * 72)


def run_logs_cli(args: argparse.Namespace, log_dir: Path) -> int:
    def _print_entries(entries: list[dict[str, Any]]) -> None:
        for e in entries:
            ts = e.get("timestamp", "")
            lvl = e.get("level", "INFO")
            svc = e.get("service", "-")
            jira = e.get("jira_issue_key") or "-"
            msg = e.get("message", "")
            print(f"{ts} | {lvl:<8} | {svc:<12} | {jira:<8} | {msg}")

    if args.follow:
        target = resolve_source_log_file(
            log_dir=log_dir,
            source=args.service,
            jira_key=args.jira,
            execution_id=args.run_id,
            phase=args.phase,
            prefer_json=False,
        )
        if not target.is_file():
            print(f"Waiting for log file: {target}")
        seen_pos = 0
        # Initial bounded print
        result = query_log_entries(
            log_dir=log_dir,
            source=args.service,
            jira_key=args.jira,
            execution_id=args.run_id,
            phase=args.phase,
            level=args.level,
            search=args.search,
            lines=args.lines,
        )
        _print_entries(result["entries"])
        if target.is_file():
            seen_pos = target.stat().st_size
        try:
            while True:
                time.sleep(1.0)
                if target.is_file():
                    size = target.stat().st_size
                    if size < seen_pos:
                        seen_pos = 0
                    if size > seen_pos:
                        with target.open("r", encoding="utf-8", errors="replace") as f:
                            f.seek(seen_pos)
                            chunk = f.read()
                            seen_pos = f.tell()
                        for line in chunk.splitlines():
                            if args.level and args.level.upper() != "ALL" and f"| {args.level.upper()}" not in line:
                                continue
                            if args.search and args.search.lower() not in line.lower():
                                continue
                            print(line)
        except KeyboardInterrupt:
            return 0
    else:
        result = query_log_entries(
            log_dir=log_dir,
            source=args.service,
            jira_key=args.jira,
            execution_id=args.run_id,
            phase=args.phase,
            level=args.level,
            search=args.search,
            lines=args.lines,
        )
        if not result["entries"]:
            print(f"No matching log entries found (file: {result['file_path']}).")
            return 0
        _print_entries(result["entries"])
        return 0
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="coding_agent.core.service_manager",
        description="Capstone Agentic AI SDLC Service Lifecycle Manager",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Start Capstone backend and frontend services")
    p_start.add_argument("--debug", action="store_true", help="Enable DEBUG logging level")
    p_start.add_argument("--reload", action="store_true", help="Enable uvicorn auto-reload")
    p_start.add_argument("--timeout", type=float, default=45.0, help="Health-check timeout in seconds")

    p_stop = sub.add_parser("stop", help="Gracefully stop Capstone services")
    p_stop.add_argument("--force", action="store_true", help="Stop even if active SDLC executions are detected")

    p_restart = sub.add_parser("restart", help="Restart Capstone services cleanly")
    p_restart.add_argument("--debug", action="store_true", help="Enable DEBUG logging level")
    p_restart.add_argument("--reload", action="store_true", help="Enable uvicorn auto-reload")
    p_restart.add_argument("--force", action="store_true", help="Restart even if active SDLC executions are detected")
    p_restart.add_argument("--timeout", type=float, default=45.0, help="Health-check timeout in seconds")

    sub.add_parser("status", help="Show status of Capstone services")

    p_logs = sub.add_parser("logs", help="View and filter centralized Capstone logs")
    p_logs.add_argument("--service", default="application", help="Log source (application, backend, frontend, orchestrator, errors, audit, jira, github, confluence, mcp, llm, ci, execution)")
    p_logs.add_argument("--level", default=None, help="Minimum log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)")
    p_logs.add_argument("--jira", default=None, help="Jira issue key (e.g., CP-2)")
    p_logs.add_argument("--run-id", default=None, help="Execution run ID")
    p_logs.add_argument("--phase", default=None, help="Optional execution phase log")
    p_logs.add_argument("--search", default=None, help="Case-insensitive text filter")
    p_logs.add_argument("--lines", type=int, default=100, help="Maximum recent lines to display")
    p_logs.add_argument("--follow", "-f", action="store_true", help="Stream newly appended log lines")

    args = parser.parse_args(argv)
    repo_root = resolve_repo_root()
    configure_logging(service_name="lifecycle", log_dir=repo_root / settings.log_dir, console_enabled=False)

    reload_backend = bool(getattr(args, "reload", False))
    specs = build_default_service_specs(repo_root, reload_backend=reload_backend)
    mgr = ServiceLifecycleManager(repo_root=repo_root, service_specs=specs)

    if args.command == "status":
        _print_statuses(mgr.get_all_statuses(), mgr.log_dir)
        return 0

    if args.command == "logs":
        return run_logs_cli(args, mgr.log_dir)

    if args.command == "start":
        ok, msgs, statuses = mgr.start_services(debug=args.debug, timeout_seconds=args.timeout)
        for m in msgs:
            print(m)
        _print_statuses(statuses, mgr.log_dir)
        return 0 if ok else 1

    if args.command == "stop":
        ok, msgs, statuses = mgr.stop_services(force=args.force)
        for m in msgs:
            print(m)
        _print_statuses(statuses, mgr.log_dir)
        return 0 if ok else 2

    if args.command == "restart":
        ok, msgs, statuses = mgr.restart_services(
            debug=args.debug,
            force=args.force,
            timeout_seconds=args.timeout,
        )
        for m in msgs:
            print(m)
        _print_statuses(statuses, mgr.log_dir)
        return 0 if ok else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
