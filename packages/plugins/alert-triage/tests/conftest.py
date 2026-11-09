"""The graph project's folder is on the path, as the runner puts it, so its library imports as it does there."""

import subprocess
import sys
from pathlib import Path

import pytest
from at_support import GRAPH

if str(GRAPH) not in sys.path:
    sys.path.insert(0, str(GRAPH))


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    """A folder for one run's files."""
    path = tmp_path / "run"
    path.mkdir()
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A clone with an origin/main, as the role's clone has."""
    from alert_triage.execute.worktree import git

    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    (origin / "a.txt").write_text("one\n")
    git(origin, "add", "-A")
    git(origin, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    subprocess.run(["git", "clone", "-q", str(origin), str(tmp_path / "clone")], check=True)
    return tmp_path / "clone"
