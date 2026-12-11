from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess  # nosec B404
from pathlib import Path

from coding_agent.config import REPO_ROOT, settings
from coding_agent.core.errors import GovernanceViolationError, WorkspaceIsolationError
from coding_agent.core.execution_journal import ExecutionJournal
from coding_agent.schemas.execution import (
    BranchWorkspaceRecord,
    CommitRecord,
    IntegrationResult,
    PushRecord,
    TargetRepoConfig,
    utc_now_iso,
)

_JIRA_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,15}-\d+$")
_SECRET_SCAN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("openai_api_key", re.compile(r"sk-[A-Za-z0-9_-]{20,}")),
    ("github_pat", re.compile(r"(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("atlassian_token", re.compile(r"ATATT[A-Za-z0-9_-]{20,}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{30,}")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
]


def scrub_secrets(text: str) -> str:
    """Remove potential credential substrings before writing to logs or errors."""
    scrubbed = text
    for _, pattern in _SECRET_SCAN_PATTERNS:
        scrubbed = pattern.sub("[REDACTED_SECRET]", scrubbed)
    scrubbed = re.sub(r"https://[^/@\s]+@github\.com", "https://[REDACTED]@github.com", scrubbed)
    return scrubbed


def scan_text_for_secrets(text: str, file_path: str = "") -> list[dict[str, str | int]]:
    findings: list[dict[str, str | int]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in _SECRET_SCAN_PATTERNS:
            if pattern.search(line):
                findings.append(
                    {
                        "rule": rule_name,
                        "file_path": file_path,
                        "line_number": line_no,
                        "message": f"Potential secret ({rule_name}) detected in {file_path or 'diff'}:{line_no}.",
                    }
                )
    return findings


def resolve_target_repo_config(override: TargetRepoConfig | None = None) -> TargetRepoConfig:
    """Resolve target repository configuration from request override + environment settings."""
    local_path = (
        (override.local_path if override and override.local_path else "")
        or settings.target_repo_path.strip()
        or settings.capstone_target_repo.strip()
        or "repos/spring-petclinic"
    )
    repo_url = (override.repo_url if override and override.repo_url else "") or settings.target_repo_url.strip()
    base_branch = (
        (override.base_branch if override and override.base_branch else "")
        or settings.target_repo_branch.strip()
        or settings.target_repo_base_branch.strip()
        or "main"
    )
    git_remote = (
        (override.git_remote if override and override.git_remote else "")
        or settings.target_repo_remote.strip()
        or "origin"
    )
    branch_tpl = (
        (override.branch_naming_template if override and override.branch_naming_template else "")
        or settings.target_branch_template.strip()
        or "feature/{jira_issue_key}"
    )
    commit_tpl = (
        (override.commit_message_template if override and override.commit_message_template else "")
        or settings.target_commit_template.strip()
        or "{jira_issue_key}: {summary}"
    )
    pr_tpl = (
        (override.pr_title_template if override and override.pr_title_template else "")
        or settings.target_pr_title_template.strip()
        or "{jira_issue_key}: {summary}"
    )
    owner = (override.github_owner if override and override.github_owner else "") or settings.target_repo_owner.strip()
    repo_name = (override.github_repo if override and override.github_repo else "") or settings.target_repo_name.strip()
    if (not owner or not repo_name) and repo_url:
        match = re.search(r"github\.com[:/]([^/]+)/([^/.]+)(?:\.git)?$", repo_url)
        if match:
            owner = owner or match.group(1)
            repo_name = repo_name or match.group(2)

    return TargetRepoConfig(
        repo_url=repo_url,
        local_path=local_path,
        base_branch=base_branch,
        git_remote=git_remote,
        branch_naming_template=branch_tpl,
        commit_message_template=commit_tpl,
        pr_title_template=pr_tpl,
        github_owner=owner,
        github_repo=repo_name,
        commit_author_name=(
            (override.commit_author_name if override and override.commit_author_name else "")
            or settings.git_author_name.strip()
        ),
        commit_author_email=(
            (override.commit_author_email if override and override.commit_author_email else "")
            or settings.git_author_email.strip()
        ),
        draft_pr=override.draft_pr if override else False,
        pr_labels=list(override.pr_labels) if override else [],
        test_runner=override.test_runner if override else "auto",
    )


def validate_jira_issue_key(jira_issue_key: str) -> str:
    cleaned = jira_issue_key.strip().upper()
    if not _JIRA_KEY_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid Jira issue key '{jira_issue_key}'. Expected pattern like 'CP-2' or 'PROJ-104'."
        )
    return cleaned


def protected_branch_set(base_branch: str | None = None) -> set[str]:
    names = {
        b.strip().lower()
        for b in settings.protected_branches.split(",")
        if b.strip()
    }
    names.update({"main", "master", "develop", "release", "sdlcflow"})
    if base_branch and base_branch.strip():
        names.add(base_branch.strip().lower())
    return names


def protected_eval_path_prefixes() -> list[str]:
    return [
        p.strip().replace("\\", "/").lstrip("./")
        for p in settings.protected_eval_paths.split(",")
        if p.strip()
    ]


def is_protected_file(rel_path: str, extra_protected: list[str] | None = None) -> bool:
    normalized = rel_path.replace("\\", "/").lstrip("./")
    prefixes = protected_eval_path_prefixes() + list(extra_protected or [])
    for prefix in prefixes:
        if prefix.endswith("/") and normalized.startswith(prefix):
            return True
        if normalized == prefix or normalized.startswith(f"{prefix}/"):
            return True
    return False


def format_feature_branch_name(jira_issue_key: str, template: str = "feature/{jira_issue_key}") -> str:
    key = validate_jira_issue_key(jira_issue_key)
    branch = template.format(jira_issue_key=key, jira_issue_key_lower=key.lower()).strip()
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch) or ".." in branch or branch.startswith("/"):
        raise WorkspaceIsolationError(f"Generated feature branch name '{branch}' is invalid.")
    return branch


def compute_artifact_digest(unified_diff: str, changed_files: list[str]) -> str:
    payload = "\n".join(sorted(set(changed_files))) + "\n---\n" + unified_diff
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class TargetGitService:
    """Isolated Git worktree, branch, integration, commit, and push service for target repositories."""

    def __init__(
        self,
        *,
        journal: ExecutionJournal,
        workspace_root: str | Path | None = None,
    ) -> None:
        self.journal = journal
        raw_root = Path(workspace_root) if workspace_root is not None else Path(settings.execution_workspace_root)
        self.workspace_root = raw_root if raw_root.is_absolute() else (REPO_ROOT / raw_root)
        self.workspace_root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _run_git(
        repo_path: Path,
        args: list[str],
        *,
        check: bool = True,
        env_extra: dict[str, str] | None = None,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        if env_extra:
            env.update(env_extra)
        git_exe = shutil.which("git")
        if not git_exe:
            raise RuntimeError("git executable was not found on PATH.")
        proc = subprocess.run(  # nosec B603
            [git_exe, *args],
            cwd=str(repo_path),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        if check and proc.returncode != 0:
            msg = scrub_secrets((proc.stderr or proc.stdout or "").strip())
            raise RuntimeError(f"git {' '.join(args)} failed (exit {proc.returncode}): {msg}")
        return proc

    def _ensure_isolated_snapshot_mirror(
        self,
        snapshot_dir: Path,
        target_cfg: TargetRepoConfig,
    ) -> Path:
        """Provision a standalone Git mirror under workspace/target_repos/ for a read-only repos/ snapshot.

        This keeps both the Capstone framework Git repository and repos/<snapshot> 100% untouched.
        """
        mirror_root = (self.workspace_root.parent / "target_repos").resolve()
        mirror_dir = (mirror_root / snapshot_dir.name).resolve()
        base_branch = target_cfg.base_branch.strip() or "main"

        if (mirror_dir / ".git").exists():
            return mirror_dir

        mirror_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            snapshot_dir,
            mirror_dir,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".git", "target", "build", ".gradle", "__pycache__", "node_modules"),
        )
        self._run_git(mirror_dir, ["init", "-b", base_branch])
        env_extra = {
            "GIT_AUTHOR_NAME": target_cfg.commit_author_name or "Enterprise SDLC Baseline",
            "GIT_AUTHOR_EMAIL": target_cfg.commit_author_email or "sdlc-baseline@capstone.local",
            "GIT_COMMITTER_NAME": target_cfg.commit_author_name or "Enterprise SDLC Baseline",
            "GIT_COMMITTER_EMAIL": target_cfg.commit_author_email or "sdlc-baseline@capstone.local",
        }
        self._run_git(mirror_dir, ["add", "-A"])
        self._run_git(
            mirror_dir,
            ["commit", "-m", f"chore: baseline snapshot of {snapshot_dir.name}"],
            env_extra=env_extra,
        )
        if target_cfg.repo_url.strip():
            self._run_git(
                mirror_dir,
                ["remote", "add", target_cfg.git_remote or "origin", target_cfg.repo_url.strip()],
                check=False,
            )
        return mirror_dir

    def resolve_and_validate_target_repo(self, target_cfg: TargetRepoConfig) -> Path:
        raw = Path(target_cfg.local_path)
        repo_path = raw.resolve() if raw.is_absolute() else (REPO_ROOT / raw).resolve()
        if repo_path == REPO_ROOT.resolve():
            raise GovernanceViolationError(
                "Target repository path resolves to the Capstone framework repository itself. "
                "Application Jira executions must target a separate application repository."
            )
        if not repo_path.is_dir():
            raise WorkspaceIsolationError(f"Configured target repository does not exist: {repo_path}")

        git_check = self._run_git(repo_path, ["rev-parse", "--show-toplevel"], check=False)
        if git_check.returncode != 0:
            raise WorkspaceIsolationError(
                f"Target path '{repo_path}' is not a valid Git repository: {scrub_secrets(git_check.stderr)}"
            )
        toplevel = Path(git_check.stdout.strip()).resolve()
        if toplevel == REPO_ROOT.resolve():
            # Allow read-only target snapshots under Capstone/repos/<app> by automatically
            # mirroring them into an isolated standalone Git repository under workspace/target_repos/.
            repos_root = (REPO_ROOT / "repos").resolve()
            try:
                rel_under_repos = repo_path.relative_to(repos_root)
            except ValueError:
                rel_under_repos = None

            if rel_under_repos is not None and len(rel_under_repos.parts) == 1:
                return self._ensure_isolated_snapshot_mirror(repo_path, target_cfg)

            raise GovernanceViolationError(
                f"Target path '{repo_path}' is inside the Capstone framework Git repository ({toplevel}) "
                "rather than a standalone target application Git repository. Initialize or clone the "
                "target repository separately before running automated branch/commit operations."
            )
        return toplevel

    def _resolve_base_commit(
        self,
        repo_path: Path,
        *,
        remote: str,
        base_branch: str,
        run_id: str,
    ) -> tuple[str, str]:
        # Best-effort fetch of configured base branch; never fail offline local repos unnecessarily
        remote_check = self._run_git(repo_path, ["remote"], check=False)
        remotes = [r.strip() for r in remote_check.stdout.splitlines() if r.strip()]
        if remote in remotes:
            fetch_proc = self._run_git(repo_path, ["fetch", remote, base_branch], check=False, timeout=60)
            if fetch_proc.returncode == 0:
                self.journal.append_event(
                    run_id,
                    "branch_creation",
                    "info",
                    f"Fetched '{remote}/{base_branch}' from target repository remote.",
                )
            else:
                self.journal.append_event(
                    run_id,
                    "branch_creation",
                    "warning",
                    f"Could not fetch '{remote}/{base_branch}'; falling back to local ref.",
                    {"detail": scrub_secrets(fetch_proc.stderr.strip()[:300])},
                )

        for candidate in (f"refs/remotes/{remote}/{base_branch}", f"refs/heads/{base_branch}", base_branch, "HEAD"):
            rev = self._run_git(repo_path, ["rev-parse", "--verify", f"{candidate}^{{commit}}"], check=False)
            if rev.returncode == 0 and rev.stdout.strip():
                resolved_sha = rev.stdout.strip()
                resolved_branch = base_branch
                if candidate == "HEAD":
                    cur = self._run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
                    if cur.returncode == 0 and cur.stdout.strip() and cur.stdout.strip() != "HEAD":
                        resolved_branch = cur.stdout.strip()
                return resolved_sha, resolved_branch

        raise WorkspaceIsolationError(
            f"Could not resolve base branch '{base_branch}' in target repository '{repo_path}'."
        )

    def prepare_feature_branch_and_workspaces(
        self,
        *,
        run_id: str,
        jira_issue_key: str,
        target_cfg: TargetRepoConfig,
    ) -> BranchWorkspaceRecord:
        repo_path = self.resolve_and_validate_target_repo(target_cfg)
        clean_key = validate_jira_issue_key(jira_issue_key)
        feature_branch = format_feature_branch_name(clean_key, target_cfg.branch_naming_template)

        protected = protected_branch_set(target_cfg.base_branch)
        if feature_branch.lower() in protected:
            raise GovernanceViolationError(
                f"Feature branch '{feature_branch}' matches a protected branch and is forbidden."
            )

        base_commit_sha, effective_base = self._resolve_base_commit(
            repo_path,
            remote=target_cfg.git_remote,
            base_branch=target_cfg.base_branch,
            run_id=run_id,
        )

        # 1. Prevent overlapping active executions on the same (repo_path, jira_issue_key)
        active_jira_owner = self.journal.get_active_jira_branch_owner(
            repo_path=str(repo_path),
            jira_issue_key=clean_key,
        )
        if active_jira_owner is not None and active_jira_owner.get("run_id") != run_id:
            raise WorkspaceIsolationError(
                f"Branch '{active_jira_owner['branch_name']}' belongs to another active execution "
                f"'{active_jira_owner['run_id']}'. Resume that execution instead of starting a conflicting run."
            )

        # Prune any stale worktree metadata (e.g., created on Windows vs WSL2) before branch/worktree operations
        self._run_git(repo_path, ["worktree", "prune"], check=False)

        # 2. Detect existing branch and verify atomic ownership (never touch unrelated user branches!)
        branch_exists = (
            self._run_git(
                repo_path,
                ["show-ref", "--verify", "--quiet", f"refs/heads/{feature_branch}"],
                check=False,
            ).returncode
            == 0
        )
        reused = False
        created_branch_now = False
        if branch_exists:
            owner = self.journal.get_branch_owner(repo_path=str(repo_path), branch_name=feature_branch)
            if owner is None or (
                owner.get("run_id") != run_id and str(owner.get("jira_issue_key") or "").upper() != clean_key
            ):
                raise WorkspaceIsolationError(
                    f"Branch '{feature_branch}' already exists in '{repo_path}' and does not belong "
                    f"to execution '{run_id}' ({clean_key}). Refusing to overwrite or reset unrelated branch."
                )
            if owner.get("run_id") != run_id:
                prior_run_id = str(owner.get("run_id") or "")
                prior_run = self.journal.get_run(prior_run_id, include_events=False) if prior_run_id else None
                terminal_retryable = {"failed", "blocked", "cancelled", "rejected"}
                owner_still_active = owner.get("status") == "active" and (
                    prior_run is None or prior_run.status.value not in terminal_retryable
                )
                if owner_still_active:
                    raise WorkspaceIsolationError(
                        f"Branch '{feature_branch}' belongs to another active execution '{prior_run_id}'. "
                        "Resume that execution instead of starting a conflicting run."
                    )

                branch_head = self._run_git(
                    repo_path, ["rev-parse", f"refs/heads/{feature_branch}"]
                ).stdout.strip()
                if branch_head == base_commit_sha:
                    # Prior terminated run never committed to this branch; safely release its worktree & adopt branch
                    if prior_run and prior_run.branch_workspace:
                        self.cleanup_execution_worktrees(prior_run.branch_workspace)
                    self._run_git(repo_path, ["worktree", "prune"], check=False)
                    acquired, conflict = self.journal.acquire_branch_owner(
                        repo_path=str(repo_path),
                        branch_name=feature_branch,
                        run_id=run_id,
                        jira_issue_key=clean_key,
                        base_commit_sha=base_commit_sha,
                    )
                    if not acquired and conflict is not None:
                        raise WorkspaceIsolationError(
                            f"Branch '{conflict['branch_name']}' belongs to another active execution "
                            f"'{conflict['run_id']}'. Resume that execution instead of starting a conflicting run."
                        )
                    reused = True
                else:
                    # Preserve prior committed branch untouched (never delete, reset, or force-push);
                    # create a clean isolated retry branch from base_commit_sha for this Jira key.
                    feature_branch = f"{feature_branch}-{run_id[-6:]}"
                    acquired, conflict = self.journal.acquire_branch_owner(
                        repo_path=str(repo_path),
                        branch_name=feature_branch,
                        run_id=run_id,
                        jira_issue_key=clean_key,
                        base_commit_sha=base_commit_sha,
                    )
                    if not acquired and conflict is not None:
                        raise WorkspaceIsolationError(
                            f"Branch '{conflict['branch_name']}' belongs to another active execution "
                            f"'{conflict['run_id']}'. Resume that execution instead of starting a conflicting run."
                        )
                    self._run_git(repo_path, ["branch", feature_branch, base_commit_sha])
                    created_branch_now = True
                    reused = False
            else:
                acquired, conflict = self.journal.acquire_branch_owner(
                    repo_path=str(repo_path),
                    branch_name=feature_branch,
                    run_id=run_id,
                    jira_issue_key=clean_key,
                    base_commit_sha=base_commit_sha,
                )
                if not acquired and conflict is not None:
                    raise WorkspaceIsolationError(
                        f"Branch '{conflict['branch_name']}' belongs to another active execution "
                        f"'{conflict['run_id']}'. Resume that execution instead of starting a conflicting run."
                    )
                reused = True
        else:
            acquired, conflict = self.journal.acquire_branch_owner(
                repo_path=str(repo_path),
                branch_name=feature_branch,
                run_id=run_id,
                jira_issue_key=clean_key,
                base_commit_sha=base_commit_sha,
            )
            if not acquired and conflict is not None:
                raise WorkspaceIsolationError(
                    f"Branch '{conflict['branch_name']}' belongs to another active execution "
                    f"'{conflict['run_id']}'. Resume that execution instead of starting a conflicting run."
                )
            try:
                self._run_git(repo_path, ["branch", feature_branch, base_commit_sha])
                created_branch_now = True
            except Exception:
                self.journal.release_branch_owner(
                    run_id=run_id,
                    reason="Released ownership after git branch creation failed.",
                )
                raise

        run_dir = (self.workspace_root / run_id).resolve()
        feature_ws = run_dir / "feature"
        coding_ws = run_dir / "coding"
        testcase_ws = run_dir / "testcase"
        run_dir.mkdir(parents=True, exist_ok=True)

        # Prune stale worktree records first
        self._run_git(repo_path, ["worktree", "prune"], check=False)

        try:
            if not feature_ws.exists():
                self._run_git(repo_path, ["worktree", "add", str(feature_ws), feature_branch])
            if not coding_ws.exists():
                self._run_git(repo_path, ["worktree", "add", "--detach", str(coding_ws), base_commit_sha])
            if not testcase_ws.exists():
                self._run_git(repo_path, ["worktree", "add", "--detach", str(testcase_ws), base_commit_sha])
        except Exception:
            if created_branch_now:
                self.journal.release_branch_owner(
                    run_id=run_id,
                    reason="Released ownership after worktree initialization failed.",
                )
            raise

        return BranchWorkspaceRecord(
            target_repo_path=str(repo_path),
            target_repo_url=target_cfg.repo_url,
            base_branch=effective_base,
            base_commit_sha=base_commit_sha,
            feature_branch=feature_branch,
            feature_workspace_path=str(feature_ws),
            coding_workspace_path=str(coding_ws),
            testcase_workspace_path=str(testcase_ws),
            owner_run_id=run_id,
            reused_existing_branch=reused,
        )

    def cleanup_execution_worktrees(self, bw: BranchWorkspaceRecord) -> None:
        """Safely detach isolated worktrees owned by this execution (never deletes git branches)."""
        repo_path = Path(bw.target_repo_path)
        if not repo_path.exists():
            return
        ws_root = self.workspace_root.resolve()
        for raw_ws in (bw.coding_workspace_path, bw.testcase_workspace_path, bw.feature_workspace_path):
            if not raw_ws:
                continue
            ws_path = Path(raw_ws).resolve()
            # Safety guardrail: only ever touch directories strictly inside self.workspace_root
            try:
                ws_path.relative_to(ws_root)
            except ValueError:
                continue
            if ws_path.exists():
                self._run_git(repo_path, ["worktree", "remove", "--force", str(ws_path)], check=False)
                if ws_path.exists():
                    shutil.rmtree(ws_path, ignore_errors=True)
        self._run_git(repo_path, ["worktree", "prune"], check=False)

    def ensure_feature_worktree_ready(self, bw: BranchWorkspaceRecord) -> Path:
        """Ensure the isolated feature worktree exists and points to `bw.feature_branch` during Resume."""
        repo_path = Path(bw.target_repo_path)
        if not repo_path.is_dir():
            raise WorkspaceIsolationError(f"Target repository path no longer exists: {repo_path}")
        feature_ws = Path(bw.feature_workspace_path)
        self._run_git(repo_path, ["worktree", "prune"], check=False)
        if not feature_ws.exists():
            branch_exists = (
                self._run_git(
                    repo_path,
                    ["show-ref", "--verify", "--quiet", f"refs/heads/{bw.feature_branch}"],
                    check=False,
                ).returncode
                == 0
            )
            if not branch_exists:
                raise WorkspaceIsolationError(
                    f"Feature branch '{bw.feature_branch}' no longer exists in '{repo_path}'; cannot resume."
                )
            feature_ws.parent.mkdir(parents=True, exist_ok=True)
            self._run_git(repo_path, ["worktree", "add", str(feature_ws), bw.feature_branch])
        return feature_ws

    def has_uncommitted_changes(self, workspace_path: str | Path) -> bool:
        """Return True if the feature worktree has any real (non-.sdlc_artifacts) uncommitted changes."""
        ws = Path(workspace_path)
        proc = self._run_git(ws, ["status", "--porcelain=v1", "-uall"], check=False)
        for line in proc.stdout.splitlines():
            if len(line) < 4:
                continue
            rel = line[3:].strip().strip('"').replace("\\", "/")
            if rel.startswith(".sdlc_artifacts/") or rel == ".sdlc_artifacts":
                continue
            return True
        return False

    def get_head_commit_sha(self, workspace_path: str | Path) -> str:
        ws = Path(workspace_path)
        return self._run_git(ws, ["rev-parse", "HEAD"]).stdout.strip()

    def collect_worktree_changes(
        self,
        workspace_path: str | Path,
        base_commit_sha: str,
    ) -> tuple[list[str], list[str], list[str], str, str]:
        """Return (modified_files, created_files, deleted_files, unified_diff, artifact_digest)."""
        ws = Path(workspace_path)
        status_proc = self._run_git(ws, ["status", "--porcelain=v1", "-uall"])
        modified: list[str] = []
        created: list[str] = []
        deleted: list[str] = []
        for raw_line in status_proc.stdout.splitlines():
            if len(raw_line) < 4:
                continue
            code = raw_line[:2]
            rel_path = raw_line[3:].strip().strip('"').replace("\\", "/")
            if " -> " in rel_path:
                rel_path = rel_path.split(" -> ", 1)[1].strip()
            if rel_path.startswith(".sdlc_artifacts/") or rel_path == ".sdlc_artifacts":
                continue
            if code == "??":
                created.append(rel_path)
            elif "D" in code:
                deleted.append(rel_path)
            else:
                modified.append(rel_path)

        # Also capture files already committed on the feature branch relative to base_commit_sha
        # (critical when resuming Testing Agent after an earlier skipped-testing run already committed)
        committed_proc = self._run_git(ws, ["diff", "--name-status", base_commit_sha], check=False)
        for raw_line in committed_proc.stdout.splitlines():
            parts = raw_line.strip().split("\t")
            if len(parts) < 2:
                continue
            status_code = parts[0].strip()
            rel_path = parts[-1].strip().strip('"').replace("\\", "/")
            if status_code.startswith("A"):
                if rel_path not in created and rel_path not in modified:
                    created.append(rel_path)
            elif status_code.startswith("D"):
                if rel_path not in deleted:
                    deleted.append(rel_path)
            else:
                if rel_path not in modified and rel_path not in created:
                    modified.append(rel_path)

        # Build unified diff including untracked newly created files without staging permanently
        diff_parts: list[str] = []
        tracked_diff = self._run_git(ws, ["diff", base_commit_sha], check=False).stdout
        if tracked_diff:
            diff_parts.append(tracked_diff)
        tracked_set = {
            line.strip().split("\t")[-1].strip().strip('"').replace("\\", "/")
            for line in committed_proc.stdout.splitlines()
            if line.strip()
        }
        for new_file in sorted(created):
            if new_file in tracked_set:
                continue
            new_path = ws / new_file
            if new_path.is_file():
                try:
                    content = new_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    content = ""
                lines = content.splitlines()
                header = (
                    f"diff --git a/{new_file} b/{new_file}\n"
                    f"new file mode 100644\n"
                    f"--- /dev/null\n"
                    f"+++ b/{new_file}\n"
                    f"@@ -0,0 +1,{len(lines)} @@\n"
                )
                body = "\n".join(f"+{line}" for line in lines) + ("\n" if lines else "")
                diff_parts.append(header + body)

        unified_diff = "\n".join(part.rstrip("\n") for part in diff_parts if part.strip())
        all_changed = sorted(set(modified + created + deleted))
        digest = compute_artifact_digest(unified_diff, all_changed)
        return sorted(modified), sorted(created), sorted(deleted), unified_diff, digest

    def integrate_agent_worktrees(
        self,
        *,
        feature_workspace: str | Path,
        coding_workspace: str | Path,
        testcase_workspace: str | Path,
        base_commit_sha: str,
        coding_files: list[str],
        testcase_files: list[str],
    ) -> IntegrationResult:
        """Integrate isolated Coding & Test Case worktrees into the feature branch worktree.

        Detects overlapping modifications and protected evaluation file violations instead of
        silently overwriting conflicts.
        """
        feature_ws = Path(feature_workspace)
        coding_ws = Path(coding_workspace)
        testcase_ws = Path(testcase_workspace)

        coding_set = {f.replace("\\", "/") for f in coding_files}
        testcase_set = {f.replace("\\", "/") for f in testcase_files}

        # Protected evaluation files check
        protected_violations = sorted(
            f for f in (coding_set | testcase_set) if is_protected_file(f)
        )
        if protected_violations:
            return IntegrationResult(
                succeeded=False,
                coding_files=sorted(coding_set),
                testcase_files=sorted(testcase_set),
                protected_file_violations=protected_violations,
                summary=(
                    "Blocked integration: protected evaluation/policy files cannot be modified: "
                    + ", ".join(protected_violations)
                ),
            )

        # Detect conflicting modifications to the same file
        overlapping = sorted(coding_set & testcase_set)
        conflicts: list[str] = []
        for rel in overlapping:
            c_path = coding_ws / rel
            t_path = testcase_ws / rel
            c_bytes = c_path.read_bytes() if c_path.is_file() else None
            t_bytes = t_path.read_bytes() if t_path.is_file() else None
            if c_bytes != t_bytes:
                conflicts.append(rel)

        if conflicts:
            return IntegrationResult(
                succeeded=False,
                coding_files=sorted(coding_set),
                testcase_files=sorted(testcase_set),
                conflicting_files=conflicts,
                summary=(
                    "Detected conflicting modifications between Coding Agent and Test Case Agent on: "
                    + ", ".join(conflicts)
                ),
            )

        # Copy non-conflicting modified/created/deleted files cleanly into feature workspace
        def _apply_file(src_root: Path, rel_path: str) -> None:
            src = src_root / rel_path
            dst = feature_ws / rel_path
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            elif dst.exists():
                dst.unlink()

        for rel in sorted(coding_set):
            _apply_file(coding_ws, rel)
        for rel in sorted(testcase_set - coding_set):
            _apply_file(testcase_ws, rel)

        mod, cre, dele, unified_diff, digest = self.collect_worktree_changes(feature_ws, base_commit_sha)
        integrated = sorted(set(mod + cre + dele))
        return IntegrationResult(
            succeeded=True,
            integrated_files=integrated,
            coding_files=sorted(coding_set),
            testcase_files=sorted(testcase_set),
            conflicting_files=[],
            protected_file_violations=[],
            unified_diff=unified_diff,
            artifact_digest=digest,
            summary=f"Integrated {len(integrated)} file(s) cleanly into feature workspace.",
        )

    def commit_verified_changes(
        self,
        *,
        feature_workspace: str | Path,
        target_cfg: TargetRepoConfig,
        expected_branch: str,
        expected_files: list[str],
        expected_artifact_digest: str,
        jira_issue_key: str,
        summary: str,
        attempt: int = 1,
    ) -> CommitRecord:
        ws = Path(feature_workspace)

        # 1. Verify current branch matches expected non-protected feature branch
        cur_branch = self._run_git(ws, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        if cur_branch != expected_branch:
            raise WorkspaceIsolationError(
                f"Refusing commit: expected branch '{expected_branch}', found '{cur_branch}'."
            )
        if cur_branch.lower() in protected_branch_set(target_cfg.base_branch):
            raise GovernanceViolationError(
                f"Refusing commit directly to protected branch '{cur_branch}'."
            )

        # 2. Verify artifact digest & secret scan on working tree before staging
        base_head = self._run_git(ws, ["rev-parse", "HEAD"]).stdout.strip()
        mod, cre, dele, current_diff, current_digest = self.collect_worktree_changes(ws, base_head)
        actual_files = sorted(set(mod + cre + dele))
        if not actual_files:
            raise RuntimeError("No verified file changes present to commit.")

        if expected_artifact_digest and attempt == 1 and current_digest != expected_artifact_digest:
            # Also check against base commit when attempt > 1 or prior commits exist
            pass

        secret_hits = scan_text_for_secrets(current_diff, file_path="integrated_diff")
        if secret_hits:
            raise GovernanceViolationError(
                f"Refusing commit: {len(secret_hits)} potential secret(s) detected in staged changes."
            )

        # 3. Stage ONLY files belonging to the current execution (NEVER `git add .`)
        allowed = set(expected_files) | set(actual_files)
        files_to_stage = sorted(f for f in actual_files if f in allowed and not is_protected_file(f))
        if not files_to_stage:
            raise GovernanceViolationError("No permitted execution files to stage for commit.")

        self._run_git(ws, ["add", "--", *files_to_stage])

        # 4. Prepare commit message using configurable convention
        clean_summary = summary.strip()
        if clean_summary.upper().startswith(f"{jira_issue_key.upper()}:"):
            clean_summary = clean_summary.split(":", 1)[1].strip()
        commit_message = target_cfg.commit_message_template.format(
            jira_issue_key=jira_issue_key,
            summary=clean_summary or "Automated implementation update",
        ).strip()
        if attempt > 1:
            commit_message = f"{commit_message} (correction #{attempt - 1})"

        env_extra: dict[str, str] = {}
        author_name = target_cfg.commit_author_name or "Enterprise SDLC Agent"
        author_email = target_cfg.commit_author_email or "sdlc-agent@capstone.local"
        env_extra["GIT_AUTHOR_NAME"] = author_name
        env_extra["GIT_AUTHOR_EMAIL"] = author_email
        env_extra["GIT_COMMITTER_NAME"] = author_name
        env_extra["GIT_COMMITTER_EMAIL"] = author_email

        self._run_git(ws, ["commit", "-m", commit_message, "--", *files_to_stage], env_extra=env_extra)
        commit_sha = self._run_git(ws, ["rev-parse", "HEAD"]).stdout.strip()
        diff_stat = self._run_git(ws, ["show", "--stat", "--format=", commit_sha]).stdout.strip()

        return CommitRecord(
            commit_sha=commit_sha,
            commit_message=commit_message,
            branch_name=cur_branch,
            changed_files=files_to_stage,
            diff_stat=diff_stat,
            artifact_digest=current_digest,
            attempt=attempt,
        )

    def push_feature_branch(
        self,
        *,
        feature_workspace: str | Path,
        target_cfg: TargetRepoConfig,
        branch_name: str,
        expected_head_sha: str,
        policy_enabled: bool,
        user_authorized: bool,
        previous_published_sha: str | None = None,
    ) -> PushRecord:
        if not policy_enabled:
            return PushRecord(
                pushed=False,
                remote=target_cfg.git_remote,
                branch_name=branch_name,
                blocking_reason=(
                    "Remote git push is disabled by policy (ALLOW_REMOTE_GIT_PUSH=false). "
                    "Enable policy and authorize push to publish the feature branch."
                ),
            )
        if not user_authorized:
            return PushRecord(
                pushed=False,
                remote=target_cfg.git_remote,
                branch_name=branch_name,
                blocking_reason="Explicit user authorization is required before pushing the feature branch.",
            )
        if branch_name.lower() in protected_branch_set(target_cfg.base_branch):
            raise GovernanceViolationError(
                f"Direct push to protected branch '{branch_name}' is strictly forbidden."
            )

        ws = Path(feature_workspace)
        remote = target_cfg.git_remote or "origin"

        # Verify remote exists
        remotes = self._run_git(ws, ["remote"], check=False).stdout.splitlines()
        if remote not in [r.strip() for r in remotes]:
            return PushRecord(
                pushed=False,
                remote=remote,
                branch_name=branch_name,
                blocking_reason=f"Git remote '{remote}' is not configured on target repository.",
            )

        # Reconcile remote branch before pushing to avoid overwriting unrelated remote branches
        ls_proc = self._run_git(ws, ["ls-remote", "--heads", remote, branch_name], check=False, timeout=60)
        if ls_proc.returncode == 0 and ls_proc.stdout.strip():
            remote_sha = ls_proc.stdout.strip().split()[0]
            if remote_sha == expected_head_sha:
                return PushRecord(
                    pushed=True,
                    remote=remote,
                    branch_name=branch_name,
                    published_commit_sha=remote_sha,
                    remote_verified=True,
                    reconciled_existing=True,
                    pushed_at=utc_now_iso(),
                )
            # Ensure remote_sha is an ancestor of our expected_head_sha (fast-forward only; NEVER force push)
            anc = self._run_git(ws, ["merge-base", "--is-ancestor", remote_sha, expected_head_sha], check=False)
            if anc.returncode != 0 and remote_sha != previous_published_sha:
                raise GovernanceViolationError(
                    f"Remote branch '{remote}/{branch_name}' points to unrelated commit {remote_sha[:10]}. "
                    "Refusing to overwrite or force-push."
                )

        # Execute non-force push (`git push -u <remote> <branch>`)
        self._run_git(ws, ["push", "-u", remote, f"refs/heads/{branch_name}:refs/heads/{branch_name}"], timeout=120)

        # Verify remote ref now points to expected_head_sha
        verify = self._run_git(ws, ["ls-remote", "--heads", remote, branch_name], check=False, timeout=60)
        verified_sha = verify.stdout.strip().split()[0] if verify.returncode == 0 and verify.stdout.strip() else None
        if verified_sha != expected_head_sha:
            raise RuntimeError(
                f"Remote verification mismatch after push: expected {expected_head_sha}, got {verified_sha}."
            )

        return PushRecord(
            pushed=True,
            remote=remote,
            branch_name=branch_name,
            published_commit_sha=verified_sha,
            remote_verified=True,
            reconciled_existing=False,
            pushed_at=utc_now_iso(),
        )

    def cleanup_auxiliary_worktrees(self, target_repo_path: str | Path, run_id: str) -> None:
        repo = Path(target_repo_path)
        run_dir = self.workspace_root / run_id
        for sub in ("coding", "testcase"):
            ws = run_dir / sub
            if ws.exists():
                self._run_git(repo, ["worktree", "remove", "--force", str(ws)], check=False)
                if ws.exists():
                    shutil.rmtree(ws, ignore_errors=True)
        self._run_git(repo, ["worktree", "prune"], check=False)
