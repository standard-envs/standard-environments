"""infra/main-vm/last-release.sh and infra/beast/release.sh, the Deploy
workflow's lookups and beast's half of a release."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
LAST_RELEASE = ROOT / "infra" / "main-vm" / "last-release.sh"
BEAST_RELEASE = ROOT / "infra" / "beast" / "release.sh"

OLD, NEW, FAILED = "1" * 40, "2" * 40, "3" * 40

# `gh api` over GitHub's Deployments shapes: a list newest first, one status each,
# and the payload deploy.yml recorded. `--paginate`, `task=` and `--jq` are applied by
# jq; a raw `contents` read answers the file at `ref`.
FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
url="" jq_filter="."
while (($#)); do
  case "$1" in
    api|--paginate) ;;
    --jq) jq_filter="$2"; shift ;;
    -H) shift ;;
    *) url="$1" ;;
  esac
  shift
done
path="${url%%\\?*}"
if [[ "$path" == */contents/* ]]; then
  cat "$FAKE_API/contents_${url##*ref=}.py"
  exit 0
fi
file="$FAKE_API/$(printf '%s' "$path" | tr '/' '_').json"
[[ -f "$file" ]] || { echo "gh: HTTP 404 $path" >&2; exit 1; }
task=""
[[ "$url" == *task=* ]] && task="${url##*task=}" && task="${task%%&*}"
only='if $task == "" then . else map(select(.task == $task)) end'
jq --arg task "$task" "$only" "$file" | jq -r "$jq_filter"
"""


def _api(tmp_path: Path, path: str, body: object) -> None:
    (tmp_path / "api" / f"{path.replace('/', '_')}.json").write_text(json.dumps(body))


@pytest.fixture
def github(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "api").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    repo = "repos/davidbzyk/general-environments"
    release = "main-vm-release"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            # Actions' own Deployment for the build job of the failed release.
            {"id": 4, "sha": FAILED, "task": "deploy"},
            {"id": 3, "sha": FAILED, "task": release},
            {"id": 2, "sha": NEW, "task": release},
            {"id": 1, "sha": OLD, "task": release},
        ],
    )
    for number, state in (
        (4, "success"),
        (3, "failure"),
        (2, "success"),
        (1, "success"),
    ):
        _api(tmp_path, f"{repo}/deployments/{number}/statuses", [{"state": state}])
    _api(tmp_path, f"{repo}/deployments/4", {"id": 4, "payload": {}})
    for number, sha in ((2, NEW), (1, OLD)):
        payload = {"commit": sha, "alembic_head": f"head-{number}"}
        _api(
            tmp_path, f"{repo}/deployments/{number}", {"id": number, "payload": payload}
        )
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_API": str(tmp_path / "api"),
        "GITHUB_REPOSITORY": "davidbzyk/general-environments",
    }


def _last(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(LAST_RELEASE), *args], env=env, capture_output=True, text=True
    )


def test_the_last_release_skips_a_failed_deployment(github: dict[str, str]) -> None:
    done = _last(github, "sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == NEW


def test_a_rollback_target_reads_that_commits_recorded_payload(
    github: dict[str, str],
) -> None:
    done = _last(github, "payload", OLD)

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"commit": OLD, "alembic_head": "head-1"}


def test_a_commit_never_released_successfully_is_refused(
    github: dict[str, str],
) -> None:
    done = _last(github, "payload", FAILED)

    assert done.returncode == 1
    assert "no successful production release" in done.stderr


def test_a_github_api_error_is_not_read_as_no_release(
    github: dict[str, str], tmp_path: Path
) -> None:
    (
        tmp_path / "api" / "repos_davidbzyk_general-environments_deployments.json"
    ).unlink()

    done = _last(github, "sha")

    assert done.returncode != 0
    assert done.stdout == ""


def test_the_database_head_is_the_last_applied_migrations(
    github: dict[str, str], tmp_path: Path
) -> None:
    """Review of layer 3: a rollback is judged against the database, which a
    migration can move while the release after it fails."""
    applied, failed = "a" * 40, "b" * 40
    repo = "repos/davidbzyk/general-environments"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {"id": 21, "sha": failed, "task": "deploy"},
            {"id": 20, "sha": applied, "task": "deploy"},
        ],
    )
    _api(tmp_path, f"{repo}/deployments/21/statuses", [{"state": "failure"}])
    _api(tmp_path, f"{repo}/deployments/20/statuses", [{"state": "success"}])
    for sha, head in ((applied, "h2"), (failed, "h3")):
        (tmp_path / "api" / f"contents_{sha}.py").write_text(
            f'"""The schema revision this code expects."""\n\nALEMBIC_HEAD = "{head}"\n'
        )

    done = _last(github, "schema")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "h2"


def test_with_nothing_on_record_the_last_sha_is_empty(
    github: dict[str, str], tmp_path: Path
) -> None:
    _api(tmp_path, "repos/davidbzyk/general-environments/deployments", [])

    done = _last(github, "sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout == ""


FAKE_TOOL = """#!/usr/bin/env bash
echo "$(basename "$0") $* @ $PWD" >>"$FAKE_LOG"
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def beast(tmp_path: Path) -> dict[str, object]:
    """Beast's dev checkout with an origin, as release.sh finds it."""
    origin = tmp_path / "origin"
    _git(tmp_path, "init", "-q", "-b", "main", str(origin))
    _git(origin, "config", "user.email", "t@example.com")
    _git(origin, "config", "user.name", "t")
    commits = []
    for name in ("first", "second"):
        (origin / "file").write_text(name)
        _git(origin, "add", "-A")
        _git(origin, "commit", "-q", "-m", name)
        commits.append(_git(origin, "rev-parse", "HEAD"))
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", str(origin), str(checkout))
    (checkout / ".env").write_text("GE_API_DATABASE_URL=x\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("uv", "systemctl"):
        (bin_dir / tool).write_text(FAKE_TOOL)
        (bin_dir / tool).chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_LOG": str(tmp_path / "tools.log"),
        "GE_CHECKOUT": str(checkout),
        "GE_RELEASE_WORKTREE": str(tmp_path / "ge-release"),
    }
    return {"env": env, "commits": commits, "root": tmp_path}


def _release(beast: dict[str, object], commit: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(BEAST_RELEASE), commit],
        env=beast["env"],  # type: ignore[arg-type]
        capture_output=True,
        text=True,
    )


def test_the_first_release_makes_the_worktree_then_syncs_and_restarts(
    beast: dict[str, object],
) -> None:
    root: Path = beast["root"]  # type: ignore[assignment]
    first = beast["commits"][0]  # type: ignore[index]

    done = _release(beast, first)

    assert done.returncode == 0, done.stderr
    worktree = root / "ge-release"
    assert _git(worktree, "rev-parse", "HEAD") == first
    assert (worktree / ".env").resolve() == (root / "checkout" / ".env").resolve()
    calls = (root / "tools.log").read_text().splitlines()
    assert calls[0] == f"uv sync --frozen --quiet @ {worktree}"
    assert calls[1].startswith("systemctl --user restart ge-dataset-orchestrator @ ")
    assert len(calls) == 2


def test_a_later_release_moves_the_worktree_and_leaves_the_dev_checkout(
    beast: dict[str, object],
) -> None:
    root: Path = beast["root"]  # type: ignore[assignment]
    first, second = beast["commits"]  # type: ignore[misc]
    checkout_head = _git(root / "checkout", "rev-parse", "HEAD")

    assert _release(beast, first).returncode == 0
    done = _release(beast, second)

    assert done.returncode == 0, done.stderr
    assert _git(root / "ge-release", "rev-parse", "HEAD") == second
    assert _git(root / "checkout", "rev-parse", "HEAD") == checkout_head


def test_anything_but_a_full_sha_is_refused_before_git_runs(
    beast: dict[str, object],
) -> None:
    root: Path = beast["root"]  # type: ignore[assignment]

    done = _release(beast, "main")

    assert done.returncode == 2
    assert not (root / "ge-release").exists()
