"""`packages/plugins/code-review/run-review.sh` on a card that is Off, with no key to ask
for one, and with a sign-in pick whose install and login copies must not leak."""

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


FAKE_ROW = """
[fake]
argv = ["python3", "-c", "print('reviewed nothing')"]
stdin = "closed"
metadata = "codex_rollout"
make_dirs = ["{home}/.codex"]

[fake.env]
HOME = "{home}"
CODEX_HOME = "{home}/.codex"

[fake.skills]
copy_to = "{home}/.agents/skills"

[fake.permissions]
sandbox = "workspace-write"
writable_roots = ["{workdir}"]
network = false
"""


def test_the_install_sees_no_token_and_no_agents_login_outlives_the_run(tmp_path: Path) -> None:
    """The row's install runs outside the checkout without the job's tokens, and each agent's
    copy of the sign-in is gone when the script ends, so `keep-run` uploads none."""
    env = _pull_request(tmp_path)
    order, seen = tmp_path / "order", tmp_path / "seen"
    (order / "home" / ".codex").mkdir(parents=True)
    (order / "home" / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"a": "t" * 40}}))
    (order / "run.env").write_text("")
    install = f'pwd > "{seen}.cwd"; env | cut -d= -f1 > "{seen}.names"'
    facts = {"status": "ok", "runner": "fake", "credential": "sign_in", "model": "m",
             "effort": "high", "install": install}  # fmt: skip
    (order / "order.json").write_text(json.dumps(facts) + "\n")
    registry = tmp_path / "runners.toml"
    registry.write_text(FAKE_ROW)
    env |= {"CR_ORDER": str(order), "CR_REGISTRY": str(registry), "GITHUB_TOKEN": "g" * 40,
            "SE_API_KEY": "s" * 40}  # fmt: skip

    done = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    runs = tmp_path / "temp" / "code-review" / "runs"
    names = Path(f"{seen}.names").read_text().split()
    assert "GITHUB_TOKEN" not in names and "SE_API_KEY" not in names and "PATH" in names
    assert Path(f"{seen}.cwd").read_text().strip() != str(tmp_path / "repo")
    # The fake agent leaves no session record, so the review fails; its run folder is still kept.
    assert done.returncode != 0 and list(runs.glob("*/review.json")), done.stderr
    assert not list(runs.rglob("auth.json")) and not list(runs.rglob("home"))
