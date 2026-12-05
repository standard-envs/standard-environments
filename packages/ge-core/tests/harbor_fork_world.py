"""A fake upstream Harbor with two release tags, a fork carrying a patch stack and a
working clone of the fork, shared by the `harbor_update` and `harbor_branches` tests."""

from __future__ import annotations

import importlib
import importlib.util
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
SCRIPT = SCRIPTS / "harbor_update.py"
#: Two entries in the shape upstream Harbor's CHANGELOG.md writes them.
CHANGELOG_BASE = "# Changelog\n\n## Read only Legacy archive\n\nOld entries.\n"
CHANGELOG_NEXT = (
    "# Changelog\n\n"
    "## Unreleased\n\n"
    "- **Breaking (separate verifiers):** Verifier-specific images now take "
    "precedence over inherited agent images.\n\n"
    "## Unreleased — RewardKit pass-style aggregations require full marks\n\n"
    "**Breaking.** `all-pass`, `any-pass`, and `required-pass` count a score as\n"
    "passing only when it is at least `1.0`.\n\n"
    "## Unreleased — Qwen Code subagent trajectories included in trials\n\n"
    "Subagent trajectories are saved.\n\n"
    "## Read only Legacy archive\n\nOld entries.\n"
)


def _load():
    """Import the script as a module, with `scripts/` importable for its sibling."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("harbor_update", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_branches():
    """Import `scripts/harbor_branches.py`, the branch and base rules of the script."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module("harbor_branches")


def _git(repo: Path, *args: str) -> str:
    """Run git in `repo` and return its trimmed stdout."""
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _init(repo: Path, *, bare: bool = False) -> Path:
    """Create a repository whose commits need no global identity or signing key."""
    repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--quiet", "-b", "main", *(["--bare"] if bare else []), "."],
        cwd=repo,
        check=True,
    )
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


_COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _commit(repo: Path, message: str, **files: str) -> str:
    """Write `files` (underscores in a name become dots), commit, return the sha."""
    for name, text in files.items():
        (repo / name.replace("__", ".")).write_text(text)
    _git(repo, "add", "-A")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--quiet", "-m", message],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **_COMMIT_ENV},
    )
    return _git(repo, "rev-parse", "HEAD")


def _patch(subject: str, slug: str) -> str:
    """A patch commit message carrying the three trailers the stack requires."""
    return (
        f"{subject}\n\nPatch: {slug}\nWhy: we need {slug}\n"
        f"Proof: tests/test_{slug}.py\n"
    )


@dataclass(frozen=True)
class World:
    """The three repositories a run touches, plus the tag commits upstream holds."""

    upstream: Path
    origin: Path
    clone: Path
    v100: str
    v110: str


def build_world(tmp_path: Path) -> World:
    """Upstream at v1.0.0 and v1.1.0; the fork's `patched/v1.0.0` holds four commits
    in three patches: one clean, one that conflicts, one upstream later absorbed."""
    upstream = _init(tmp_path / "upstream")
    v100 = _commit(
        upstream,
        "base",
        a__txt="one\ntwo\nthree\n",
        b__txt="b\n",
        CHANGELOG__md=CHANGELOG_BASE,
    )
    _git(upstream, "tag", "v1.0.0")
    v110 = _commit(
        upstream,
        "upstream moves",
        a__txt="one\nTWO upstream\nthree\n",
        b__txt="b\nabsorbed\n",
        CHANGELOG__md=CHANGELOG_NEXT,
    )
    _git(upstream, "tag", "v1.1.0")

    origin = _init(tmp_path / "origin.git", bare=True)
    clone = _init(tmp_path / "harbor-patches")
    _git(clone, "remote", "add", "origin", str(origin))
    _git(clone, "fetch", "--quiet", str(upstream), "tag", "v1.0.0")
    _git(clone, "switch", "--quiet", "-c", "patched/v1.0.0", "v1.0.0")
    _commit(clone, _patch("add c", "alpha"), c__txt="c\n")
    _commit(clone, _patch("patch a", "beta"), a__txt="one\ntwo patched\nthree\n")
    _commit(clone, _patch("extend b", "gamma"), b__txt="b\nabsorbed\n")
    _commit(clone, _patch("more c", "alpha"), c__txt="c\nmore\n")
    _git(clone, "push", "--quiet", "origin", "patched/v1.0.0", "v1.0.0")
    _git(clone, "switch", "--quiet", "--detach")
    return World(upstream, origin, clone, v100, v110)
