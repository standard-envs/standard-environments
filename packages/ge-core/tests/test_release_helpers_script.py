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
# jq; a raw `contents` read answers the file at `ref`. A write (`--input`, `-f`) is
# appended to `posts` as {path, body} and answered with a created Deployment's `id`.
FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
echo "$*" >>"$FAKE_API/calls"
url="" jq_filter="." input="" fields=()
while (($#)); do
  case "$1" in
    api|--paginate) ;;
    --jq) jq_filter="$2"; shift ;;
    -H) shift ;;
    --input) input="$2"; shift ;;
    -f) fields+=("$2"); shift ;;
    *) url="$1" ;;
  esac
  shift
done
path="${url%%\\?*}"
if [[ -n "$input" || ${#fields[@]} -gt 0 ]]; then
  body='{}'
  [[ -n "$input" ]] && body="$(cat "$input")"
  for field in "${fields[@]+"${fields[@]}"}"; do
    body="$(jq -c --arg k "${field%%=*}" --arg v "${field#*=}" '. + {($k): $v}' \\
      <<<"$body")"
  done
  jq -cn --arg path "$path" --argjson body "$body" '{path: $path, body: $body}' \\
    >>"$FAKE_API/posts"
  jq -n '{id: 90, sha: "created", task: "created"}' | jq -r "$jq_filter"
  exit 0
fi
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


def _migrations(tmp_path: Path, runs: list[tuple[int, str, str, str]]) -> None:
    """The migrate job's Deployments, newest first: (id, sha, state, head at sha)."""
    repo = "repos/davidbzyk/general-environments"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [{"id": id_, "sha": sha, "task": "deploy"} for id_, sha, _, _ in runs],
    )
    for id_, sha, state, head in runs:
        _api(tmp_path, f"{repo}/deployments/{id_}/statuses", [{"state": state}])
        (tmp_path / "api" / f"contents_{sha}.py").write_text(
            f'"""The schema revision this code expects."""\n\nALEMBIC_HEAD = "{head}"\n'
        )


def test_the_database_head_is_the_last_applied_migrations(
    github: dict[str, str], tmp_path: Path
) -> None:
    """Review of layer 3: a rollback is judged against the database, which a
    migration can move while the release after it fails."""
    _migrations(
        tmp_path, [(21, "a" * 40, "success", "h2"), (20, "b" * 40, "success", "h1")]
    )

    done = _last(github, "schema")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "h2"


def test_after_a_failed_migration_run_the_database_head_is_unknown(
    github: dict[str, str], tmp_path: Path
) -> None:
    """PR 527 review: migrate.py can commit the upgrade and the job still fail in the
    report that follows, so the last success no longer names the database head."""
    _migrations(
        tmp_path, [(21, "b" * 40, "failure", "h3"), (20, "a" * 40, "success", "h2")]
    )

    done = _last(github, "schema")

    assert done.returncode == 1
    assert done.stdout == ""
    assert "did not succeed" in done.stderr
    assert "approved-database-migrations.md" in done.stderr


def test_with_nothing_on_record_the_last_sha_is_empty(
    github: dict[str, str], tmp_path: Path
) -> None:
    _api(tmp_path, "repos/davidbzyk/general-environments/deployments", [])

    done = _last(github, "sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout == ""


PAUSE = ROOT / "infra" / "main-vm" / "release-pause.sh"
REPO_API = "repos/davidbzyk/general-environments"


def _markers(tmp_path: Path, markers: list[tuple[int, str, list[str]]]) -> None:
    """`main-vm-pause` Deployments, newest first, ahead of the fixture's releases:
    (id, failed commit, statuses newest first), as release-pause.sh writes them."""
    listed = tmp_path / "api" / f"{REPO_API.replace('/', '_')}_deployments.json"
    releases = json.loads(listed.read_text())
    ahead = [
        {"id": id_, "sha": sha, "task": "main-vm-pause"} for id_, sha, _ in markers
    ]
    listed.write_text(json.dumps(ahead + releases))
    for id_, _, states in markers:
        _api(
            tmp_path,
            f"{REPO_API}/deployments/{id_}/statuses",
            [{"state": state} for state in states],
        )


def _pause(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(PAUSE), *args], env=env, capture_output=True, text=True
    )


def _posts(tmp_path: Path) -> list[dict[str, object]]:
    posts = tmp_path / "api" / "posts"
    if not posts.exists():
        return []
    return [json.loads(line) for line in posts.read_text().splitlines()]


def test_with_no_pause_marker_the_chain_is_not_paused(
    github: dict[str, str],
) -> None:
    done = _pause(github, "state")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "paused=false"


def test_a_failed_release_marker_pauses_the_chain(
    github: dict[str, str], tmp_path: Path
) -> None:
    _markers(tmp_path, [(6, FAILED, ["failure"])])

    done = _pause(github, "state")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "paused=true"


def test_a_cleared_marker_no_longer_pauses(
    github: dict[str, str], tmp_path: Path
) -> None:
    _markers(tmp_path, [(6, FAILED, ["inactive", "failure"])])

    done = _pause(github, "state")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "paused=false"


def test_a_marker_without_a_status_yet_still_pauses(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A pause whose status write failed after the Deployment opened still holds."""
    _markers(tmp_path, [(6, FAILED, [])])

    done = _pause(github, "state")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "paused=true"


def test_a_successful_rollback_after_the_failure_keeps_the_pause(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A rollback records success on a newer release; only the owner's clear ends the
    pause, or the next merge would re-release the commit that failed."""
    _markers(tmp_path, [(6, FAILED, ["failure"])])
    listed = tmp_path / "api" / f"{REPO_API.replace('/', '_')}_deployments.json"
    rollback = {"id": 7, "sha": OLD, "task": "main-vm-release"}
    listed.write_text(json.dumps([rollback, *json.loads(listed.read_text())]))
    _api(tmp_path, f"{REPO_API}/deployments/7/statuses", [{"state": "success"}])

    assert _last(github, "newest-state").stdout.strip() == "success"
    done = _pause(github, "state")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "paused=true"


def test_a_github_error_is_not_read_as_unpaused(
    github: dict[str, str], tmp_path: Path
) -> None:
    (tmp_path / "api" / f"{REPO_API.replace('/', '_')}_deployments.json").unlink()

    done = _pause(github, "state")

    assert done.returncode != 0
    assert done.stdout == ""


def test_pause_opens_a_marker_with_a_failure_status_and_the_run(
    github: dict[str, str], tmp_path: Path
) -> None:
    run = "https://github.com/davidbzyk/general-environments/actions/runs/1"
    report = f"release {FAILED[:12]} failed: main VM: {FAILED} failed:api " + "x" * 200

    done = _pause(github, "pause", FAILED, report, run)

    assert done.returncode == 0, done.stderr
    opened, status = _posts(tmp_path)
    assert opened["path"] == f"{REPO_API}/deployments"
    assert opened["body"] == {
        "ref": FAILED,
        "environment": "production",
        "task": "main-vm-pause",
        "auto_merge": False,
        "required_contexts": [],
        "description": report[:140],
    }
    assert status == {
        "path": f"{REPO_API}/deployments/90/statuses",
        "body": {"state": "failure", "description": report[:140], "log_url": run},
    }


def test_pause_refuses_anything_but_a_full_commit(
    github: dict[str, str], tmp_path: Path
) -> None:
    done = _pause(github, "pause", "main", "release failed")

    assert done.returncode == 2
    assert _posts(tmp_path) == []


def test_clear_marks_the_newest_marker_inactive(
    github: dict[str, str], tmp_path: Path
) -> None:
    _markers(tmp_path, [(6, FAILED, ["failure"]), (5, NEW, ["inactive", "failure"])])

    done = _pause(github, "clear")

    assert done.returncode == 0, done.stderr
    assert _posts(tmp_path) == [
        {
            "path": f"{REPO_API}/deployments/6/statuses",
            "body": {"state": "inactive", "description": "cleared by the owner"},
        }
    ]
    assert FAILED in done.stdout


def test_clear_with_nothing_paused_writes_nothing(
    github: dict[str, str], tmp_path: Path
) -> None:
    _markers(tmp_path, [(6, FAILED, ["inactive", "failure"])])

    done = _pause(github, "clear")

    assert done.returncode == 0, done.stderr
    assert _posts(tmp_path) == []
    assert "not paused" in done.stdout


def test_a_pause_marker_never_reads_as_a_release(
    github: dict[str, str], tmp_path: Path
) -> None:
    """Regression guard: markers live in `production` beside the releases."""
    _markers(tmp_path, [(6, OLD, ["failure"])])

    assert _last(github, "newest-state").stdout.strip() == "failure"
    assert _last(github, "newest-sha").stdout.strip() == FAILED
    assert _last(github, "sha").stdout.strip() == NEW


FAKE_TOOL = """#!/usr/bin/env bash
echo "$(basename "$0") $* @ $PWD" >>"$FAKE_LOG"
"""

# `systemctl --user` as release.sh calls it: each `show -p NRestarts` adds one
# restart while FAKE_CRASHLOOP is set, as systemd's Restart=on-failure would.
FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $* @ $PWD" >>"$FAKE_LOG"
echo "${XDG_RUNTIME_DIR:-unset}" >>"$FAKE_LOG.xdg"
case " $* " in
  *" show "*)
    count=0
    if [[ -n "${FAKE_CRASHLOOP:-}" ]]; then
      count=$(( $(cat "$FAKE_LOG.restarts" 2>/dev/null || echo 0) + 1 ))
      echo "$count" >"$FAKE_LOG.restarts"
    fi
    echo "$count" ;;
  *" is-active "*) [[ -z "${FAKE_CRASHLOOP:-}" ]] ;;
esac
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
    for tool, script in (("uv", FAKE_TOOL), ("systemctl", FAKE_SYSTEMCTL)):
        (bin_dir / tool).write_text(script)
        (bin_dir / tool).chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_LOG": str(tmp_path / "tools.log"),
        "GE_CHECKOUT": str(checkout),
        "GE_RELEASE_WORKTREE": str(tmp_path / "ge-release"),
        "GE_RELEASE_SETTLE_SECONDS": "0",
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
    assert [call for call in calls if " restart " in call] == calls[1:2]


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


def test_an_orchestrator_that_crash_loops_after_restart_fails_the_release(
    beast: dict[str, object],
) -> None:
    """PR 527 review: a Type=simple restart returns once the process spawns, so the
    release waits and checks that the unit stayed up without restarting."""
    beast["env"]["FAKE_CRASHLOOP"] = "1"  # type: ignore[index]

    done = _release(beast, beast["commits"][0])  # type: ignore[index]

    assert done.returncode != 0
    assert "ge-dataset-orchestrator" in done.stderr


def test_the_last_release_stops_at_the_first_success(
    github: dict[str, str], tmp_path: Path
) -> None:
    """PR 527 review: one statuses request per Deployment up to the answer, not per
    Deployment on record."""
    _last(github, "sha")

    calls = (tmp_path / "api" / "calls").read_text().splitlines()
    statuses = [call for call in calls if "/statuses" in call]
    assert [call.split("/deployments/")[1].split("/")[0] for call in statuses] == [
        "3",
        "2",
    ]


def test_newest_state_is_the_latest_release_attempts_even_when_it_failed(
    github: dict[str, str],
) -> None:
    done = _last(github, "newest-state")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "failure"


def test_newest_sha_is_the_latest_release_attempts_even_when_it_failed(
    github: dict[str, str],
) -> None:
    """#532 review: a failed newer release may already have moved the VM."""
    done = _last(github, "newest-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == FAILED


def test_a_runner_without_a_session_still_reaches_the_user_bus(
    beast: dict[str, object],
) -> None:
    """The Actions runner is a system service: no XDG_RUNTIME_DIR, so `systemctl --user`
    finds no bus unless release.sh points it at the lingering user's runtime dir."""
    env = dict(beast["env"])  # type: ignore[call-overload]
    env.pop("XDG_RUNTIME_DIR", None)
    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    commits = beast["commits"]
    done = subprocess.run(
        ["bash", str(BEAST_RELEASE), commits[-1]],  # type: ignore[index]
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    seen = set(Path(f"{env['FAKE_LOG']}.xdg").read_text().split())
    assert seen == {f"/run/user/{os.getuid()}"}


def test_a_worktree_made_by_hand_gets_the_env_link(beast: dict[str, object]) -> None:
    """PR 527 review: the runbook's manual `git worktree add` leaves no .env, and the
    orchestrator reads its base settings from there."""
    root: Path = beast["root"]  # type: ignore[assignment]
    first, second = beast["commits"]  # type: ignore[misc]
    _git(
        root / "checkout",
        "worktree",
        "add",
        "-q",
        "--detach",
        str(root / "ge-release"),
        first,
    )

    done = _release(beast, second)

    assert done.returncode == 0, done.stderr
    worktree = root / "ge-release"
    assert (worktree / ".env").resolve() == (root / "checkout" / ".env").resolve()


def test_a_hand_written_env_in_the_worktree_is_kept(beast: dict[str, object]) -> None:
    root: Path = beast["root"]  # type: ignore[assignment]
    first, second = beast["commits"]  # type: ignore[misc]
    worktree = root / "ge-release"
    _git(root / "checkout", "worktree", "add", "-q", "--detach", str(worktree), first)
    (worktree / ".env").write_text("GE_API_DATABASE_URL=beast\n")

    done = _release(beast, second)

    assert done.returncode == 0, done.stderr
    assert not (worktree / ".env").is_symlink()
    assert (worktree / ".env").read_text() == "GE_API_DATABASE_URL=beast\n"
