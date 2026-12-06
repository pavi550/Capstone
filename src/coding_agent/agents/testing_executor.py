from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as ET

from coding_agent.config import REPO_ROOT
from coding_agent.core.logging_config import get_logger, log_context, log_event
from coding_agent.integrations.target_git_service import scrub_secrets
from coding_agent.schemas.execution import TestingEvidenceRecord, utc_now_iso

logger = get_logger("coding_agent.agent.testing_agent")

# Deterministic framework detection markers (Section 5)
_FRAMEWORK_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("maven", ("pom.xml",)),
    ("gradle", ("build.gradle", "build.gradle.kts")),
    ("pytest", ("pyproject.toml", "pytest.ini", "setup.cfg")),
    ("node", ("package.json",)),
    ("go", ("go.mod",)),
    ("rust", ("Cargo.toml",)),
)

_ALLOWED_RUNNER_NAMES: frozenset[str] = frozenset(
    {
        "mvnw",
        "mvnw.cmd",
        "mvn",
        "mvn.cmd",
        "gradlew",
        "gradlew.bat",
        "gradle",
        "gradle.bat",
        "python",
        "python3",
        "python.exe",
        "pytest",
        "pytest.exe",
    }
)

_TRANSIENT_INFRA_TOKENS: tuple[str, ...] = (
    "connection reset",
    "read timed out",
    "temporary failure in name resolution",
    "503 service unavailable",
    "502 bad gateway",
    "premature end of content-length",
)

_MAVEN_COMPILE_ERR_RE = re.compile(
    r"\[ERROR\]\s+(?:/)?(?P<file>[A-Za-z]:[^:\n]+|[^:\n]+\.(?:java|kt)):(?:\[(?P<line>\d+)(?:,(?P<col>\d+))?\]|:(?P<line2>\d+):)\s*(?P<msg>.+)"
)
_GRADLE_COMPILE_ERR_RE = re.compile(
    r"(?P<file>(?:[A-Za-z]:)?[^\n:]+\.(?:java|kt)):(?P<line>\d+):\s*error:\s*(?P<msg>.+)"
)
_PY_SYNTAX_ERR_RE = re.compile(
    r'File\s+"(?P<file>[^"]+\.py)",\s+line\s+(?P<line>\d+)'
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


def _validate_test_command_guardrail(cmd: list[str]) -> str | None:
    """Permit only approved test runner binaries without shell metacharacters."""
    if not cmd:
        return "[POLICY_VIOLATION] Empty test command rejected by testing guardrail."
    exe_name = Path(cmd[0]).name.lower()
    if exe_name not in _ALLOWED_RUNNER_NAMES and not re.match(r"^python3(?:\.\d+)?(?:\.exe)?$", exe_name):
        return f"[POLICY_VIOLATION] Unapproved test runner executable '{exe_name}' rejected by guardrail."
    for arg in cmd[1:]:
        if any(tok in arg for tok in ("&&", "||", ";", "`", "$(", "|")):
            return f"[POLICY_VIOLATION] Disallowed shell control sequence in test argument: '{arg}'."
    return None


def _parse_junit_xml_dir_detailed(
    xml_dir: Path,
    *,
    min_mtime: float = 0.0,
) -> tuple[int, int, int, int, list[str], list[str], bool, list[dict[str, Any]]]:
    """Parse JUnit/Surefire/Failsafe/pytest XML reports with per-testcase evidence.

    Returns (total, passed, failed, skipped, failure_details, report_paths, stale_detected, testcases).
    Strictly rejects reports older than `min_mtime` so stale reports can never satisfy a run.
    """
    total = failed = skipped = 0
    failure_details: list[str] = []
    report_paths: list[str] = []
    testcases: list[dict[str, Any]] = []
    stale_detected = False

    if not xml_dir.exists():
        return 0, 0, 0, 0, [], [], False, []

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
        except Exception as exc:  # noqa: BLE001
            logger.debug("Skipping unparseable JUnit XML report '%s': %s", xml_file, exc)
            continue
        report_paths.append(str(xml_file))
        suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
        for suite in suites:
            for tc in suite.findall("testcase"):
                total += 1
                cls = tc.attrib.get("classname", "")
                name = tc.attrib.get("name", "")
                tid = f"{cls}.{name}".strip(".")
                duration_raw = tc.attrib.get("time", "0")
                try:
                    tc_time = float(duration_raw)
                except ValueError:
                    tc_time = 0.0
                fail_el = tc.find("failure")
                err_el = tc.find("error")
                skip_el = tc.find("skipped")
                if fail_el is not None or err_el is not None:
                    failed += 1
                    node = fail_el if fail_el is not None else err_el
                    msg = (node.attrib.get("message") or (node.text or "")).strip()[:300]
                    failure_details.append(f"{tid}: {msg or 'Test failed'}")
                    testcases.append(
                        {
                            "classname": cls,
                            "name": name,
                            "id": tid,
                            "status": "failed",
                            "message": msg or "Test failed",
                            "duration_seconds": tc_time,
                        }
                    )
                elif skip_el is not None:
                    skipped += 1
                    testcases.append(
                        {
                            "classname": cls,
                            "name": name,
                            "id": tid,
                            "status": "skipped",
                            "message": (skip_el.attrib.get("message") or "").strip()[:200],
                            "duration_seconds": tc_time,
                        }
                    )
                else:
                    testcases.append(
                        {
                            "classname": cls,
                            "name": name,
                            "id": tid,
                            "status": "passed",
                            "message": "",
                            "duration_seconds": tc_time,
                        }
                    )
    passed = max(total - failed - skipped, 0)
    return total, passed, failed, skipped, failure_details, report_paths, stale_detected, testcases


def _parse_junit_xml_dir(
    xml_dir: Path,
    *,
    min_mtime: float = 0.0,
) -> tuple[int, int, int, int, list[str], list[str], bool]:
    """Backward-compatible JUnit XML parser returning aggregate counts and failure messages."""
    total, passed, failed, skipped, failure_details, report_paths, stale_detected, _ = (
        _parse_junit_xml_dir_detailed(xml_dir, min_mtime=min_mtime)
    )
    return total, passed, failed, skipped, failure_details, report_paths, stale_detected


def _purge_stale_xml_reports(report_dir: Path) -> None:
    """Remove stale XML reports from prior runs before invoking the test runner."""
    if not report_dir.exists():
        return
    if report_dir.is_file():
        with contextlib.suppress(OSError):
            report_dir.unlink()
        return
    for xml_file in report_dir.glob("*.xml"):
        with contextlib.suppress(OSError):
            xml_file.unlink()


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
    except Exception:  # noqa: BLE001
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


def _normalize_rel_path(workspace: Path, raw_path: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    if cleaned.startswith("/") and len(cleaned) >= 3 and cleaned[2] == ":":
        cleaned = cleaned[1:]
    ws_posix = workspace.resolve().as_posix().rstrip("/")
    if cleaned.lower().startswith(ws_posix.lower() + "/"):
        return cleaned[len(ws_posix) + 1 :]
    for marker in ("src/main/", "src/test/", "tests/", "test/"):
        idx = cleaned.lower().find(marker)
        if idx >= 0:
            return cleaned[idx:]
    return cleaned


def _read_source_snippet(workspace: Path, rel_path: str, line_no: int | None, radius: int = 3) -> str:
    if line_no is None or line_no <= 0:
        return ""
    candidate = workspace / rel_path
    if not candidate.is_file():
        return ""
    try:
        lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    start = max(1, line_no - radius)
    end = min(len(lines), line_no + radius)
    return "\n".join(
        f"{'>' if idx == line_no else ' '} {idx:4d}: {lines[idx - 1]}"
        for idx in range(start, end + 1)
    )


def extract_structured_compiler_errors(workspace: Path, combined_logs: str) -> list[dict[str, Any]]:
    """Deterministically extract failing file, line, column, message, and code snippet from build/test logs."""
    errors: list[dict[str, Any]] = []
    seen: set[tuple[str, int | None, str]] = set()

    for line in combined_logs.splitlines():
        m = _MAVEN_COMPILE_ERR_RE.search(line)
        if m:
            rel = _normalize_rel_path(workspace, m.group("file"))
            ln_raw = m.group("line") or m.group("line2")
            ln = int(ln_raw) if ln_raw else None
            col = int(m.group("col")) if m.group("col") else None
            msg = m.group("msg").strip()
            key = (rel, ln, msg)
            if key not in seen:
                seen.add(key)
                errors.append(
                    {
                        "file": rel,
                        "line": ln,
                        "column": col,
                        "message": msg,
                        "snippet": _read_source_snippet(workspace, rel, ln),
                    }
                )
            continue

        g = _GRADLE_COMPILE_ERR_RE.search(line)
        if g:
            rel = _normalize_rel_path(workspace, g.group("file"))
            ln = int(g.group("line"))
            msg = g.group("msg").strip()
            key = (rel, ln, msg)
            if key not in seen:
                seen.add(key)
                errors.append(
                    {
                        "file": rel,
                        "line": ln,
                        "column": None,
                        "message": msg,
                        "snippet": _read_source_snippet(workspace, rel, ln),
                    }
                )
            continue

        p = _PY_SYNTAX_ERR_RE.search(line)
        if p:
            rel = _normalize_rel_path(workspace, p.group("file"))
            ln = int(p.group("line"))
            key = (rel, ln, "python_error")
            if key not in seen and (workspace / rel).is_file():
                seen.add(key)
                errors.append(
                    {
                        "file": rel,
                        "line": ln,
                        "column": None,
                        "message": line.strip(),
                        "snippet": _read_source_snippet(workspace, rel, ln),
                    }
                )
    return errors[:15]


def _java_fqcn_from_test_path(rel_path: str) -> str | None:
    norm = rel_path.replace("\\", "/")
    if not norm.endswith((".java", ".kt")):
        return None
    for prefix in ("src/test/java/", "src/test/kotlin/"):
        if norm.startswith(prefix):
            body = norm[len(prefix) :]
            return body.rsplit(".", 1)[0].replace("/", ".")
    return Path(norm).stem


def _match_generated_test_results(
    gen_files: list[str],
    testcases: list[dict[str, Any]],
) -> tuple[int, int, int, list[dict[str, Any]], int, int, int, int]:
    """Separate generated test case execution evidence from baseline regression suite counts."""
    runnable_gen = [
        f.replace("\\", "/")
        for f in gen_files
        if f.replace("\\", "/").lower().endswith((".java", ".kt", ".py", ".ts", ".js"))
    ]
    if not runnable_gen:
        reg_total = len(testcases)
        reg_passed = sum(1 for tc in testcases if tc["status"] == "passed")
        reg_failed = sum(1 for tc in testcases if tc["status"] == "failed")
        reg_skipped = sum(1 for tc in testcases if tc["status"] == "skipped")
        return 0, 0, 0, [], reg_total, reg_passed, reg_failed, reg_skipped

    match_tokens: list[tuple[str, set[str]]] = []
    for gf in runnable_gen:
        stem = Path(gf).stem.lower()
        dotted = gf.rsplit(".", 1)[0].replace("/", ".").lower()
        tokens = {stem, dotted}
        fqcn = _java_fqcn_from_test_path(gf)
        if fqcn:
            tokens.add(fqcn.lower())
            tokens.add(fqcn.rsplit(".", 1)[-1].lower())
        match_tokens.append((gf, tokens))

    gen_executed = gen_passed = gen_failed = 0
    gen_results: list[dict[str, Any]] = []
    reg_total = reg_passed = reg_failed = reg_skipped = 0

    for tc in testcases:
        cls_lower = str(tc.get("classname") or "").lower()
        cls_simple = cls_lower.rsplit(".", 1)[-1] if cls_lower else ""
        matched_file: str | None = None
        for gf, toks in match_tokens:
            if (
                cls_lower in toks
                or cls_simple in toks
                or any(cls_lower.endswith("." + tok) for tok in toks if tok)
            ):
                matched_file = gf
                break

        if matched_file is not None:
            gen_executed += 1
            if tc["status"] == "passed":
                gen_passed += 1
            elif tc["status"] == "failed":
                gen_failed += 1
            gen_results.append({**tc, "source_file": matched_file})
        else:
            reg_total += 1
            if tc["status"] == "passed":
                reg_passed += 1
            elif tc["status"] == "failed":
                reg_failed += 1
            elif tc["status"] == "skipped":
                reg_skipped += 1

    return (
        gen_executed,
        gen_passed,
        gen_failed,
        gen_results,
        reg_total,
        reg_passed,
        reg_failed,
        reg_skipped,
    )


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

    Categories (Section 11):
    - infrastructure_error -> 'blocked' (never invoke Coding/Test Case Agent)
    - policy_violation -> 'blocked'
    - generated_tests_not_executed -> 'test_case_agent'
    - test_compile_error -> 'test_case_agent'
    - application_compile_error -> 'coding_agent'
    - test_assertion_failure -> 'coding_agent' (or 'test_case_agent' only if test-fixture/syntax error)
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

    # 1. Policy violations & infrastructure/environment failures (never invoke LLM agents!)
    if "[policy_violation]" in combined or "policy violation" in combined or "secret detected" in combined:
        return "policy_violation", "blocked"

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

    # 2. Generated tests not executed
    if "generated tests were not executed" in combined or "generated_tests_not_executed" in combined:
        return "generated_tests_not_executed", "test_case_agent"

    # 3. Compilation / syntax / import failures: strictly separate src/test vs src/main
    has_test_compile = (
        "default-testcompile" in target_scope
        or ":testcompile" in target_scope
        or "compiletestjava" in target_scope
        or "src/test/" in target_scope
        or ("tests/test_" in target_scope and any(k in target_scope for k in ("syntaxerror", "indentationerror", "importerror", "modulenotfounderror")))
        or any(
            gf in target_scope and any(k in target_scope for k in ("error", "syntaxerror", "cannot find symbol", "package ", "unclosed"))
            for gf in gen_files
        )
        or any(
            mod in target_scope and any(k in target_scope for k in ("syntaxerror", "importerror", "nameerror"))
            for mod in gen_modules
            if mod
        )
    )
    has_main_compile = (
        "default-compile" in target_scope
        or ":compile (" in target_scope
        or "compilejava" in target_scope
        or "src/main/" in target_scope
        or (
            not has_test_compile
            and any(k in target_scope for k in ("syntaxerror", "indentationerror", "nameerror", "importerror"))
            and "tests/" not in target_scope
        )
    )

    is_compile_error = (
        "compilation error" in target_scope
        or "compilation failure" in target_scope
        or "cannot find symbol" in target_scope
        or "does not exist" in target_scope
        or "unclosed string literal" in target_scope
        or "';' expected" in target_scope
        or "illegal start of expression" in target_scope
        or "syntaxerror" in target_scope
        or "indentationerror" in target_scope
        or "error collecting" in target_scope
        or (
            not build_succeeded
            and failed_tests == 0
            and any(k in target_scope for k in ("compile", "javac", "error:"))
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
            phase="testing",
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
    max_stream_log_lines = 150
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
                                phase="testing",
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
                phase="testing",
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
            phase="testing",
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


def _run_with_transient_retry(
    cmd: list[str],
    cwd: Path,
    *,
    timeout: int,
    env_extra: dict[str, str] | None = None,
    max_transient_retries: int = 1,
) -> subprocess.CompletedProcess[str]:
    """Execute test command with at most 1 bounded retry for transient network glitches only."""
    proc = _run_subprocess(cmd, cwd, timeout=timeout, env_extra=env_extra)
    attempts = 0
    while proc.returncode != 0 and attempts < max_transient_retries:
        combined_lower = ((proc.stdout or "") + "\n" + (proc.stderr or "")).lower()
        if not any(tok in combined_lower for tok in _TRANSIENT_INFRA_TOKENS):
            break
        attempts += 1
        with contextlib.suppress(Exception):
            log_event(
                logger,
                logging.WARNING,
                f"Transient infrastructure error detected; retrying command (attempt {attempts}/{max_transient_retries}).",
                phase="testing",
                agent="testing_agent",
                event_type="transient_retry",
            )
        time.sleep(1.0)
        proc = _run_subprocess(cmd, cwd, timeout=timeout, env_extra=env_extra)
    return proc


def _verify_preexisting_baseline_failures(
    *,
    target_repo_path: Path | None,
    base_commit_sha: str,
    adapter: str,
    failing_testcases: list[dict[str, Any]],
    env_extra: dict[str, str] | None = None,
    timeout_seconds: int = 180,
) -> set[str]:
    """Deterministically check which failing regression tests ALREADY fail on unmodified base_commit_sha.

    Results are cached per (target_repo, base_commit_sha) under ``.agentic_sdlc/baseline_failures/``
    so each base commit is verified at most once. Never modifies the target repo or hides new regressions.
    """
    if not target_repo_path or not base_commit_sha or not failing_testcases:
        return set()
    repo_dir = Path(target_repo_path).resolve()
    if not (repo_dir / ".git").exists():
        return set()

    cache_dir = REPO_ROOT / ".agentic_sdlc" / "baseline_failures"
    cache_dir.mkdir(parents=True, exist_ok=True)
    repo_hash = hashlib.sha256(str(repo_dir).lower().encode("utf-8")).hexdigest()[:12]
    cache_file = cache_dir / f"{repo_hash}_{base_commit_sha[:12]}_{adapter}.json"

    cache_data: dict[str, Any] = {"checked_classes": [], "failing_ids": []}
    if cache_file.is_file():
        with contextlib.suppress(Exception):
            cache_data = json.loads(cache_file.read_text(encoding="utf-8"))

    checked_classes: set[str] = set(cache_data.get("checked_classes") or [])
    known_failing_ids: set[str] = set(cache_data.get("failing_ids") or [])

    # Identify unique failing classes / modules that haven't been verified against base_commit_sha yet
    candidate_classes: list[str] = []
    for tc in failing_testcases:
        cls_name = str(tc.get("classname") or "").strip()
        if cls_name and cls_name not in checked_classes and cls_name not in candidate_classes:
            candidate_classes.append(cls_name)

    if not candidate_classes:
        return known_failing_ids

    tmp_wt = Path(tempfile.mkdtemp(prefix="sdlc_base_check_"))
    wt_added = False
    try:
        add_proc = subprocess.run(
            ["git", "worktree", "add", "--detach", str(tmp_wt), base_commit_sha],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if add_proc.returncode != 0:
            return known_failing_ids
        wt_added = True

        with contextlib.suppress(Exception):
            log_event(
                logger,
                logging.INFO,
                f"Checking {len(candidate_classes)} failing regression class(es) against unmodified base commit {base_commit_sha[:10]} to separate pre-existing baseline failures.",
                phase="testing",
                agent="testing_agent",
                event_type="baseline_check_start",
            )

        t_epoch = time.time()
        base_tcs: list[dict[str, Any]] = []
        if adapter == "junit_maven_surefire":
            mvnw = tmp_wt / ("mvnw.cmd" if os.name == "nt" else "mvnw")
            exe = [str(mvnw)] if mvnw.is_file() else (["mvn"] if shutil.which("mvn") else [])
            if exe:
                pom_text = (tmp_wt / "pom.xml").read_text(encoding="utf-8", errors="replace") if (tmp_wt / "pom.xml").is_file() else ""
                cmd = [*exe, "-B", "test", f"-Dtest={','.join(candidate_classes)}", "-DfailIfNoTests=false"]
                if "cyclonedx" in pom_text:
                    cmd.append("-Dcyclonedx.skip=true")
                if "git-commit-id" in pom_text:
                    cmd.append("-Dmaven.gitcommitid.skip=true")
                with contextlib.suppress(subprocess.TimeoutExpired):
                    _run_subprocess(cmd, tmp_wt, timeout=min(timeout_seconds, 180), env_extra=env_extra)
                _, _, _, _, _, _, _, base_tcs = _parse_junit_xml_dir_detailed(
                    tmp_wt / "target" / "surefire-reports", min_mtime=t_epoch
                )
        elif adapter == "junit_gradle":
            gradlew = tmp_wt / ("gradlew.bat" if os.name == "nt" else "gradlew")
            exe = [str(gradlew)] if gradlew.is_file() else (["gradle"] if shutil.which("gradle") else [])
            if exe:
                cmd = [*exe, "--no-daemon", "test"]
                for cls_name in candidate_classes:
                    cmd.extend(["--tests", cls_name])
                with contextlib.suppress(subprocess.TimeoutExpired):
                    _run_subprocess(cmd, tmp_wt, timeout=min(timeout_seconds, 180), env_extra=env_extra)
                _, _, _, _, _, _, _, base_tcs = _parse_junit_xml_dir_detailed(
                    tmp_wt / "build" / "test-results" / "test", min_mtime=t_epoch
                )
        elif adapter == "pytest":
            py_exe, _ = _resolve_python_interpreter(tmp_wt)
            xml_out = tmp_wt / ".sdlc_base_check.xml"
            py_targets = [
                c.replace(".", "/") + ".py"
                for c in candidate_classes
                if (tmp_wt / (c.replace(".", "/") + ".py")).is_file()
            ]
            if py_targets:
                cmd = [py_exe, "-m", "pytest", "-q", f"--junitxml={xml_out}", *py_targets]
                with contextlib.suppress(subprocess.TimeoutExpired):
                    _run_subprocess(cmd, tmp_wt, timeout=min(timeout_seconds, 120))
                _, _, _, _, _, _, _, base_tcs = _parse_junit_xml_dir_detailed(xml_out, min_mtime=t_epoch)

        for tc in base_tcs:
            if tc.get("status") == "failed" and tc.get("id"):
                known_failing_ids.add(str(tc["id"]))
        checked_classes.update(candidate_classes)
        with contextlib.suppress(OSError):
            cache_file.write_text(
                json.dumps(
                    {
                        "base_commit_sha": base_commit_sha,
                        "adapter": adapter,
                        "checked_classes": sorted(checked_classes),
                        "failing_ids": sorted(known_failing_ids),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
    finally:
        if wt_added:
            with contextlib.suppress(Exception):
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(tmp_wt)],
                    cwd=str(repo_dir),
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
        shutil.rmtree(tmp_wt, ignore_errors=True)

    return known_failing_ids


def run_testing_agent(
    *,
    workspace_path: str | Path,
    generated_test_files: list[str] | None = None,
    timeout_seconds: int = 300,
    preferred_runner: str = "auto",
    expected_branch: str | None = None,
    artifact_digest: str = "",
    jira_issue_key: str = "",
    execution_id: str = "",
    repository: str = "",
    correction_attempt_count: int = 0,
    run_targeted_first: bool = True,
    base_commit_sha: str = "",
    target_repo_path: str | Path | None = None,
) -> TestingEvidenceRecord:
    """Deterministic, repository-independent test execution engine (zero LLM calls).

    1. Preflight checks (workspace, branch, artifacts, framework, runtime, wrapper, guardrail)
    2. Purge stale reports from prior runs
    3. Execute targeted generated tests first (when present) for rapid feedback
    4. Execute full mandatory regression suite with timeout & argument list
    5. Parse real JUnit/Surefire/Failsafe/JaCoCo reports belonging strictly to this execution
    6. Verify generated test execution evidence and classify failures deterministically
    """
    with log_context(
        jira_issue_key=jira_issue_key or None,
        execution_id=execution_id or None,
        phase="testing",
        agent="testing_agent",
    ):
        return _run_testing_agent_impl(
            workspace_path=workspace_path,
            generated_test_files=generated_test_files,
            timeout_seconds=timeout_seconds,
            preferred_runner=preferred_runner,
            expected_branch=expected_branch,
            artifact_digest=artifact_digest,
            jira_issue_key=jira_issue_key,
            execution_id=execution_id,
            repository=repository,
            correction_attempt_count=correction_attempt_count,
            run_targeted_first=run_targeted_first,
            base_commit_sha=base_commit_sha,
            target_repo_path=target_repo_path,
        )


def _run_testing_agent_impl(
    *,
    workspace_path: str | Path,
    generated_test_files: list[str] | None,
    timeout_seconds: int,
    preferred_runner: str,
    expected_branch: str | None,
    artifact_digest: str,
    jira_issue_key: str,
    execution_id: str,
    repository: str,
    correction_attempt_count: int,
    run_targeted_first: bool,
    base_commit_sha: str,
    target_repo_path: str | Path | None,
) -> TestingEvidenceRecord:
    ws = Path(workspace_path)
    started_at = utc_now_iso()
    t0 = time.perf_counter()
    gen_files = [f.replace("\\", "/") for f in (generated_test_files or [])]
    runner = (preferred_runner or "auto").strip().lower()
    repo_label = repository or ws.name
    base_meta = {
        "jira_issue_key": jira_issue_key,
        "execution_id": execution_id,
        "repository": repo_label,
        "feature_branch": expected_branch or "",
        "started_at": started_at,
        "artifact_digest": artifact_digest,
        "generated_test_files": gen_files,
        "correction_attempt_count": correction_attempt_count,
    }

    with contextlib.suppress(Exception):
        log_event(
            logger,
            logging.INFO,
            f"Testing Agent started (repo='{repo_label}', branch='{expected_branch or '-'}', runner='{runner}', generated_files={len(gen_files)}).",
            phase="testing",
            agent="testing_agent",
            event_type="testing_started",
        )

    def _blocked(adapter: str, msg: str, *, runtime_info: str = "Unavailable", cmd: str = "", cls: str = "infrastructure_error") -> TestingEvidenceRecord:
        with contextlib.suppress(Exception):
            log_event(
                logger,
                logging.ERROR,
                f"Testing preflight blocked ({adapter}): {msg}",
                phase="testing",
                agent="testing_agent",
                event_type="testing_blocked",
            )
        return TestingEvidenceRecord(
            **base_meta,
            execution_status="blocked",
            current_testing_phase="preflight",
            build_succeeded=False,
            build_command=cmd,
            test_command=cmd,
            adapter=adapter,
            runtime_info=runtime_info,
            completed_at=utc_now_iso(),
            failure_classification=cls,  # type: ignore[arg-type]
            failure_details=[msg],
            evidence_verified=False,
            duration_seconds=round(time.perf_counter() - t0, 3),
        )

    # Preflight 1: workspace exists
    if not ws.is_dir():
        return _blocked("missing_workspace", f"[ENV_ERROR] Target workspace does not exist: {ws}")

    # Preflight 2: expected feature branch check
    branch_err = _preflight_check_branch(ws, expected_branch)
    if branch_err:
        return _blocked("preflight_guard", branch_err)

    # Preflight 3: framework detection (respect explicit selection; never auto-switch on error)
    detected = detect_repository_frameworks(ws)
    with contextlib.suppress(Exception):
        log_event(
            logger,
            logging.INFO,
            f"Detected frameworks: {detected or ['none']} (configured runner='{runner}').",
            phase="testing",
            agent="testing_agent",
            event_type="framework_detected",
        )

    has_gradle = "gradle" in detected
    has_maven = "maven" in detected
    has_pytest = "pytest" in detected

    selected: str | None = None
    if runner in {"maven", "gradle", "pytest"}:
        if (runner == "maven" and has_maven) or (runner == "gradle" and has_gradle) or (runner == "pytest" and has_pytest):
            selected = runner
        else:
            return _blocked(
                runner,
                f"[ENV_ERROR] Configured test runner '{runner}' is not supported by target repository (detected frameworks: {', '.join(detected) or 'none'}).",
            )
    else:
        for fw in ("maven", "gradle", "pytest"):
            if fw in detected:
                selected = fw
                break

    if selected is None:
        return _blocked(
            "unsupported",
            f"[ENV_ERROR] No supported test framework (maven, gradle, pytest) detected in '{ws}' (found: {', '.join(detected) or 'none'}).",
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
            return _blocked(
                "junit_gradle",
                "[ENV_ERROR] Neither Gradle wrapper (gradlew) nor 'gradle' executable is available.",
            )

        required_java = _detect_required_java_version(ws)
        java_home = _resolve_java_home(min_major=required_java)
        if java_home is None:
            return _blocked(
                "junit_gradle",
                f"[ENV_ERROR] Valid JDK (Java {required_java or 17}+) with javac was not found.",
            )
        actual_major, runtime_info = _get_java_major_version(java_home)
        if required_java and actual_major and actual_major < required_java:
            return _blocked(
                "junit_gradle",
                f"[ENV_ERROR] Repository requires Java {required_java}+, but detected Java {actual_major} ({java_home}).",
                runtime_info=runtime_info,
            )

        report_dir = ws / "build" / "test-results" / "test"
        env_extra = {
            "JAVA_HOME": str(java_home),
            "PATH": str(java_home / "bin") + os.pathsep + os.environ.get("PATH", ""),
        }

        targeted_cmd_str = ""
        gen_java_classes = [
            fqcn
            for gf in gen_files
            if (ws / gf).is_file() and (fqcn := _java_fqcn_from_test_path(gf))
        ]
        if run_targeted_first and gen_java_classes:
            t_cmd = [*exe, "--no-daemon", "test"]
            for cls_name in gen_java_classes:
                t_cmd.extend(["--tests", cls_name])
            guard_err = _validate_test_command_guardrail(t_cmd)
            if guard_err:
                return _blocked("junit_gradle", guard_err, runtime_info=runtime_info, cmd=" ".join(t_cmd), cls="policy_violation")
            targeted_cmd_str = " ".join(t_cmd)
            _purge_stale_xml_reports(report_dir)
            t_epoch = time.time()
            try:
                t_proc = _run_with_transient_retry(t_cmd, ws, timeout=timeout_seconds, env_extra=env_extra)
            except subprocess.TimeoutExpired:
                return TestingEvidenceRecord(
                    **base_meta,
                    execution_status="timed_out",
                    current_testing_phase="targeted_tests",
                    build_succeeded=False,
                    build_command=targeted_cmd_str,
                    targeted_command=targeted_cmd_str,
                    test_command=targeted_cmd_str,
                    adapter="junit_gradle",
                    runtime_info=runtime_info,
                    completed_at=utc_now_iso(),
                    failure_classification="timeout",
                    failure_details=[f"Gradle targeted test execution timed out after {timeout_seconds}s."],
                    evidence_verified=False,
                    duration_seconds=round(time.perf_counter() - t0, 3),
                )
            if t_proc.returncode != 0:
                combined = scrub_secrets((t_proc.stdout or "") + "\n" + (t_proc.stderr or ""))
                total, passed, failed, skipped, failures, report_paths, stale, testcases = (
                    _parse_junit_xml_dir_detailed(report_dir, min_mtime=t_epoch)
                )
                return _finalize_test_result(
                    workspace=ws,
                    base_meta=base_meta,
                    adapter="junit_gradle",
                    cmd=t_cmd,
                    targeted_cmd=targeted_cmd_str,
                    phase_label="targeted_tests",
                    runtime_info=runtime_info,
                    exit_code=t_proc.returncode,
                    total=total,
                    passed=passed,
                    failed=failed,
                    skipped=skipped,
                    failures=failures,
                    report_paths=report_paths,
                    stale_detected=stale,
                    testcases=testcases,
                    combined_logs=combined,
                    line_cov=None,
                    branch_cov=None,
                    gen_files=gen_files,
                    duration=round(time.perf_counter() - t0, 3),
                )

        # Full mandatory Gradle regression suite
        cmd = [*exe, "--no-daemon", "test"]
        guard_err = _validate_test_command_guardrail(cmd)
        if guard_err:
            return _blocked("junit_gradle", guard_err, runtime_info=runtime_info, cmd=" ".join(cmd), cls="policy_violation")
        _purge_stale_xml_reports(report_dir)
        run_start_epoch = time.time()
        try:
            proc = _run_with_transient_retry(cmd, ws, timeout=timeout_seconds, env_extra=env_extra)
        except subprocess.TimeoutExpired:
            return TestingEvidenceRecord(
                **base_meta,
                execution_status="timed_out",
                current_testing_phase="regression_suite",
                build_succeeded=False,
                build_command=" ".join(cmd),
                targeted_command=targeted_cmd_str,
                test_command=" ".join(cmd),
                adapter="junit_gradle",
                runtime_info=runtime_info,
                completed_at=utc_now_iso(),
                failure_classification="timeout",
                failure_details=[f"Gradle test execution timed out after {timeout_seconds}s."],
                evidence_verified=False,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )

        combined = scrub_secrets((proc.stdout or "") + "\n" + (proc.stderr or ""))
        total, passed, failed, skipped, failures, report_paths, stale, testcases = (
            _parse_junit_xml_dir_detailed(report_dir, min_mtime=run_start_epoch)
        )
        line_cov, branch_cov = _parse_jacoco_xml(ws)
        return _finalize_test_result(
            workspace=ws,
            base_meta=base_meta,
            adapter="junit_gradle",
            cmd=cmd,
            targeted_cmd=targeted_cmd_str,
            phase_label="regression_suite",
            runtime_info=runtime_info,
            exit_code=proc.returncode,
            total=total,
            passed=passed,
            failed=failed,
            skipped=skipped,
            failures=failures,
            report_paths=report_paths,
            stale_detected=stale,
            testcases=testcases,
            combined_logs=combined,
            line_cov=line_cov,
            branch_cov=branch_cov,
            gen_files=gen_files,
            duration=round(time.perf_counter() - t0, 3),
            base_commit_sha=base_commit_sha,
            target_repo_path=Path(target_repo_path) if target_repo_path else None,
            env_extra=env_extra,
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
            return _blocked(
                "junit_maven_surefire",
                "[ENV_ERROR] Neither Maven wrapper (mvnw) nor 'mvn' executable is available on PATH.",
            )

        required_java = _detect_required_java_version(ws)
        java_home = _resolve_java_home(min_major=required_java)
        if java_home is None:
            current_jh = os.environ.get("JAVA_HOME", "(unset)")
            return _blocked(
                "junit_maven_surefire",
                (
                    f"[ENV_ERROR] Valid JDK (Java {required_java or 17}+) with javac was not found "
                    f"(JAVA_HOME='{current_jh}'). Install JDK {required_java or 17} and restart FastAPI."
                ),
                cmd=" ".join([*exe, "-B", "test"]),
            )

        actual_major, runtime_info = _get_java_major_version(java_home)
        if required_java and actual_major and actual_major < required_java:
            return _blocked(
                "junit_maven_surefire",
                f"[ENV_ERROR] Repository requires Java {required_java}+, but detected Java {actual_major} ({java_home}).",
                runtime_info=runtime_info,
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
            with contextlib.suppress(subprocess.TimeoutExpired):
                _run_subprocess(
                    [*exe, "-B", "spring-javaformat:apply"],
                    ws,
                    timeout=min(timeout_seconds, 120),
                    env_extra=env_extra,
                )

        policy_flags: list[str] = []
        if "cyclonedx" in pom_text:
            policy_flags.append("-Dcyclonedx.skip=true")
        if "git-commit-id" in pom_text:
            policy_flags.append("-Dmaven.gitcommitid.skip=true")

        surefire_dir = ws / "target" / "surefire-reports"
        failsafe_dir = ws / "target" / "failsafe-reports"

        # Phase A: Targeted generated Java tests first for rapid feedback (Section 10)
        targeted_cmd_str = ""
        gen_java_classes = [
            fqcn
            for gf in gen_files
            if (ws / gf).is_file() and (fqcn := _java_fqcn_from_test_path(gf))
        ]
        if run_targeted_first and gen_java_classes:
            t_cmd = [
                *exe,
                "-B",
                "test",
                f"-Dtest={','.join(gen_java_classes)}",
                "-DfailIfNoTests=true",
                *policy_flags,
            ]
            guard_err = _validate_test_command_guardrail(t_cmd)
            if guard_err:
                return _blocked("junit_maven_surefire", guard_err, runtime_info=runtime_info, cmd=" ".join(t_cmd), cls="policy_violation")
            targeted_cmd_str = " ".join(t_cmd)
            _purge_stale_xml_reports(surefire_dir)
            _purge_stale_xml_reports(failsafe_dir)
            t_epoch = time.time()
            try:
                t_proc = _run_with_transient_retry(t_cmd, ws, timeout=timeout_seconds, env_extra=env_extra)
            except subprocess.TimeoutExpired:
                return TestingEvidenceRecord(
                    **base_meta,
                    execution_status="timed_out",
                    current_testing_phase="targeted_tests",
                    build_succeeded=False,
                    build_command=targeted_cmd_str,
                    targeted_command=targeted_cmd_str,
                    test_command=targeted_cmd_str,
                    adapter="junit_maven_surefire",
                    runtime_info=runtime_info,
                    completed_at=utc_now_iso(),
                    failure_classification="timeout",
                    failure_details=[f"Maven targeted test execution timed out after {timeout_seconds}s."],
                    evidence_verified=False,
                    duration_seconds=round(time.perf_counter() - t0, 3),
                )
            if t_proc.returncode != 0:
                combined = scrub_secrets((t_proc.stdout or "") + "\n" + (t_proc.stderr or ""))
                s_tot, s_pass, s_fail, s_skip, s_errs, s_paths, s_stale, s_tcs = (
                    _parse_junit_xml_dir_detailed(surefire_dir, min_mtime=t_epoch)
                )
                return _finalize_test_result(
                    workspace=ws,
                    base_meta=base_meta,
                    adapter="junit_maven_surefire",
                    cmd=t_cmd,
                    targeted_cmd=targeted_cmd_str,
                    phase_label="targeted_tests",
                    runtime_info=runtime_info,
                    exit_code=t_proc.returncode,
                    total=s_tot,
                    passed=s_pass,
                    failed=s_fail,
                    skipped=s_skip,
                    failures=s_errs,
                    report_paths=s_paths,
                    stale_detected=s_stale,
                    testcases=s_tcs,
                    combined_logs=combined,
                    line_cov=None,
                    branch_cov=None,
                    gen_files=gen_files,
                    duration=round(time.perf_counter() - t0, 3),
                )

        # Phase B: Full mandatory Maven regression suite
        cmd = [*exe, "-B", "test", *policy_flags]
        guard_err = _validate_test_command_guardrail(cmd)
        if guard_err:
            return _blocked("junit_maven_surefire", guard_err, runtime_info=runtime_info, cmd=" ".join(cmd), cls="policy_violation")

        _purge_stale_xml_reports(surefire_dir)
        _purge_stale_xml_reports(failsafe_dir)
        run_start_epoch = time.time()

        try:
            proc = _run_with_transient_retry(cmd, ws, timeout=timeout_seconds, env_extra=env_extra)
        except subprocess.TimeoutExpired:
            return TestingEvidenceRecord(
                **base_meta,
                execution_status="timed_out",
                current_testing_phase="regression_suite",
                build_succeeded=False,
                build_command=" ".join(cmd),
                targeted_command=targeted_cmd_str,
                test_command=" ".join(cmd),
                adapter="junit_maven_surefire",
                runtime_info=runtime_info,
                completed_at=utc_now_iso(),
                failure_classification="timeout",
                failure_details=[f"Maven test execution timed out after {timeout_seconds}s."],
                evidence_verified=False,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )

        combined = scrub_secrets((proc.stdout or "") + "\n" + (proc.stderr or ""))
        s_tot, s_pass, s_fail, s_skip, s_errs, s_paths, s_stale, s_tcs = (
            _parse_junit_xml_dir_detailed(surefire_dir, min_mtime=run_start_epoch)
        )
        f_tot, f_pass, f_fail, f_skip, f_errs, f_paths, f_stale, f_tcs = (
            _parse_junit_xml_dir_detailed(failsafe_dir, min_mtime=run_start_epoch)
        )
        line_cov, branch_cov = _parse_jacoco_xml(ws)

        return _finalize_test_result(
            workspace=ws,
            base_meta=base_meta,
            adapter="junit_maven_surefire",
            cmd=cmd,
            targeted_cmd=targeted_cmd_str,
            phase_label="regression_suite",
            runtime_info=runtime_info,
            exit_code=proc.returncode,
            total=s_tot + f_tot,
            passed=s_pass + f_pass,
            failed=s_fail + f_fail,
            skipped=s_skip + f_skip,
            failures=s_errs + f_errs,
            report_paths=s_paths + f_paths,
            stale_detected=(s_stale or f_stale),
            testcases=s_tcs + f_tcs,
            combined_logs=combined,
            line_cov=line_cov,
            branch_cov=branch_cov,
            gen_files=gen_files,
            duration=round(time.perf_counter() - t0, 3),
            base_commit_sha=base_commit_sha,
            target_repo_path=Path(target_repo_path) if target_repo_path else None,
            env_extra=env_extra,
        )

    # ------------------------------------------------------------------
    # 3. Python / pytest Execution
    # ------------------------------------------------------------------
    py_exe, runtime_info = _resolve_python_interpreter(ws)
    run_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", execution_id) if execution_id else "current"
    artifact_dir = ws / ".sdlc_artifacts" / run_tag
    artifact_dir.mkdir(parents=True, exist_ok=True)
    targeted_xml = artifact_dir / "targeted-test-results.xml"
    junit_xml = artifact_dir / "test-results.xml"

    # Phase A: Targeted generated Python tests first (Section 10)
    targeted_cmd_str = ""
    gen_py_files = [gf for gf in gen_files if gf.endswith(".py") and (ws / gf).is_file()]
    if run_targeted_first and gen_py_files:
        t_cmd = [py_exe, "-m", "pytest", "-q", f"--junitxml={targeted_xml}", *gen_py_files]
        guard_err = _validate_test_command_guardrail(t_cmd)
        if guard_err:
            return _blocked("pytest", guard_err, runtime_info=runtime_info, cmd=" ".join(t_cmd), cls="policy_violation")
        targeted_cmd_str = " ".join(t_cmd)
        _purge_stale_xml_reports(targeted_xml)
        t_epoch = time.time()
        try:
            t_proc = _run_with_transient_retry(t_cmd, ws, timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            return TestingEvidenceRecord(
                **base_meta,
                execution_status="timed_out",
                current_testing_phase="targeted_tests",
                build_succeeded=False,
                build_command=targeted_cmd_str,
                targeted_command=targeted_cmd_str,
                test_command=targeted_cmd_str,
                adapter="pytest",
                runtime_info=runtime_info,
                completed_at=utc_now_iso(),
                failure_classification="timeout",
                failure_details=[f"pytest targeted execution timed out after {timeout_seconds}s."],
                evidence_verified=False,
                duration_seconds=round(time.perf_counter() - t0, 3),
            )
        if t_proc.returncode != 0:
            combined = scrub_secrets((t_proc.stdout or "") + "\n" + (t_proc.stderr or ""))
            total, passed, failed, skipped, failures, report_paths, stale, testcases = (
                _parse_junit_xml_dir_detailed(targeted_xml, min_mtime=t_epoch)
            )
            return _finalize_test_result(
                workspace=ws,
                base_meta=base_meta,
                adapter="pytest",
                cmd=t_cmd,
                targeted_cmd=targeted_cmd_str,
                phase_label="targeted_tests",
                runtime_info=runtime_info,
                exit_code=t_proc.returncode,
                total=total,
                passed=passed,
                failed=failed,
                skipped=skipped,
                failures=failures,
                report_paths=report_paths,
                stale_detected=stale,
                testcases=testcases,
                combined_logs=combined,
                line_cov=None,
                branch_cov=None,
                gen_files=gen_files,
                duration=round(time.perf_counter() - t0, 3),
            )

    # Phase B: Full mandatory pytest regression suite
    _purge_stale_xml_reports(junit_xml)
    run_start_epoch = time.time()
    cmd = [py_exe, "-m", "pytest", "-q", f"--junitxml={junit_xml}"]
    guard_err = _validate_test_command_guardrail(cmd)
    if guard_err:
        return _blocked("pytest", guard_err, runtime_info=runtime_info, cmd=" ".join(cmd), cls="policy_violation")

    try:
        proc = _run_with_transient_retry(cmd, ws, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        return TestingEvidenceRecord(
            **base_meta,
            execution_status="timed_out",
            current_testing_phase="regression_suite",
            build_succeeded=False,
            build_command=" ".join(cmd),
            targeted_command=targeted_cmd_str,
            test_command=" ".join(cmd),
            adapter="pytest",
            runtime_info=runtime_info,
            completed_at=utc_now_iso(),
            failure_classification="timeout",
            failure_details=[f"pytest timed out after {timeout_seconds}s."],
            evidence_verified=False,
            duration_seconds=round(time.perf_counter() - t0, 3),
        )

    combined = scrub_secrets((proc.stdout or "") + "\n" + (proc.stderr or ""))
    total, passed, failed, skipped, failures, report_paths, stale, testcases = (
        _parse_junit_xml_dir_detailed(junit_xml, min_mtime=run_start_epoch)
    )
    return _finalize_test_result(
        workspace=ws,
        base_meta=base_meta,
        adapter="pytest",
        cmd=cmd,
        targeted_cmd=targeted_cmd_str,
        phase_label="regression_suite",
        runtime_info=runtime_info,
        exit_code=proc.returncode,
        total=total,
        passed=passed,
        failed=failed,
        skipped=skipped,
        failures=failures,
        report_paths=report_paths,
        stale_detected=stale,
        testcases=testcases,
        combined_logs=combined,
        line_cov=None,
        branch_cov=None,
        gen_files=gen_files,
        duration=round(time.perf_counter() - t0, 3),
        base_commit_sha=base_commit_sha,
        target_repo_path=Path(target_repo_path) if target_repo_path else None,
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
    duration: float,
    workspace: Path | None = None,
    base_meta: dict[str, Any] | None = None,
    targeted_cmd: str = "",
    phase_label: str = "regression_suite",
    testcases: list[dict[str, Any]] | None = None,
    artifact_digest: str = "",
    base_commit_sha: str = "",
    target_repo_path: Path | None = None,
    env_extra: dict[str, str] | None = None,
) -> TestingEvidenceRecord:
    """Apply strict evidence verification rules (Sections 10 & 13): never pass without fresh, complete test reports."""
    details = list(failures)
    structured_errors = extract_structured_compiler_errors(workspace, combined_logs) if workspace is not None else []
    if exit_code != 0 and not details:
        details.append(_extract_error_lines(adapter, combined_logs, exit_code))
    for se in structured_errors[:5]:
        loc = f"{se['file']}:{se['line']}" if se.get("line") else se["file"]
        summary_line = f"{loc} — {se['message']}"
        if not any(summary_line in d for d in details):
            details.append(summary_line)

    (
        gen_exec,
        gen_pass,
        gen_fail,
        gen_results,
        reg_tot,
        reg_pass,
        reg_fail,
        reg_skip,
    ) = _match_generated_test_results(gen_files, list(testcases or []))

    meta = dict(base_meta or {})
    if artifact_digest and not meta.get("artifact_digest"):
        meta["artifact_digest"] = artifact_digest
    if "generated_test_files" not in meta:
        meta["generated_test_files"] = gen_files

    completed_at = utc_now_iso()
    common_fields = {
        **meta,
        "completed_at": completed_at,
        "current_testing_phase": phase_label,
        "exit_code": exit_code,
        "build_command": " ".join(cmd),
        "targeted_command": targeted_cmd,
        "test_command": " ".join(cmd),
        "adapter": adapter,
        "runtime_info": runtime_info,
        "duration_seconds": duration,
        "line_coverage_percent": line_cov,
        "branch_coverage_percent": branch_cov,
        "generated_tests_executed": gen_exec,
        "generated_tests_passed": gen_pass,
        "generated_tests_failed": gen_fail,
        "generated_test_results": gen_results[:50],
        "regression_tests_total": reg_tot,
        "regression_tests_passed": reg_pass,
        "regression_tests_failed": reg_fail,
        "regression_tests_skipped": reg_skip,
        "structured_errors": structured_errors,
        "logs_excerpt": "\n".join(combined_logs.splitlines()[-60:]),
    }

    # Case 1: Stale test reports detected and no fresh reports generated
    if stale_detected and not report_paths:
        details.append("Only stale test reports from a previous execution were found; fresh reports missing.")
        return TestingEvidenceRecord(
            **common_fields,
            execution_status="failed",
            build_succeeded=False,
            tests_discovered=0,
            total_tests=0,
            passed_tests=0,
            failed_tests=0,
            skipped_tests=0,
            report_paths=[],
            failure_classification="stale_report",
            failure_details=details,
            evidence_verified=False,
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
                **common_fields,
                execution_status="no_tests_discovered",
                build_succeeded=(exit_code == 0),
                tests_discovered=0,
                total_tests=0,
                passed_tests=0,
                failed_tests=0,
                skipped_tests=0,
                report_paths=report_paths,
                failure_classification="no_tests_discovered",
                failure_details=details,
                evidence_verified=False,
            )
        if exit_code == 0 and not report_paths:
            details.append("Command exited 0 but mandatory JUnit XML test report was not generated.")
            return TestingEvidenceRecord(
                **common_fields,
                execution_status="failed",
                build_succeeded=True,
                tests_discovered=None,
                total_tests=0,
                passed_tests=0,
                failed_tests=0,
                skipped_tests=0,
                report_paths=[],
                failure_classification="missing_report",
                failure_details=details,
                evidence_verified=False,
            )

    # Case 3: Generated runnable test files were specified, yet ZERO generated tests actually executed (Section 10)
    runnable_gen = [
        f for f in gen_files if f.lower().endswith((".java", ".kt", ".py", ".ts", ".js"))
    ]
    if exit_code == 0 and runnable_gen and gen_exec == 0:
        details.append(
            "Generated tests were not executed: expected test files "
            f"({', '.join(runnable_gen[:5])}) produced 0 executed test cases in verified XML reports."
        )
        return TestingEvidenceRecord(
            **common_fields,
            execution_status="failed",
            build_succeeded=True,
            tests_discovered=total,
            total_tests=total,
            passed_tests=passed,
            failed_tests=failed,
            skipped_tests=skipped,
            report_paths=report_paths,
            failure_classification="generated_tests_not_executed",
            failure_details=details,
            evidence_verified=False,
        )

    evidence_verified = bool(report_paths) and total > 0
    build_succeeded = exit_code == 0

    # Separate pre-existing baseline failures on unmodified base_commit_sha from NEW regressions caused by this Jira PR
    preexisting_failures: list[str] = []
    effective_failed = failed
    effective_details = list(details)
    if (
        phase_label == "regression_suite"
        and evidence_verified
        and failed > 0
        and gen_fail == 0
        and base_commit_sha
        and target_repo_path is not None
        and testcases
    ):
        failing_reg_tcs = [
            tc
            for tc in testcases
            if tc.get("status") == "failed"
            and tc.get("id") not in {g.get("id") for g in gen_results}
        ]
        if failing_reg_tcs:
            known_base_ids = _verify_preexisting_baseline_failures(
                target_repo_path=target_repo_path,
                base_commit_sha=base_commit_sha,
                adapter=adapter,
                failing_testcases=failing_reg_tcs,
                env_extra=env_extra,
            )
            if known_base_ids:
                base_matched_ids = {
                    str(tc["id"]) for tc in failing_reg_tcs if str(tc.get("id")) in known_base_ids
                }
                if base_matched_ids:
                    preexisting_failures = [
                        d for d in details if any(d.startswith(bid + ":") or bid in d for bid in base_matched_ids)
                    ] or sorted(base_matched_ids)
                    effective_details = [
                        d for d in details if not any(d.startswith(bid + ":") or bid in d for bid in base_matched_ids)
                    ]
                    effective_failed = max(failed - len(base_matched_ids), 0)
                    if effective_failed == 0:
                        build_succeeded = True
                    with contextlib.suppress(Exception):
                        log_event(
                            logger,
                            logging.INFO,
                            (
                                f"Baseline comparison against {base_commit_sha[:10]}: "
                                f"{len(base_matched_ids)} pre-existing baseline failure(s) separated; "
                                f"{effective_failed} new regression failure(s) remain."
                            ),
                            phase="testing",
                            agent="testing_agent",
                            event_type="baseline_failures_separated",
                        )

    if build_succeeded and evidence_verified and effective_failed == 0:
        exec_status = "passed"
        failure_cls = "none"
    else:
        failure_cls, _ = classify_test_failure(
            failure_details=effective_details,
            logs_excerpt=combined_logs,
            generated_test_files=gen_files,
            build_succeeded=build_succeeded,
            failed_tests=effective_failed,
            exit_code=exit_code,
        )
        exec_status = "blocked" if failure_cls in {"infrastructure_error", "policy_violation"} else "failed"

    result = TestingEvidenceRecord(
        **common_fields,
        execution_status=exec_status,  # type: ignore[arg-type]
        build_succeeded=build_succeeded,
        tests_discovered=total if evidence_verified else None,
        total_tests=total,
        passed_tests=passed,
        failed_tests=effective_failed,
        skipped_tests=skipped,
        preexisting_baseline_failures=preexisting_failures,
        new_regression_failures=effective_failed,
        report_paths=report_paths,
        failure_classification=failure_cls,  # type: ignore[arg-type]
        failure_details=effective_details,
        evidence_verified=evidence_verified,
    )
    with contextlib.suppress(Exception):
        log_event(
            logger,
            logging.INFO if result.execution_status == "passed" else logging.WARNING,
            (
                f"Testing finished ({result.execution_status}): {passed}/{total} passed "
                f"(generated={gen_pass}/{gen_exec}, regression={reg_pass}/{reg_tot}), "
                f"{failed} failed, {skipped} skipped (classification={failure_cls})."
            ),
            phase="testing",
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
                "generated_executed": gen_exec,
                "regression_total": reg_tot,
                "classification": failure_cls,
                "evidence_verified": evidence_verified,
            },
        )
    return result
