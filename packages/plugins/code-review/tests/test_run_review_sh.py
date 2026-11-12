"""`run-review.sh` on a card that is Off, and with no key to ask for one."""

import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "run-review.sh"


def _git(repo: Path, *args: str) -> str:
    """Run git in `repo` as a fixed author and return what it printed."""
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    done = subprocess.run(
        ["git", *who, *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _pull_request(tmp_path: Path) -> dict[str, str]:
    """A two-commit repository and the variables the action passes for its pull request."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    _git(repo, "commit", "-q", "-am", "head")
    # `python3` is this interpreter, whatever the machine's own `python3` is.
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    return {
        "PATH": path, "HOME": str(tmp_path), "GITHUB_WORKSPACE": str(repo),
        "RUNNER_TEMP": str(tmp_path / "temp"), "CR_BASE": base,
        "CR_HEAD": _git(repo, "rev-parse", "HEAD"), "CR_REPO": "o/r", "CR_PR": "7",
        "CR_DRY_RUN": str(tmp_path / "posted"),
    }  # fmt: skip


def test_a_card_set_to_off_ends_the_job_green_and_starts_no_reviewer(tmp_path: Path) -> None:
    """Off posts nothing: no install, no agent run and no payload, with exit 0."""
    env = _pull_request(tmp_path)
    order = tmp_path / "order"
    order.mkdir()
    (order / "order.json").write_text(json.dumps({"status": "off"}) + "\n")

    done = subprocess.run(
        ["bash", str(SCRIPT)], env={**env, "CR_ORDER": str(order)}, capture_output=True, text=True
    )

    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "temp" / "code-review" / "runs").exists()
    assert not (tmp_path / "posted").exists()
    assert not (tmp_path / "repo" / ".code-review-out").exists()


def test_a_job_with_no_se_key_fails_and_says_which_secret_to_set(tmp_path: Path) -> None:
    """Without the key the card cannot be read, so no review runs on a guess."""
    done = subprocess.run(
        ["bash", str(SCRIPT)], env=_pull_request(tmp_path), capture_output=True, text=True
    )

    assert done.returncode != 0
    assert "set the SE_API_KEY secret" in done.stderr
    assert not (tmp_path / "temp" / "code-review" / "runs").exists()
