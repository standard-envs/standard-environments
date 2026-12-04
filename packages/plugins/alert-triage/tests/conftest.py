"""The graph project's folder is on the path, as the runner puts it, so its library imports as it does there."""

import subprocess
import sys
from pathlib import Path

import pytest
from at_support import GRAPH

if str(GRAPH) not in sys.path:
    sys.path.insert(0, str(GRAPH))


# Review (headless, 2026-12-03), not changed: `test_eval_world_sources.py` runs the real `pinned` and `copy_pins`
# through `build` and `world_layout`. These suites test other behavior on case commits whose pinned objects, from a
# private repository, this one does not hold.
@pytest.fixture
def no_pin_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The world reads no git source from a case's uv.lock, whose pinned commits this repository does not hold;
    `test_eval_world_sources.py` copies them for real."""
    from at_support import world_module

    monkeypatch.setattr(world_module("world"), "pinned", lambda *_: {})


@pytest.fixture(scope="session")
def github_schema() -> None:
    """GitHub's GraphQL schema, built once a run before the first test that sends the `gh` fake a document."""
    from at_support import world_module

    world_module("fake_github_gh").schema()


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


@pytest.fixture
def signed_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A HOME holding the git identity `before` writes from the card's GitHub sign-in."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n    name = Octo Cat\n    email = 42+octo@users.noreply.github.com\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    return home
