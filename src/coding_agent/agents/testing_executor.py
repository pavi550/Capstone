from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from coding_agent.core.logging_config import get_logger, log_event
from coding_agent.integrations.target_git_service import scrub_secrets
from coding_agent.schemas.execution import TestingEvidenceRecord

logger = get_logger("coding_agent.agent.testing_agent")

# Deterministic framework detection markers (Section 4)
_FRAMEWORK_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("maven", ("pom.xml",)),
    ("gradle", ("build.gradle", "build.gradle.kts")),
    ("pytest", ("pyproject.toml", "pytest.ini", "setup.cfg")),
    ("node", ("package.json",)),
    ("go", ("go.mod",)),
    ("rust", ("Cargo.toml",)),
)


def detect_repository_frameworks(workspace: Path) -> list[str]:
    """Deterministically detect build/testing frameworks present in the target repository."""
    detected: list[str] = []
    for name, files in _FRAMEWORK_MARKERS:
        if any((workspace / f).is_file() for f in files):
            detected.append(name)
    if "pytest" not in detected and any(workspace.rglob("test_*.py")):
        detected.append("pytest")
    if any(workspace.glob("*.csproj")):
        detected.append("dotnet")
    return detected


def _parse_junit_xml_dir(
    xml_dir: Path,
    *,
    min_mtime: float = 0.0,
) -> tuple[int, int, int, int, list[str], list[str], bool]:
    """Parse JUnit/Surefire/Failsafe/pytest XML reports.

    Returns (total, passed, failed, skipped, failure_details, report_paths, stale_detected).
    Strictly rejects reports older than `min_mtime` so stale reports can never satisfy a run.
    """
    total = failed = skipped = 0
    failure_details: list[str] = []
    report_paths: list[str] = []
    stale_detected = False

    if not xml_dir.exists():
        return 0, 0, 0, 0, [], [], False

    xml_files = [xml_dir] if xml_dir.is_file() else sorted(xml_dir.glob("*.xml"))
    for xml_file in xml_files:
        try:
            mtime = xml_file.stat().st_mtime
        except OSError:
            continue
        if min_mtime > 0.0 and mtime + 0.5 < min_mtime:
            stale_detected = True
            continue
        try:
            tree = ET.parse(xml_file)
            root = tree.getroot()
        except ET.ParseError:
            continue
        report_paths.append(str(xml_file))
        suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
        for suite in suites:
            for tc in suite.findall("testcase"):
                total += 1
                cls = tc.attrib.get("classname", "")
                name = tc.attrib.get("name", "")
                tid = f"{cls}.{name}".strip(".")
                fail_el = tc.find("failure")
                err_el = tc.find("error")
                skip_el = tc.find("skipped")
                if fail_el is not None or err_el is not None:
                    failed += 1
                    node = fail_el if fail_el is not None else err_el
                    msg = (node.attrib.get("message") or (node.text or "")).strip()[:300]
                    failure_details.append(f"{tid}: {msg or 'Test failed'}")
                elif skip_el is not None:
                    skipped += 1
    passed = max(total - failed - skipped, 0)
    return total, passed, failed, skipped, failure_details, report_paths, stale_detected


def _purge_stale_xml_reports(report_dir: Path) -> None:
    """Remove stale XML reports from prior runs before invoking the test runner."""
    if not report_dir.exists():
        return
    if report_dir.is_file():
        try:
            report_dir.unlink()
        except OSError:
            pass
        return
    for xml_file in report_dir.glob("*.xml"):
        try:
            xml_file.unlink()
        except OSError:
            pass


def _parse_jacoco_xml(workspace: Path) -> tuple[float | None, float | None]:
    candidates = [
        workspace / "target" / "site" / "jacoco" / "jacoco.xml",
        workspace / "build" / "reports" / "jacoco" / "test" / "jacocoTestReport.xml",
    ]
    jacoco = next((p for p in candidates if p.is_file()), None)
    if jacoco is None:
        return None, None
    try:
        root = ET.parse(jacoco).getroot()
    except ET.ParseError:
        return None, None
    line_cov: float | None = None
    branch_cov: float | None = None
    for counter in root.findall("counter"):
        ctype = counter.attrib.get("type")
        missed = int(counter.attrib.get("missed", "0"))
        covered = int(counter.attrib.get("covered", "0"))
        denom = missed + covered
        if denom <= 0:
            continue
        pct = round((covered / denom) * 100.0, 2)
        if ctype == "LINE":
            line_cov = pct
        elif ctype == "BRANCH":
            branch_cov = pct
    return line_cov, branch_cov


def _detect_required_java_version(workspace: Path) -> int | None:
    pom = workspace / "pom.xml"
    if pom.is_file():
        text = pom.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"<java\.version>\s*(\d+)", text) or re.search(
            r"<maven\.compiler\.release>\s*(\d+)", text
        )
        if m:
            return int(m.group(1))
    for gf in (workspace / "build.gradle", workspace / "build.gradle.kts"):
        if gf.is_file():
            text = gf.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"JavaLanguageVersion\.of\((\d+)\)", text) or re.search(
                r"sourceCompatibility\s*=\s*['\"]?(?:1\.)?(\d+)", text
            )
            if m:
                return int(m.group(1))
    return None


def _get_java_major_version(java_home: Path) -> tuple[int | None, str]:
    java_exe = java_home / "bin" / ("java.exe" if os.name == "nt" else "java")
    if not java_exe.is_file():
        return None, "Unavailable"
    try:
        proc = subprocess.run(
            [str(java_exe), "-version"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, str(java_home)
    out = (proc.stderr or proc.stdout or "").strip()
    first_line = out.splitlines()[0] if out else str(java_home)
    m = re.search(r'version\s+"(\d+)(?:\.(\d+))?', out)
    major: int | None = None
    if m:
        first = int(m.group(1))
        major = int(m.group(2)) if (first == 1 and m.group(2)) else first
    return major, f"{first_line} ({java_home})"


def _resolve_java_home(min_major: int | None = None) -> Path | None:
    """Find a valid JDK installation containing javac (preferring configured JAVA_HOME, then JDK >= min_major)."""
    javac_name = "javac.exe" if os.name == "nt" else "javac"

    def _is_valid_jdk(path: Path) -> bool:
        return (path / "bin" / javac_name).is_file()

    candidates: list[Path] = []
    env_home = os.environ.get("JAVA_HOME", "").strip()
    if env_home and _is_valid_jdk(Path(env_home)):
        candidates.append(Path(env_home))

    which_javac = shutil.which("javac")
    if which_javac:
        parent = Path(which_javac).resolve().parent.parent
        if _is_valid_jdk(parent) and parent not in candidates:
            candidates.append(parent)

    search_roots = (
        [
            Path(r"C:\Program Files\Eclipse Adoptium"),
            Path(r"C:\Program Files\Microsoft"),
            Path(r"C:\Program Files\Java"),
            Path(r"C:\Program Files\Zulu"),
            Path(r"C:\Program Files\Amazon Corretto"),
            Path.home() / ".jdks",
        ]
        if os.name == "nt"
        else [
            Path("/usr/lib/jvm"),
            Path("/Library/Java/JavaVirtualMachines"),
            Path.home() / ".jdks",
        ]
    )
    for root in search_roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir(), reverse=True):
            if _is_valid_jdk(child) and child not in candidates:
                candidates.append(child)
            elif (
                (child / "Contents" / "Home").is_dir()
                and _is_valid_jdk(child / "Contents" / "Home")
                and (child / "Contents" / "Home") not in candidates
            ):
                candidates.append(child / "Contents" / "Home")

    if not candidates:
        return None

    if min_major is not None:
        for jdk in candidates:
            major, _ = _get_java_major_version(jdk)
            if major is not None and major >= min_major:
                return jdk

    for preferred in ("21", "17"):
        for jdk in candidates:
            if preferred in jdk.name:
                return jdk
    return candidates[0]


def _resolve_python_interpreter(workspace: Path) -> tuple[str, str]:
    """Respect the target repository's virtual environment if present, else fall back to sys.executable."""
    rel_candidates = (
        [".venv/Scripts/python.exe", "venv/Scripts/python.exe"]
        if os.name == "nt"
        else [".venv/bin/python", "venv/bin/python"]
    )
    for rel in rel_candidates:
        cand = workspace / rel
        if cand.is_file():
            return str(cand), f"venv Python ({cand})"
    return sys.executable, f"Python {sys.version.split()[0]} ({sys.executable})"


def classify_test_failure(
    *,
    failure_details: list[str],
    logs_excerpt: str = "",
    generated_test_files: list[str] | None = None,
    build_succeeded: bool = False,
    failed_tests: int = 0,
    exit_code: int | None = None,
) -> tuple[str, str]:
    """Deterministically classify a test failure into (failure_classification, responsible_agent).

    Categories (Section 10):
    - infrastructure_error -> 'blocked' (never invoke Coding/Test Case Agent)
    - policy_violation -> 'blocked'
    - test_compile_error -> 'test_case_agent'
    - application_compile_error -> 'coding_agent'
    - test_assertion_failure -> 'coding_agent' (or 'test_case_agent' only if test-fixture error)
    """
    gen_files = [f.replace("\\", "/").lower() for f in (generated_test_files or [])]
    gen_modules = [
        gf.removesuffix(".py").removesuffix(".java").replace("/", ".")
        for gf in gen_files
    ]
    combined = (" ".join(failure_details) + "\n" + logs_excerpt).replace("\\", "/").lower()
    non_info_logs = "\n".join(
        ln for ln in logs_excerpt.splitlines() if not ln.lstrip().startswith("[INFO]")
    )
    details_only = " ".join(failure_details).replace("\\", "/").lower()
    target_scope = details_only + "\n" + non_info_logs.replace("\\", "/").lower()

    # 1. Infrastructure & environment failures (never route to Coding/Test Case Agent!)
    if any(
        tok in combined
        for tok in (
            "[env_error]",
            "java_home environment variable is not defined",
            "valid jdk",
            "requires java",
            "neither maven wrapper",
            "neither gradle wrapper",
            "could not resolve dependencies",
            "non-resolvable parent pom",
            "failed to transfer",
            "unknownhostexception",
            "could not resolve host",
            "network is unreachable",
            "connection timed out",
            "no space left on device",
            "permission denied",
            "access is denied",
            "accessdeniedexception",
            "java.io.filenotfoundexception",
            "gradle/wrapper",
            "unable to download",
            "failed to read artifact descriptor",
            "timed out after",
            "is not recognized as an internal or external command",
            "runner configuration",
        )
    ):
        return "infrastructure_error", "blocked"

    # 2. Security & policy failures
    if any(tok in combined for tok in ("protected file", "secret detected", "policy violation", "guardrail")):
        return "policy_violation", "blocked"

    # 3. Compilation errors (separate test vs application vs both using non-[INFO] error scope)
    has_test_compile = (
        "default-testcompile" in target_scope
        or "compiletestjava" in target_scope
        or "src/test/" in target_scope
        or "tests/test_" in target_scope
        or "tests.test_" in target_scope
        or "error collecting tests/" in target_scope
        or any(gf in target_scope for gf in gen_files)
        or any(gm in target_scope for gm in gen_modules if gm)
    )
    has_main_compile = (
        "default-compile" in target_scope
        or "compilejava" in target_scope
        or "src/main/" in target_scope
    )
    is_compile_error = any(
        tok in target_scope
        for tok in (
            "compilation error",
            "compilation failure",
            "cannot find symbol",
            "unclosed string literal",
            "syntaxerror",
            "indentationerror",
            "importerror",
            "modulenotfounderror",
            "does not exist",
            "error collecting",
            "collection failure",
            "compiletestjava failed",
            "compilejava failed",
        )
    )

    if is_compile_error or (not build_succeeded and failed_tests == 0):
        if has_test_compile and has_main_compile:
            return "application_compile_error", "both"
        if has_test_compile and not has_main_compile:
            return "test_compile_error", "test_case_agent"
        if has_main_compile:
            return "application_compile_error", "coding_agent"
        if is_compile_error:
            return "application_compile_error", "coding_agent"

    # 4. Test assertion failures (default to coding_agent; never weaken acceptance assertions)
    if failed_tests > 0 or (exit_code is not None and exit_code != 0):
        if any(tok in combined for tok in ("fixture '", "typeerror: test_", "unexpected keyword argument")):
            return "test_assertion_failure", "test_case_agent"
        return "test_assertion_failure", "coding_agent"

    return "none", "none"


def _preflight_check_branch(workspace: Path, expected_branch: str | None) -> str | None:
    if not expected_branch:
        return None
    proc = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(workspace),
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        return f"[ENV_ERROR] Could not verify active Git branch in workspace '{workspace}'."
    actual = proc.stdout.strip()
    if actual != expected_branch:
        return (
            f"[ENV_ERROR] Workspace branch mismatch: expected '{expected_branch}', found '{actual}'."
        )
    return None


def _run_subprocess(
    cmd: list[str],
    cwd: Path,
    timeout: int = 300,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["CI"] = "true"
    if env_extra:
        env.update(env_extra)

    with contextlib.suppress(Exception):
        log_event(
            logger,
            logging.INFO,
            f"Executing test command: {' '.join(cmd)}",
            phase="testing_agent",
            agent="testing_agent",
            event_type="subprocess_start",
            extra_data={"cwd": str(cwd), "timeout_seconds": timeout},
        )

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    max_stream_log_lines = 120
    logged_lines = 0

    def _drain(stream: Any, target: list[str], stream_name: str) -> None:
        nonlocal logged_lines
        if stream is None:
            return
        try:
            for line in stream:
                target.append(line)
                if logged_lines < max_stream_log_lines:
                    logged_lines += 1
                    cleaned = line.rstrip()
                    if cleaned:
                        with contextlib.suppress(Exception):
                            log_event(
                                logger,
                                logging.DEBUG,
                                f"[{stream_name}] {cleaned[:500]}",
                                phase="testing_agent",
                                agent="testing_agent",
                                event_type="subprocess_output",
                            )
        finally:
            with contextlib.suppress(Exception):
                stream.close()

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_lines, "stdout"), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_lines, "stderr"), daemon=True)
    t_out.start()
    t_err.start()

    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(Exception):
            proc.kill()
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        with contextlib.suppress(Exception):
            log_event(
                logger,
                logging.ERROR,
                f"Test command timed out after {timeout}s: {' '.join(cmd)}",
                phase="testing_agent",
                agent="testing_agent",
                event_type="subprocess_timeout",
            )
        raise

    t_out.join(timeout=5)
    t_err.join(timeout=5)
    with contextlib.suppress(Exception):
        log_event(
            logger,
            logging.INFO if returncode == 0 else logging.WARNING,
            f"Test command exited with code {returncode}",
            phase="testing_agent",
            agent="testing_agent",
            event_type="subprocess_end",
            extra_data={"exit_code": returncode, "stdout_lines": len(stdout_lines), "stderr_lines": len(stderr_lines)},
        )
    return subprocess.CompletedProcess(
        args=cmd,
        returncode=returncode,
        stdout="".join(stdout_lines),
        stderr="".join(stderr_lines),
    )


def run_testing_agent(
    *,
    workspace_path: str | Path,
    generated_test_files: list[str] | None = None,
    timeout_seconds: int = 300,
    preferred_runner: str = "auto",
    expected_branch: str | None = None,
    artifact_digest: str = "",
) -> TestingEvidenceRecord:
    """Deterministic, repository-independent test execution engine (zero LLM calls).

    1. Preflight checks (workspace, branch, runtime, wrapper)
    2. Purge stale reports from prior runs
    3. Execute approved build/test command with timeout & argument list
    4. Parse real JUnit/Surefire/Failsafe/JaCoCo reports belonging strictly to this execution
    5. Classify failures deterministically without fabricating passing results
    """
    ws = Path(workspace_path)
    t0 = time.perf_counter()
    gen_files = list(generated_test_files or [])
    runner = (preferred_runner or "auto").strip().lower()

    # Preflight 1: workspace exists
    if not ws.is_dir():
        return TestingEvidenceRecord(
            execution_status="blocked",
            build_succeeded=False,
            adapter="missing_workspace",
            failure_classification="infrastructure_error",
            failure_details=[f"[ENV_ERROR] Target workspace does not exist: {ws}"],
            evidence_verified=False,
            artifact_digest=artifact_digest,
        )

    # Preflight 2: expected feature branch check
    branch_err = _preflight_check_branch(ws, expected_branch)
    if branch_err:
        return TestingEvidenceRecord(
            execution_status="blocked",
            build_succeeded=False,
            adapter="preflight_guard",
            failure_classification="infrastructure_error",
            failure_details=[branch_err],
            evidence_verified=False,
            artifact_digest=artifact_digest,
        )

    detected = detect_repository_frameworks(ws)
    has_gradle = "gradle" in detected
    has_maven = "maven" in detected
    has_pytest = "pytest" in detected

    # Select framework deterministically (respect explicit user choice; never randomly switch)
    selected: str | None = None
    if runner in {"maven", "gradle", "pytest"}:
        if (runner == "maven" and has_maven) or (runner == "gradle" and has_gradle) or (
            runner == "pytest" and has_pytest
        ):
            selected = runner
        else:
            return TestingEvidenceRecord(
                execution_status="blocked",
                build_succeeded=False,
                adapter=runner,
                failure_classification="infrastructure_error",
                failure_details=[
                    (
                        f"[ENV_ERROR] Configured test runner '{runner}' is not supported by target repository "
                        f"(detected frameworks: {', '.join(detected) or 'none'})."
                    )
                ],
                evidence_verified=False,
                artifact_digest=artifact_digest,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )
    else:
        for fw in ("maven", "gradle", "pytest"):
            if fw in detected:
                selected = fw
                break

    if selected is None:
        return TestingEvidenceRecord(
            execution_status="blocked",
            build_succeeded=False,
            adapter="unsupported",
            generated_test_files=gen_files,
            failure_classification="infrastructure_error",
            failure_details=[
                (
                    f"[ENV_ERROR] No supported test framework (maven, gradle, pytest) detected in '{ws}' "
                    f"(found: {', '.join(detected) or 'none'})."
                )
            ],
            evidence_verified=False,
            artifact_digest=artifact_digest,
            duration_seconds=round(time.perf_counter() - t0, 3),
        )

    # ------------------------------------------------------------------
    # 1. Gradle Execution
    # ------------------------------------------------------------------
    if selected == "gradle":
        gradlew_bat = ws / "gradlew.bat"
        gradlew_sh = ws / "gradlew"
        if os.name == "nt" and gradlew_bat.is_file():
            exe = [str(gradlew_bat)]
        elif os.name != "nt" and gradlew_sh.is_file():
            exe = [str(gradlew_sh)]
        elif shutil.which("gradle"):
            exe = ["gradle"]
        else:
            return TestingEvidenceRecord(
                execution_status="blocked",
                build_succeeded=False,
                adapter="junit_gradle",
                generated_test_files=gen_files,
                failure_classification="infrastructure_error",
                failure_details=["[ENV_ERROR] Neither Gradle wrapper (gradlew) nor 'gradle' executable is available."],
                evidence_verified=False,
                artifact_digest=artifact_digest,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )

        required_java = _detect_required_java_version(ws)
        java_home = _resolve_java_home(min_major=required_java)
        if java_home is None:
            return TestingEvidenceRecord(
                execution_status="blocked",
                build_succeeded=False,
                adapter="junit_gradle",
                generated_test_files=gen_files,
                failure_classification="infrastructure_error",
                failure_details=[
                    f"[ENV_ERROR] Valid JDK (Java {required_java or 17}+) with javac was not found."
                ],
                evidence_verified=False,
                artifact_digest=artifact_digest,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )
        actual_major, runtime_info = _get_java_major_version(java_home)
        if required_java and actual_major and actual_major < required_java:
            return TestingEvidenceRecord(
                execution_status="blocked",
                build_succeeded=False,
                adapter="junit_gradle",
                runtime_info=runtime_info,
                generated_test_files=gen_files,
                failure_classification="infrastructure_error",
                failure_details=[
                    f"[ENV_ERROR] Repository requires Java {required_java}+, but detected Java {actual_major} ({java_home})."
                ],
                evidence_verified=False,
                artifact_digest=artifact_digest,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )

        report_dir = ws / "build" / "test-results" / "test"
        _purge_stale_xml_reports(report_dir)
        run_start_epoch = time.time()

        env_extra = {
            "JAVA_HOME": str(java_home),
            "PATH": str(java_home / "bin") + os.pathsep + os.environ.get("PATH", ""),
        }
        cmd = [*exe, "--no-daemon", "test"]
        try:
            proc = _run_subprocess(cmd, ws, timeout=timeout_seconds, env_extra=env_extra)
        except subprocess.TimeoutExpired:
            return TestingEvidenceRecord(
                execution_status="timed_out",
                build_succeeded=False,
                build_command=" ".join(cmd),
                test_command=" ".join(cmd),
                adapter="junit_gradle",
                runtime_info=runtime_info,
                generated_test_files=gen_files,
                failure_classification="timeout",
                failure_details=[f"Gradle test execution timed out after {timeout_seconds}s."],
                evidence_verified=False,
                artifact_digest=artifact_digest,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )

        combined = scrub_secrets((proc.stdout or "") + "\n" + (proc.stderr or ""))
        total, passed, failed, skipped, failures, report_paths, stale = _parse_junit_xml_dir(
            report_dir, min_mtime=run_start_epoch
        )
        line_cov, branch_cov = _parse_jacoco_xml(ws)
        return _finalize_test_result(
            adapter="junit_gradle",
            cmd=cmd,
            runtime_info=runtime_info,
            exit_code=proc.returncode,
            total=total,
            passed=passed,
            failed=failed,
            skipped=skipped,
            failures=failures,
            report_paths=report_paths,
            stale_detected=stale,
            combined_logs=combined,
            line_cov=line_cov,
            branch_cov=branch_cov,
            gen_files=gen_files,
            artifact_digest=artifact_digest,
            duration=round(time.perf_counter() - t0, 3),
        )

    # ------------------------------------------------------------------
    # 2. Maven Execution
    # ------------------------------------------------------------------
    if selected == "maven":
        mvnw_cmd = ws / "mvnw.cmd"
        mvnw_sh = ws / "mvnw"
        if os.name == "nt" and mvnw_cmd.is_file():
            exe = [str(mvnw_cmd)]
        elif os.name != "nt" and mvnw_sh.is_file():
            exe = [str(mvnw_sh)]
        elif shutil.which("mvn"):
            exe = ["mvn"]
        else:
            return TestingEvidenceRecord(
                execution_status="blocked",
                build_succeeded=False,
                adapter="junit_maven_surefire",
                generated_test_files=gen_files,
                failure_classification="infrastructure_error",
                failure_details=["[ENV_ERROR] Neither Maven wrapper (mvnw) nor 'mvn' executable is available on PATH."],
                evidence_verified=False,
                artifact_digest=artifact_digest,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )

        required_java = _detect_required_java_version(ws)
        java_home = _resolve_java_home(min_major=required_java)
        if java_home is None:
            current_jh = os.environ.get("JAVA_HOME", "(unset)")
            return TestingEvidenceRecord(
                execution_status="blocked",
                build_succeeded=False,
                build_command=" ".join([*exe, "-B", "test"]),
                test_command=" ".join([*exe, "-B", "test"]),
                adapter="junit_maven_surefire",
                generated_test_files=gen_files,
                failure_classification="infrastructure_error",
                failure_details=[
                    (
                        f"[ENV_ERROR] Valid JDK (Java {required_java or 17}+) with javac was not found "
                        f"(JAVA_HOME='{current_jh}'). Install JDK {required_java or 17} and restart FastAPI."
                    )
                ],
                evidence_verified=False,
                artifact_digest=artifact_digest,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )

        actual_major, runtime_info = _get_java_major_version(java_home)
        if required_java and actual_major and actual_major < required_java:
            return TestingEvidenceRecord(
                execution_status="blocked",
                build_succeeded=False,
                adapter="junit_maven_surefire",
                runtime_info=runtime_info,
                generated_test_files=gen_files,
                failure_classification="infrastructure_error",
                failure_details=[
                    f"[ENV_ERROR] Repository requires Java {required_java}+, but detected Java {actual_major} ({java_home})."
                ],
                evidence_verified=False,
                artifact_digest=artifact_digest,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )

        env_extra = {
            "JAVA_HOME": str(java_home),
            "PATH": str(java_home / "bin") + os.pathsep + os.environ.get("PATH", ""),
        }

        try:
            pom_text = (ws / "pom.xml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pom_text = ""

        # Apply target repository's own formatter if declared (test command still enforces validate!)
        if "spring-javaformat" in pom_text:
            try:
                _run_subprocess(
                    [*exe, "-B", "spring-javaformat:apply"],
                    ws,
                    timeout=min(timeout_seconds, 120),
                    env_extra=env_extra,
                )
            except subprocess.TimeoutExpired:
                pass

        # Purge stale reports BEFORE executing Maven so old XML can never satisfy this run
        surefire_dir = ws / "target" / "surefire-reports"
        failsafe_dir = ws / "target" / "failsafe-reports"
        _purge_stale_xml_reports(surefire_dir)
        _purge_stale_xml_reports(failsafe_dir)
        run_start_epoch = time.time()

        cmd = [*exe, "-B", "test"]
        if "cyclonedx" in pom_text:
            cmd.append("-Dcyclonedx.skip=true")
        if "git-commit-id" in pom_text:
            cmd.append("-Dmaven.gitcommitid.skip=true")

        try:
            proc = _run_subprocess(cmd, ws, timeout=timeout_seconds, env_extra=env_extra)
        except subprocess.TimeoutExpired:
            return TestingEvidenceRecord(
                execution_status="timed_out",
                build_succeeded=False,
                build_command=" ".join(cmd),
                test_command=" ".join(cmd),
                adapter="junit_maven_surefire",
                runtime_info=runtime_info,
                generated_test_files=gen_files,
                failure_classification="timeout",
                failure_details=[f"Maven test execution timed out after {timeout_seconds}s."],
                evidence_verified=False,
                artifact_digest=artifact_digest,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )

        combined = scrub_secrets((proc.stdout or "") + "\n" + (proc.stderr or ""))
        s_tot, s_pass, s_fail, s_skip, s_errs, s_paths, s_stale = _parse_junit_xml_dir(
            surefire_dir, min_mtime=run_start_epoch
        )
        f_tot, f_pass, f_fail, f_skip, f_errs, f_paths, f_stale = _parse_junit_xml_dir(
            failsafe_dir, min_mtime=run_start_epoch
        )
        line_cov, branch_cov = _parse_jacoco_xml(ws)

        return _finalize_test_result(
            adapter="junit_maven_surefire",
            cmd=cmd,
            runtime_info=runtime_info,
            exit_code=proc.returncode,
            total=s_tot + f_tot,
            passed=s_pass + f_pass,
            failed=s_fail + f_fail,
            skipped=s_skip + f_skip,
            failures=s_errs + f_errs,
            report_paths=s_paths + f_paths,
            stale_detected=(s_stale or f_stale),
            combined_logs=combined,
            line_cov=line_cov,
            branch_cov=branch_cov,
            gen_files=gen_files,
            artifact_digest=artifact_digest,
            duration=round(time.perf_counter() - t0, 3),
        )

    # ------------------------------------------------------------------
    # 3. Python / pytest Execution
    # ------------------------------------------------------------------
    py_exe, runtime_info = _resolve_python_interpreter(ws)
    junit_xml = ws / ".sdlc_artifacts" / "test-results.xml"
    junit_xml.parent.mkdir(parents=True, exist_ok=True)
    _purge_stale_xml_reports(junit_xml)
    run_start_epoch = time.time()

    cmd = [py_exe, "-m", "pytest", "-q", f"--junitxml={junit_xml}"]
    try:
        proc = _run_subprocess(cmd, ws, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        return TestingEvidenceRecord(
            execution_status="timed_out",
            build_succeeded=False,
            build_command=" ".join(cmd),
            test_command=" ".join(cmd),
            adapter="pytest",
            runtime_info=runtime_info,
            generated_test_files=gen_files,
            failure_classification="timeout",
            failure_details=[f"pytest timed out after {timeout_seconds}s."],
            evidence_verified=False,
            artifact_digest=artifact_digest,
            duration_seconds=round(time.perf_counter() - t0, 3),
        )

    combined = scrub_secrets((proc.stdout or "") + "\n" + (proc.stderr or ""))
    total, passed, failed, skipped, failures, report_paths, stale = _parse_junit_xml_dir(
        junit_xml, min_mtime=run_start_epoch
    )
    # Remove temporary artifact folder inside worktree so git status stays spotless
    try:
        shutil.rmtree(junit_xml.parent, ignore_errors=True)
    except OSError:
        pass

    return _finalize_test_result(
        adapter="pytest",
        cmd=cmd,
        runtime_info=runtime_info,
        exit_code=proc.returncode,
        total=total,
        passed=passed,
        failed=failed,
        skipped=skipped,
        failures=failures,
        report_paths=report_paths,
        stale_detected=stale,
        combined_logs=combined,
        line_cov=None,
        branch_cov=None,
        gen_files=gen_files,
        artifact_digest=artifact_digest,
        duration=round(time.perf_counter() - t0, 3),
    )


def _extract_error_lines(adapter: str, combined_logs: str, exit_code: int) -> str:
    if adapter == "junit_maven_surefire":
        error_lines = [
            ln.strip()
            for ln in combined_logs.splitlines()
            if "[ERROR]" in ln
            and not any(
                noise in ln
                for noise in ("-> [Help", "Re-run Maven", "For more information", "To see the full")
            )
        ]
        if error_lines:
            return f"Maven build/test exited with code {exit_code}: " + " | ".join(error_lines[:12])[:1200]
    elif adapter == "junit_gradle":
        error_lines = [
            ln.strip()
            for ln in combined_logs.splitlines()
            if any(tok in ln for tok in ("error:", "FAILURE:", "> Task", "Exception", "src/"))
        ]
        if error_lines:
            return f"Gradle build/test exited with code {exit_code}: " + " | ".join(error_lines[:12])[:1200]
    tail = "\n".join(combined_logs.splitlines()[-25:])
    return f"{adapter} exited with code {exit_code}: {tail[:800]}"


def _finalize_test_result(
    *,
    adapter: str,
    cmd: list[str],
    runtime_info: str,
    exit_code: int,
    total: int,
    passed: int,
    failed: int,
    skipped: int,
    failures: list[str],
    report_paths: list[str],
    stale_detected: bool,
    combined_logs: str,
    line_cov: float | None,
    branch_cov: float | None,
    gen_files: list[str],
    artifact_digest: str,
    duration: float,
) -> TestingEvidenceRecord:
    """Apply strict evidence verification rules (Section 9): never pass without fresh test reports."""
    details = list(failures)
    if exit_code != 0 and not details:
        details.append(_extract_error_lines(adapter, combined_logs, exit_code))

    # Case 1: Stale test reports detected and no fresh reports generated
    if stale_detected and not report_paths:
        details.append("Only stale test reports from a previous execution were found; fresh reports missing.")
        return TestingEvidenceRecord(
            execution_status="failed",
            exit_code=exit_code,
            build_succeeded=False,
            build_command=" ".join(cmd),
            test_command=" ".join(cmd),
            adapter=adapter,
            runtime_info=runtime_info,
            tests_discovered=0,
            total_tests=0,
            passed_tests=0,
            failed_tests=0,
            skipped_tests=0,
            duration_seconds=duration,
            report_paths=[],
            generated_test_files=gen_files,
            failure_classification="stale_report",
            failure_details=details,
            logs_excerpt="\n".join(combined_logs.splitlines()[-60:]),
            evidence_verified=False,
            artifact_digest=artifact_digest,
        )

    # Case 2: Command exited 0 (or pytest exit 5 = no tests collected) but 0 tests were discovered/executed
    if total == 0:
        if exit_code in {0, 5} and (
            "collected 0 items" in combined_logs.lower()
            or "no tests to run" in combined_logs.lower()
            or "no tests were found" in combined_logs.lower()
            or (report_paths and total == 0)
        ):
            details.append("No tests were discovered or executed.")
            return TestingEvidenceRecord(
                execution_status="no_tests_discovered",
                exit_code=exit_code,
                build_succeeded=(exit_code == 0),
                build_command=" ".join(cmd),
                test_command=" ".join(cmd),
                adapter=adapter,
                runtime_info=runtime_info,
                tests_discovered=0,
                total_tests=0,
                passed_tests=0,
                failed_tests=0,
                skipped_tests=0,
                duration_seconds=duration,
                report_paths=report_paths,
                generated_test_files=gen_files,
                failure_classification="no_tests_discovered",
                failure_details=details,
                logs_excerpt="\n".join(combined_logs.splitlines()[-60:]),
                evidence_verified=False,
                artifact_digest=artifact_digest,
            )
        if exit_code == 0 and not report_paths:
            details.append("Command exited 0 but mandatory JUnit XML test report was not generated.")
            return TestingEvidenceRecord(
                execution_status="failed",
                exit_code=exit_code,
                build_succeeded=True,
                build_command=" ".join(cmd),
                test_command=" ".join(cmd),
                adapter=adapter,
                runtime_info=runtime_info,
                tests_discovered=None,
                total_tests=0,
                passed_tests=0,
                failed_tests=0,
                skipped_tests=0,
                duration_seconds=duration,
                report_paths=[],
                generated_test_files=gen_files,
                failure_classification="missing_report",
                failure_details=details,
                logs_excerpt="\n".join(combined_logs.splitlines()[-60:]),
                evidence_verified=False,
                artifact_digest=artifact_digest,
            )

    evidence_verified = bool(report_paths) and total > 0
    build_succeeded = exit_code == 0
    if build_succeeded and evidence_verified and failed == 0:
        exec_status = "passed"
        failure_cls = "none"
    else:
        failure_cls, _ = classify_test_failure(
            failure_details=details,
            logs_excerpt=combined_logs,
            generated_test_files=gen_files,
            build_succeeded=build_succeeded,
            failed_tests=failed,
            exit_code=exit_code,
        )
        exec_status = "blocked" if failure_cls in {"infrastructure_error", "policy_violation"} else "failed"

    result = TestingEvidenceRecord(
        execution_status=exec_status,  # type: ignore[arg-type]
        exit_code=exit_code,
        build_succeeded=build_succeeded,
        build_command=" ".join(cmd),
        test_command=" ".join(cmd),
        adapter=adapter,
        runtime_info=runtime_info,
        tests_discovered=total if evidence_verified else None,
        total_tests=total,
        passed_tests=passed,
        failed_tests=failed,
        skipped_tests=skipped,
        duration_seconds=duration,
        line_coverage_percent=line_cov,
        branch_coverage_percent=branch_cov,
        report_paths=report_paths,
        generated_test_files=gen_files,
        failure_classification=failure_cls,  # type: ignore[arg-type]
        failure_details=details,
        logs_excerpt="\n".join(combined_logs.splitlines()[-60:]),
        evidence_verified=evidence_verified,
        artifact_digest=artifact_digest,
    )
    with contextlib.suppress(Exception):
        log_event(
            logger,
            logging.INFO if result.execution_status == "passed" else logging.WARNING,
            f"Testing finished ({result.execution_status}): {passed}/{total} passed, {failed} failed, {skipped} skipped (classification={failure_cls}).",
            phase="testing_agent",
            agent="testing_agent",
            event_type="testing_result",
            duration_ms=round(duration * 1000.0, 2),
            extra_data={
                "adapter": adapter,
                "exit_code": exit_code,
                "total": total,
                "passed": passed,
                "failed": failed,
                "skipped": skipped,
                "classification": failure_cls,
                "evidence_verified": evidence_verified,
            },
        )
    return result
