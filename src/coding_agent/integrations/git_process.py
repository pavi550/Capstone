import os
import shutil
import subprocess  # nosec B404
from pathlib import Path


def run_git_query(
    repo_path: Path,
    *args: str,
    timeout: float,
    text: bool = False,
    input_text: str | None = None,
) -> subprocess.CompletedProcess | None:
    """Run a local Git query with caller-selected commands and bounded runtime."""
    executable = "git.exe" if os.name == "nt" else "git"
    git = next(
        (
            candidate
            for directory in os.get_exec_path()
            if Path(directory).is_absolute()
            if (candidate := shutil.which(str(Path(directory) / executable)))
        ),
        None,
    )
    if git is None:
        return None
    try:
        # Callers supply fixed commands and put pathspecs after -- or on stdin.
        return subprocess.run(  # nosec B603
            [git, "-C", str(repo_path), *args],
            check=False,
            capture_output=True,
            text=text,
            input=input_text,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
