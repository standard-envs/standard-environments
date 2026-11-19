"""Constants and helpers the tests import by name. They live outside conftest.py: a test that
imports `conftest` gets whichever folder's conftest pytest loaded last, which in a gate chunk
shared with services/api/tests is that folder's (2026-11-19)."""

import os
import subprocess
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / "src"))
SAME_LINES = Path(__file__).parent / "fixtures" / "x599-same-lines"
RUNNER = "packages/ge-core/src/ge_core/adapters/aws_batch_runner.py"
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}  # fmt: skip


def git(repo: Path, *args: str) -> str:
    """Run git with no user config and a fixed identity; returns stdout."""
    done = subprocess.run(["git", "-C", str(repo), *args], env=GIT_ENV, check=True,
                          capture_output=True, text=True)  # fmt: skip
    return done.stdout.strip()
