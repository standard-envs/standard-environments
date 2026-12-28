"""infra/main-vm/last-release.sh and infra/beast/release.sh, the Deploy
workflow's lookups and beast's half of a release."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

import pytest
from retry_stub_support import write_stub_dir

ROOT = Path(__file__).resolve().parents[3]
LAST_RELEASE = ROOT / "infra" / "main-vm" / "last-release.sh"
BEAST_RELEASE = ROOT / "infra" / "beast" / "release.sh"

OLD, NEW, FAILED = "1" * 40, "2" * 40, "3" * 40

# `gh api` over GitHub's Deployments shapes: a list newest first, one status each,
# and the payload deploy.yml recorded. `--paginate`, `environment=`, `task=` and `--jq`
# are applied by jq; a raw `contents` read answers the file at `ref`.
FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
echo "$*" >>"$FAKE_API/calls"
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
if [[ -f "${file}.err" ]]; then
  cat "${file}.err" >&2
  exit 1
fi
[[ -f "$file" ]] || { echo "gh: HTTP 404 $path" >&2; exit 1; }
env_name=""
if [[ "$url" == *environment=* ]]; then
  env_name="${url##*environment=}"
  env_name="${env_name%%&*}"
fi
task=""
[[ "$url" == *task=* ]] && task="${url##*task=}" && task="${task%%&*}"
only='if ($env == "" and $task == "") then . else map(select(
  ($env == "" or .environment == $env)
  and ($task == "" or .task == $task)
)) end'
jq --arg env "$env_name" --arg task "$task" "$only" "$file" | jq -r "$jq_filter"
"""


def _api(tmp_path: Path, path: str, body: object) -> None:
    (tmp_path / "api" / f"{path.replace('/', '_')}.json").write_text(json.dumps(body))


def _payload(commit: str, head: str, billing: str | None = None) -> dict[str, str]:
    """The fields deploy.yml stores. None is a release from before billing_job."""
    body = {
        "commit": commit,
        "control_plane": billing or "sha256:control",
        "web": "sha256:web",
        "plugin_run": "sha256:plugin",
        "zero": "sha256:zero",
        "alembic_head": head,
    }
    if billing is not None:
        body["billing_job"] = billing
    return body


@pytest.fixture
def github(tmp_path: Path) -> dict[str, str]:
    """The environment that puts the fake `gh` and its releases first on PATH."""
    return _github(tmp_path)


def _github(tmp_path: Path) -> dict[str, str]:
    """Write the fake `gh` and its recorded releases under *tmp_path*."""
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
            {"id": 4, "sha": FAILED, "environment": "production", "task": "deploy"},
            {"id": 3, "sha": FAILED, "environment": "production", "task": release},
            {"id": 2, "sha": NEW, "environment": "production", "task": release},
            {"id": 1, "sha": OLD, "environment": "production", "task": release},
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


def _last(
    env: dict[str, str], *args: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the release lookup against the test's GitHub and Git boundaries."""
    return subprocess.run(
        ["bash", str(LAST_RELEASE), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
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


def test_rollback_by_release_id_uses_the_selected_private_build(
    tmp_path: Path, github: dict[str, str]
) -> None:
    """Two private releases on one public commit keep separate rollback targets."""
    deployments = f"repos/{github['GITHUB_REPOSITORY']}/deployments"
    history = []
    for number, private in [(2, "b"), (1, "a")]:
        payload = {
            **_payload(NEW, "head"),
            "web": "registry/web@sha256:" + private * 64,
            "pair": {
                "release_id": f"{number}-1",
                "public": {
                    "repository": github["GITHUB_REPOSITORY"],
                    "sha": NEW,
                    "check_run_id": 5,
                },
                "private": {
                    "repository": "owner/cloud",
                    "sha": private * 40,
                    "check_run_id": number,
                },
            },
        }
        row = {
            "id": number,
            "task": "main-vm-release",
            "environment": "production",
            "sha": NEW,
            "payload": payload,
        }
        history.append(row)
        _api(tmp_path, f"{deployments}/{number}", row)
    _api(tmp_path, deployments, history)
    _api(tmp_path, f"{deployments}/1/statuses", [{"state": "inactive"}])

    done = _last(github, "payload", "1-1")

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == history[1]["payload"]
    assert _last(github, "payload", NEW).returncode != 0
    assert _last(github, "payload", "3-1").returncode != 0

    # An earlier public release of this commit is still addressable by SHA.
    public = _payload(NEW, "public-head")
    legacy = {**history[1], "id": 5, "payload": public}
    _api(tmp_path, deployments, [*history, legacy])
    _api(tmp_path, f"{deployments}/5", legacy)
    _api(tmp_path, f"{deployments}/5/statuses", [{"state": "inactive"}])

    by_sha = _last(github, "payload", NEW)

    assert by_sha.returncode == 0, by_sha.stderr
    assert json.loads(by_sha.stdout) == public
    assert json.loads(_last(github, "payload").stdout) == history[0]["payload"]
    assert json.loads(_last(github, "payload", "1-1").stdout) == history[1]["payload"]


def test_billing_digest_uses_the_paired_migration_heads(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A newer release of the public SHA can carry different private migrations."""
    deployments = f"repos/{github['GITHUB_REPOSITORY']}/deployments"
    migration = {
        "id": 9,
        "sha": NEW,
        "environment": "production",
        "task": "database-migration",
        "payload": {
            "public_commit": NEW,
            "private_commit": "a" * 40,
            "release_id": "88-1",
            "alembic_head": "aa,bb",
        },
    }
    _api(tmp_path, f"{deployments}/9/statuses", [{"state": "success"}])
    releases = []
    for number, head, private in [(2, "aa,cc", "b"), (1, "aa,bb", "a")]:
        payload = {
            **_payload(NEW, head, "registry/control-plane@sha256:" + private * 64),
            "pair": {
                "release_id": f"88-{number}",
                "public": {"sha": NEW},
                "private": {"sha": private * 40},
            },
        }
        row = {**migration, "task": "main-vm-release", "id": number, "payload": payload}
        releases.append(row)
        _api(tmp_path, f"{deployments}/{number}", row)
    _api(tmp_path, deployments, [migration, *releases])

    schema = _last(github, "schema-sha")
    assert schema.returncode == 0, schema.stderr
    assert schema.stdout.strip() == f"{NEW}:88-1:aa,bb"
    paired = _last(github, "billing-digest", schema.stdout.strip())
    assert paired.returncode == 0, paired.stderr
    assert (
        json.loads(paired.stdout)["billing_job"]
        == "registry/control-plane@sha256:" + "a" * 64
    )

    plain = _last(github, "billing-digest", NEW)
    assert plain.returncode == 0, plain.stderr
    assert (
        json.loads(plain.stdout)["billing_job"]
        == "registry/control-plane@sha256:" + "b" * 64
    )

    missing = _last(github, "billing-digest", f"{NEW}:88-3:aa,dd")
    assert missing.returncode != 0
    assert missing.stdout == ""


def test_a_later_release_of_the_same_head_supplies_its_billing_digest(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A failed release yields the digest of a later success with the same head.
    A newer success recorded under a different head is not that digest."""
    migrated, newer = "a" * 40, "b" * 40
    repo = "repos/davidbzyk/general-environments"
    release = "main-vm-release"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {"id": 6, "sha": newer, "environment": "production", "task": release},
            {"id": 5, "sha": migrated, "environment": "production", "task": release},
            {"id": 2, "sha": NEW, "environment": "production", "task": release},
            {"id": 1, "sha": OLD, "environment": "production", "task": release},
        ],
    )
    _api(tmp_path, f"{repo}/deployments/6/statuses", [{"state": "success"}])
    _api(tmp_path, f"{repo}/deployments/5/statuses", [{"state": "failure"}])
    _api(
        tmp_path,
        f"{repo}/deployments/6",
        {"id": 6, "payload": _payload(newer, "head-9", "sha256:other")},
    )
    _api(
        tmp_path,
        f"{repo}/deployments/5",
        {"id": 5, "payload": _payload(migrated, "head-2", "sha256:unreleased")},
    )
    matched = _payload(NEW, "head-2", "sha256:matched")
    _api(tmp_path, f"{repo}/deployments/2", {"id": 2, "payload": matched})

    rollback = _last(github, "payload", migrated)
    digest = _last(github, "billing-digest", migrated)

    assert rollback.returncode == 1
    assert "no successful production release" in rollback.stderr
    assert digest.returncode == 0, digest.stderr
    assert json.loads(digest.stdout) == matched


def test_a_recorded_head_absent_from_successful_releases_yields_no_digest(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A failed release whose head no success recorded yields no digest.
    The command prints no payload."""
    repo = "repos/davidbzyk/general-environments"
    _api(
        tmp_path,
        f"{repo}/deployments/3",
        {"id": 3, "payload": _payload(FAILED, "head-absent")},
    )

    done = _last(github, "billing-digest", FAILED)

    assert done.returncode != 0
    assert done.stdout == ""


def test_an_older_same_head_digest_is_kept_when_the_newest_omits_it(
    github: dict[str, str], tmp_path: Path
) -> None:
    """The newest same-head success can omit billing_job.
    An older success that names one is the digest."""
    target, older = "c" * 40, "d" * 40
    repo = "repos/davidbzyk/general-environments"
    release = "main-vm-release"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {"id": 8, "sha": NEW, "environment": "production", "task": release},
            {"id": 7, "sha": target, "environment": "production", "task": release},
            {"id": 6, "sha": older, "environment": "production", "task": release},
            {"id": 5, "sha": OLD, "environment": "production", "task": release},
        ],
    )
    _api(tmp_path, f"{repo}/deployments/8/statuses", [{"state": "success"}])
    _api(tmp_path, f"{repo}/deployments/7/statuses", [{"state": "failure"}])
    _api(tmp_path, f"{repo}/deployments/6/statuses", [{"state": "success"}])
    _api(tmp_path, f"{repo}/deployments/5/statuses", [{"state": "success"}])
    _api(
        tmp_path,
        f"{repo}/deployments/8",
        {"id": 8, "payload": _payload(NEW, "head-same")},
    )
    _api(
        tmp_path,
        f"{repo}/deployments/7",
        {"id": 7, "payload": _payload(target, "head-same", "sha256:unreleased")},
    )
    # Review (2026-11-24): this token matches the file's other
    # billing_job values. The lookup returns the field as stored.
    kept = _payload(older, "head-same", "sha256:kept")
    _api(tmp_path, f"{repo}/deployments/6", {"id": 6, "payload": kept})
    _api(
        tmp_path,
        f"{repo}/deployments/5",
        {"id": 5, "payload": _payload(OLD, "head-other", "sha256:other")},
    )

    done = _last(github, "billing-digest", target)

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["billing_job"] == "sha256:kept"


def test_a_later_digest_is_used_when_the_commits_own_release_omits_it(
    github: dict[str, str], tmp_path: Path
) -> None:
    """The schema commit's own success can predate billing_job.
    Payload stays that release, and the digest is the later same-head one."""
    schema, later = "e" * 40, "f" * 40
    repo = "repos/davidbzyk/general-environments"
    release = "main-vm-release"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {"id": 12, "sha": later, "environment": "production", "task": release},
            {"id": 11, "sha": schema, "environment": "production", "task": release},
        ],
    )
    _api(tmp_path, f"{repo}/deployments/12/statuses", [{"state": "success"}])
    _api(tmp_path, f"{repo}/deployments/11/statuses", [{"state": "success"}])
    own = _payload(schema, "head-db")
    _api(tmp_path, f"{repo}/deployments/11", {"id": 11, "payload": own})
    _api(
        tmp_path,
        f"{repo}/deployments/12",
        {"id": 12, "payload": _payload(later, "head-db", "sha256:later")},
    )

    payload = _last(github, "payload", schema)
    digest = _last(github, "billing-digest", schema)

    assert payload.returncode == 0, payload.stderr
    recorded = json.loads(payload.stdout)
    assert recorded == own
    assert recorded["plugin_run"] == "sha256:plugin"
    assert recorded["zero"] == "sha256:zero"
    assert "billing_job" not in recorded
    assert digest.returncode == 0, digest.stderr
    assert json.loads(digest.stdout)["billing_job"] == "sha256:later"


def test_the_commits_own_digest_wins_over_a_newer_same_head(
    github: dict[str, str], tmp_path: Path
) -> None:
    """The commit's own success names billing_job.
    A newer same-head success does not replace that digest."""
    schema, newer = "7" * 40, "8" * 40
    repo = "repos/davidbzyk/general-environments"
    release = "main-vm-release"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {"id": 22, "sha": newer, "environment": "production", "task": release},
            {"id": 21, "sha": schema, "environment": "production", "task": release},
        ],
    )
    _api(tmp_path, f"{repo}/deployments/22/statuses", [{"state": "success"}])
    _api(tmp_path, f"{repo}/deployments/21/statuses", [{"state": "success"}])
    own = _payload(schema, "head-db", "sha256:own")
    _api(tmp_path, f"{repo}/deployments/21", {"id": 21, "payload": own})
    _api(
        tmp_path,
        f"{repo}/deployments/22",
        {"id": 22, "payload": _payload(newer, "head-db", "sha256:newer")},
    )

    digest = _last(github, "billing-digest", schema)

    assert digest.returncode == 0, digest.stderr
    assert json.loads(digest.stdout) == own


def test_a_failed_read_of_a_same_head_candidate_is_not_an_older_digest(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A failed read of a successful candidate is a lookup error.
    It is not treated as a missing billing_job."""
    schema, newer, older = "6" * 40, "9" * 40, "a" * 40
    repo = "repos/davidbzyk/general-environments"
    release = "main-vm-release"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {"id": 42, "sha": newer, "environment": "production", "task": release},
            {"id": 41, "sha": schema, "environment": "production", "task": release},
            {"id": 40, "sha": older, "environment": "production", "task": release},
        ],
    )
    for number in (42, 41, 40):
        _api(tmp_path, f"{repo}/deployments/{number}/statuses", [{"state": "success"}])
    _api(
        tmp_path,
        f"{repo}/deployments/41",
        {"id": 41, "payload": _payload(schema, "head-db")},
    )
    _api(
        tmp_path,
        f"{repo}/deployments/40",
        {"id": 40, "payload": _payload(older, "head-db", "sha256:older")},
    )
    (tmp_path / "api" / f"{repo.replace('/', '_')}_deployments_42.json.err").write_text(
        "gh: HTTP 500\n"
    )

    done = _last(github, "billing-digest", schema)

    assert done.returncode != 0
    assert done.stdout == ""
    assert "HTTP 500" in done.stderr


def test_same_head_successes_that_name_no_billing_job_yield_no_digest(
    github: dict[str, str], tmp_path: Path
) -> None:
    """Every successful release of the head can omit billing_job.
    The lookup then prints no payload."""
    schema, other = "b" * 40, "c" * 40
    repo = "repos/davidbzyk/general-environments"
    release = "main-vm-release"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {"id": 52, "sha": other, "environment": "production", "task": release},
            {"id": 51, "sha": schema, "environment": "production", "task": release},
            {"id": 50, "sha": schema, "environment": "production", "task": release},
        ],
    )
    for number in (52, 51, 50):
        _api(tmp_path, f"{repo}/deployments/{number}/statuses", [{"state": "success"}])
    _api(
        tmp_path,
        f"{repo}/deployments/52",
        {"id": 52, "payload": _payload(other, "head-other", "sha256:other")},
    )
    _api(
        tmp_path,
        f"{repo}/deployments/51",
        {"id": 51, "payload": _payload(schema, "head-db")},
    )
    _api(
        tmp_path,
        f"{repo}/deployments/50",
        {"id": 50, "payload": _payload(schema, "head-db")},
    )

    done = _last(github, "billing-digest", schema)

    assert done.returncode != 0
    assert done.stdout == ""
    assert "no successful production release" in done.stderr


def test_a_commit_never_released_successfully_is_refused(
    github: dict[str, str],
) -> None:
    done = _last(github, "payload", FAILED)

    assert done.returncode == 1
    assert "no successful production release" in done.stderr


def test_a_release_with_no_payload_file_records_no_head(
    github: dict[str, str],
) -> None:
    """A deployment with no payload file is an empty head, not an error."""
    done = _last(github, "billing-digest", FAILED)

    assert done.returncode == 1
    assert "no successful production release" in done.stderr


def test_a_payload_lookup_error_is_not_an_empty_head(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A failed payload read stays a lookup error.
    It is not reported as no release on record."""
    repo = "repos/davidbzyk/general-environments"
    name = f"{repo.replace('/', '_')}_deployments_3.json.err"
    (tmp_path / "api" / name).write_text("gh: HTTP 500\n")

    done = _last(github, "billing-digest", FAILED)

    assert done.returncode != 0
    assert "HTTP 500" in done.stderr
    assert "no successful production release" not in done.stderr


def test_a_github_api_error_is_not_read_as_no_release(
    github: dict[str, str], tmp_path: Path
) -> None:
    (
        tmp_path / "api" / "repos_davidbzyk_general-environments_deployments.json"
    ).unlink()

    done = _last(github, "sha")

    assert done.returncode != 0
    assert done.stdout == ""


def _migrations(tmp_path: Path, runs: list[tuple[int, str, str]]) -> None:
    """Explicit database-migration Deployments, newest first: (id, sha, state)."""
    repo = "repos/davidbzyk/general-environments"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {
                "id": id_,
                "sha": sha,
                "environment": "production",
                "task": "database-migration",
            }
            for id_, sha, _ in runs
        ],
    )
    for id_, _, state in runs:
        _api(tmp_path, f"{repo}/deployments/{id_}/statuses", [{"state": state}])


def test_the_database_holds_the_last_applied_commits_migrations(
    github: dict[str, str], tmp_path: Path
) -> None:
    """Review of layer 3: a rollback is judged against the database, which a migration
    can move while the release after it fails; that commit's scripts name its head."""
    _migrations(tmp_path, [(21, "a" * 40, "success"), (20, "b" * 40, "success")])

    done = _last(github, "schema-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "a" * 40


def test_after_a_failed_migration_run_the_database_head_is_unknown(
    github: dict[str, str], tmp_path: Path
) -> None:
    """PR 527 review: migrate.py can commit the upgrade and the job still fail in the
    report that follows, so the last success no longer names the database head."""
    _migrations(tmp_path, [(21, "b" * 40, "failure"), (20, "a" * 40, "success")])

    done = _last(github, "schema-sha")

    assert done.returncode == 1
    assert done.stdout == ""
    assert "did not succeed" in done.stderr
    assert "approved-database-migrations.md" in done.stderr


@pytest.mark.parametrize("state", ["queued", "pending", "in_progress"])
def test_an_unfinished_migration_reports_its_state_without_a_schema(
    github: dict[str, str], tmp_path: Path, state: str
) -> None:
    """STA-344: an unfinished migration cannot name the applied schema."""
    _migrations(tmp_path, [(21, NEW, state), (20, OLD, "success")])

    done = _last(github, "schema-sha")

    assert done.returncode == 1
    assert done.stdout == ""
    assert f"still running ({state})" in done.stderr


def _migration_commit(repo: Path, parent: str, message: str) -> str:
    """Create a known commit without advancing its parent's ref."""
    return _git(repo, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", message)


@pytest.fixture(scope="module")
def migration_history(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str, str, str, str]:
    """Keep an old checkout and a local origin that has since moved main."""
    root = tmp_path_factory.mktemp("migration-history")
    origin = root / "origin"
    checkout = root / "checkout"
    _git(root, "init", "-q", "-b", "main", str(origin))
    _git(origin, "config", "user.name", "Test")
    _git(origin, "config", "user.email", "t@example.com")
    _git(origin, "commit", "-q", "--allow-empty", "-m", "older release")
    older = _git(origin, "rev-parse", "HEAD")
    # The rerun can know the newer objects while its origin/main ref is old.
    _git(root, "clone", "-q", "--shared", str(origin), str(checkout))
    unrelated = _migration_commit(origin, older, "unrelated release")
    newer = _migration_commit(origin, older, "new migration on main")
    off_main = _migration_commit(origin, newer, "migration off main")
    _git(origin, "update-ref", "refs/heads/main", newer)
    return checkout, older, unrelated, newer, off_main


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [("descendant", 75), ("same", 1), ("unrelated", 1), ("off_main", 1), ("failed", 1)],
)
def test_schema_lookup_defers_only_to_an_unfinished_descendant_on_main(
    github: dict[str, str],
    tmp_path: Path,
    migration_history: tuple[Path, str, str, str, str],
    scenario: str,
    expected: int,
) -> None:
    """Use current main even when a rerun cloned the old release."""
    original, release, unrelated, migration, off_main = migration_history
    checkout = tmp_path / "checkout"
    shutil.copytree(original, checkout)
    if scenario == "unrelated":
        release = unrelated
    if scenario == "same":
        release = migration
    if scenario == "off_main":
        migration = off_main
    state = "failure" if scenario == "failed" else "in_progress"
    _migrations(tmp_path, [(21, migration, state)])

    done = _last(github, "schema-sha", release, cwd=checkout)

    assert done.returncode == expected, done.stderr
    assert done.stdout == ""
    if expected == 75:
        assert release in done.stderr
        assert migration in done.stderr
    elif state == "failure":
        assert "did not succeed" in done.stderr
    else:
        assert "still running" in done.stderr


def test_schema_sha_reads_only_explicit_production_migrations(
    github: dict[str, str], tmp_path: Path
) -> None:
    """STA-245: schema-sha selects only the migration task in production."""
    repo = "repos/davidbzyk/general-environments"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {
                "id": 24,
                "sha": "e" * 40,
                "environment": "database-migration-dev",
                "task": "database-migration",
            },
            {
                "id": 23,
                "sha": "c" * 40,
                "environment": "database-migration-dev",
                "task": "deploy",
            },
            {
                "id": 22,
                "sha": "d" * 40,
                "environment": "production",
                "task": "main-vm-release",
            },
            {
                "id": 21,
                "sha": "a" * 40,
                "environment": "production",
                "task": "database-migration",
            },
        ],
    )
    for id_ in (24, 23, 22, 21):
        _api(tmp_path, f"{repo}/deployments/{id_}/statuses", [{"state": "success"}])

    done = _last(github, "schema-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "a" * 40


def test_schema_sha_reports_unknown_before_first_explicit_migration_record(
    github: dict[str, str], tmp_path: Path
) -> None:
    """STA-245 cutover: with no task=database-migration record yet, schema-sha reports
    unknown instead of falling back to Actions' main-tip deploy record."""
    repo = "repos/davidbzyk/general-environments"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {
                "id": 22,
                "sha": "c" * 40,
                "environment": "database-migration-dev",
                "task": "deploy",
            },
            {
                "id": 21,
                "sha": "d" * 40,
                "environment": "production",
                "task": "main-vm-release",
            },
        ],
    )
    for id_ in (22, 21):
        _api(tmp_path, f"{repo}/deployments/{id_}/statuses", [{"state": "success"}])

    done = _last(github, "schema-sha")

    assert done.returncode == 1
    assert done.stdout == ""
    assert "unknown" in done.stderr
    assert "c" * 40 not in done.stderr


def test_schema_sha_fails_on_failed_explicit_migration_despite_newer_deploy(
    github: dict[str, str], tmp_path: Path
) -> None:
    """STA-245: a newer deploy or release success cannot mask a failed migration."""
    repo = "repos/davidbzyk/general-environments"
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {
                "id": 23,
                "sha": "c" * 40,
                "environment": "database-migration-dev",
                "task": "deploy",
            },
            {
                "id": 22,
                "sha": "b" * 40,
                "environment": "production",
                "task": "database-migration",
            },
            {
                "id": 21,
                "sha": "a" * 40,
                "environment": "production",
                "task": "database-migration",
            },
        ],
    )
    _api(tmp_path, f"{repo}/deployments/23/statuses", [{"state": "success"}])
    _api(tmp_path, f"{repo}/deployments/22/statuses", [{"state": "failure"}])
    _api(tmp_path, f"{repo}/deployments/21/statuses", [{"state": "success"}])

    done = _last(github, "schema-sha")

    assert done.returncode == 1
    assert done.stdout == ""
    assert "did not succeed" in done.stderr


def test_production_release_readers_ignore_database_migration_deployments(
    github: dict[str, str], tmp_path: Path
) -> None:
    """STA-245: a database-migration Deployment in production is ignored by every
    release, gateway, and Terraform lookup."""
    repo = "repos/davidbzyk/general-environments"
    mig, rel, gw, tf = "9" * 40, "2" * 40, "7" * 40, "8" * 40
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {
                "id": 30,
                "sha": mig,
                "environment": "production",
                "task": "database-migration",
            },
            {
                "id": 29,
                "sha": tf,
                "environment": "production",
                "task": "terraform-release",
            },
            {
                "id": 28,
                "sha": gw,
                "environment": "production",
                "task": "gateway-release",
            },
            {
                "id": 27,
                "sha": rel,
                "environment": "production",
                "task": "main-vm-release",
            },
        ],
    )
    for id_ in (30, 29, 28, 27):
        _api(tmp_path, f"{repo}/deployments/{id_}/statuses", [{"state": "success"}])

    assert _last(github, "sha").stdout.strip() == rel
    assert _last(github, "newest-sha").stdout.strip() == rel
    assert _last(github, "newest-state").stdout.strip() == "success"
    assert _last(github, "gateway-sha").stdout.strip() == gw
    assert _last(github, "gateway-failed").stdout.strip() == ""
    assert _last(github, "terraform-sha").stdout.strip() == tf
    assert _last(github, "terraform-failed").stdout.strip() == ""
    assert _last(github, "schema-sha").stdout.strip() == mig


def test_sandbox_gateway_digest_returns_newest_successful_image(
    github: dict[str, str], tmp_path: Path
) -> None:
    """sandbox-gateway-digest returns payload.image of the newest successful rollout."""
    repo = "repos/davidbzyk/general-environments"
    digest = (
        "us-east1-docker.pkg.dev/p/sandbox-gateway/sandbox-gateway@sha256:" + "d" * 64
    )
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {
                "id": 51,
                "sha": "e" * 40,
                "environment": "production",
                "task": "sandbox-gateway-release",
            },
            {
                "id": 50,
                "sha": "f" * 40,
                "environment": "production",
                "task": "sandbox-gateway-release",
            },
        ],
    )
    _api(tmp_path, f"{repo}/deployments/51/statuses", [{"state": "failure"}])
    _api(tmp_path, f"{repo}/deployments/50/statuses", [{"state": "success"}])
    _api(tmp_path, f"{repo}/deployments/50", {"id": 50, "payload": {"image": digest}})

    assert _last(github, "sandbox-gateway-digest").stdout.strip() == digest
    assert _last(github, "sandbox-gateway-sha").stdout.strip() == "f" * 40
    legacy = _last(github, "sandbox-gateway-startup-hash")
    assert legacy.returncode == 0 and legacy.stdout == ""
    _api(
        tmp_path,
        f"{repo}/deployments/50",
        {"id": 50, "payload": {"image": digest, "startup_hash": "b" * 64}},
    )
    assert _last(github, "sandbox-gateway-startup-hash").stdout.strip() == "b" * 64


@pytest.mark.parametrize(
    ("template", "managed"),
    [
        ("", "a" * 64),
        ("", "b" * 64),
        ("se-gateway-previous", "a" * 64),
        ("", ""),
    ],
)
def test_gateway_hash_uses_selected_or_successfully_applied_files(
    github: dict[str, str], tmp_path: Path, template: str, managed: str
) -> None:
    """Hash the template inputs in order, ignoring failed Terraform attempts."""
    repo = "repos/davidbzyk/general-environments"
    sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {
                "id": i,
                "sha": commit,
                "environment": "production",
                "task": "terraform-release",
            }
            for i, commit in ((2, FAILED), (1, sha))
        ],
    )
    _api(tmp_path, f"{repo}/deployments/2/statuses", [{"state": "failure"}])
    success = {"state": "success"}
    if managed:
        success["description"] = f"gateway-template={managed}"
    statuses = [success] if managed == "b" * 64 else [{"state": "inactive"}, success]
    _api(tmp_path, f"{repo}/deployments/1/statuses", statuses)
    github["SANDBOX_GATEWAY_TEMPLATE"] = template
    result = _last(github, "sandbox-gateway-input-snapshot", cwd=ROOT)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "api/calls").read_text()
    assert calls.count("/deployments/1/statuses") == 1
    assert calls.count("task=terraform-release") == 1
    startup, terraform = (
        hashlib.sha256(
            subprocess.check_output(
                ["git", "show", f"{sha}:infra/sandboxes/{name}"], cwd=ROOT
            )
        ).hexdigest()
        for name in ("gateway-startup.sh", "gateway.tf")
    )
    identity = "absent"
    if template:
        identity = f"override:{template}"
    elif managed:
        identity = f"managed:{managed}"
    record = f"startup:{startup}\nterraform:{terraform}\ntemplate:{identity}\n"
    expected = hashlib.sha256(record.encode()).hexdigest()
    assert json.loads(result.stdout) == {
        "startup_hash": expected,
        "managed_template_digest": "" if template else managed,
    }
    selected = _last(github, "sandbox-gateway-input-hash", sha, cwd=ROOT)
    assert selected.returncode == 0, selected.stderr
    assert selected.stdout.strip() == expected
    if template:
        github["SANDBOX_GATEWAY_TEMPLATE"] = ""
        removed = _last(github, "sandbox-gateway-input-snapshot", sha, cwd=ROOT)
        assert removed.returncode == 0, removed.stderr
        assert json.loads(removed.stdout)["managed_template_digest"] == managed
        assert json.loads(removed.stdout)["startup_hash"] != expected


def test_gateway_files_have_independent_boundaries(
    github: dict[str, str], tmp_path: Path
) -> None:
    """Moving a comment between files changes the hash even with an override."""
    repo = tmp_path / "source"
    root = repo / "infra/sandboxes"
    root.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "t@example.com")
    github["SANDBOX_GATEWAY_TEMPLATE"] = "se-gateway-fixed"
    hashes = []
    for left, right in (("a\n", "# b\nc\n"), ("a\n# b\n", "c\n")):
        (root / "gateway-startup.sh").write_text(left)
        (root / "gateway.tf").write_text(right)
        _git(repo, "add", "infra")
        _git(repo, "commit", "-q", "-m", "move")
        result = _last(
            github,
            "sandbox-gateway-input-hash",
            _git(repo, "rev-parse", "HEAD"),
            cwd=repo,
        )
        assert result.returncode == 0, result.stderr
        hashes.append(result.stdout.strip())
    assert hashes[0] != hashes[1]


def test_gateway_no_terraform_record_and_failed_read(
    github: dict[str, str], tmp_path: Path
) -> None:
    """Empty history permits override-only input, but API errors propagate."""
    mode = "sandbox-gateway-input-hash"
    github["SANDBOX_GATEWAY_TEMPLATE"] = ""
    empty = _last(github, mode)
    assert empty.returncode == 0 and empty.stdout == ""
    github["SANDBOX_GATEWAY_TEMPLATE"] = "se-gateway-fixed"
    override = _last(github, mode)
    assert override.returncode == 0 and len(override.stdout.strip()) == 64
    (
        tmp_path / "api/repos_davidbzyk_general-environments_deployments.json.err"
    ).write_text("HTTP 500")
    error = _last(github, mode)
    assert error.returncode != 0 and "HTTP 500" in error.stderr


def test_a_failed_terraform_attempt_names_its_commit_so_a_tick_reapplies_it(
    github: dict[str, str], tmp_path: Path
) -> None:
    """STA-582: a tick skips a commit only when its newest Terraform apply succeeded;
    a failed attempt names the commit so Deploy applies the roots again."""
    repo = "repos/davidbzyk/general-environments"
    tf = "8" * 40
    _api(
        tmp_path,
        f"{repo}/deployments",
        [
            {
                "id": 40,
                "sha": tf,
                "environment": "production",
                "task": "terraform-release",
            }
        ],
    )
    _api(tmp_path, f"{repo}/deployments/40/statuses", [{"state": "failure"}])

    assert _last(github, "terraform-failed").stdout.strip() == tf

    _api(tmp_path, f"{repo}/deployments/40/statuses", [{"state": "success"}])

    assert _last(github, "terraform-failed").stdout.strip() == ""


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

# `systemctl --user` as release.sh calls it: each `show -p NRestarts` adds one
# restart while FAKE_CRASHLOOP is set, as systemd's Restart=on-failure would.
FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $* @ $PWD" >>"$FAKE_LOG"
echo "${XDG_RUNTIME_DIR:-unset}" >>"$FAKE_LOG.xdg"
case " $* " in
  *" is-active --quiet ge-release-healer.timer "*)
    [[ "${FAKE_TIMER_ACTIVE:-0}" == 1 ]] ;;
  *" show -p LoadState "*)
    if [[ -e "${XDG_CONFIG_HOME}/systemd/user/ge-release-healer.service" ]]; then
      echo loaded
    else
      echo not-found
    fi ;;
  *" show -p ExecStart "*)
    echo 'ExecStart={ path=/old/python ; argv[]=/old/python ; }' ;;
  *" show "*)
    count=0
    if [[ -n "${FAKE_CRASHLOOP:-}" ]]; then
      count=$(( $(cat "$FAKE_LOG.restarts" 2>/dev/null || echo 0) + 1 ))
      echo "$count" >"$FAKE_LOG.restarts"
    fi
    echo "$count" ;;
  *" is-active "*) [[ -z "${FAKE_CRASHLOOP:-}" ]] ;;
  *" link "*)
    # As on beast: "Failed to link unit: Unit <path> does not exist", exit 1;
    # otherwise each unit is linked into the user unit directory.
    units="${XDG_CONFIG_HOME}/systemd/user"
    mkdir -p "$units"
    for arg in "$@"; do
      if [[ "$arg" == /* ]]; then
        [[ -e "$arg" ]] || exit 1
        ln -sfn "$arg" "$units/$(basename "$arg")"
      fi
    done ;;
  *" disable "*)
    for arg in "$@"; do rm -f "${XDG_CONFIG_HOME}/systemd/user/$arg"; done ;;
esac
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class Beast(TypedDict):
    """The checkout and command environment used by release.sh."""

    env: dict[str, str]
    commits: list[str]
    root: Path


@pytest.fixture
def beast(tmp_path: Path) -> Beast:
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
    for tool, script in (
        ("uv", FAKE_TOOL),
        ("systemctl", FAKE_SYSTEMCTL),
        ("temporal", "#!/usr/bin/env bash\necho '[]'\n"),
        # The script locks with flock. These tests take no second holder.
        ("flock", "#!/usr/bin/env bash\nexit 0\n"),
    ):
        (bin_dir / tool).write_text(script)
        (bin_dir / tool).chmod(0o755)
    (tmp_path / "orchestrator.env").write_text(
        "".join(
            f"GE_TEMPORAL__{key}=x\n"
            for key in (
                "ENDPOINT",
                "NAMESPACE",
                "TLS_CA_FILE",
                "TLS_CERT_FILE",
                "TLS_KEY_FILE",
                "TLS_SERVER_NAME",
            )
        )
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        # The script puts $HOME/.local/bin first; a fake home keeps the real tools out.
        "HOME": str(tmp_path / "home"),
        "GE_ORCHESTRATOR_ENV": str(tmp_path / "orchestrator.env"),
        "GE_RELEASE_STATE": str(tmp_path / "state"),
        "FAKE_LOG": str(tmp_path / "tools.log"),
        "GE_CHECKOUT": str(checkout),
        "GE_RELEASE_WORKTREE": str(tmp_path / "ge-release"),
        "GE_RELEASE_SETTLE_SECONDS": "0",
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    return {"env": env, "commits": commits, "root": tmp_path}


def _release(beast: Beast, commit: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(BEAST_RELEASE), commit],
        env=beast["env"],
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("active", [False, True])
def test_timer_state_is_independent_of_its_link(
    beast: Beast, linked: bool, active: bool
) -> None:
    """Timer activity, not installation, decides whether release stops it."""
    root: Path = beast["root"]
    env: dict[str, str] = beast["env"]
    env["FAKE_TIMER_ACTIVE"] = "1" if active else "0"
    units = root / "config/systemd/user"
    units.mkdir(parents=True)
    if linked:
        timer = root / "timer"
        timer.touch()
        (units / "ge-release-healer.timer").symlink_to(timer)

    result = _release(beast, beast["commits"][0])

    assert result.returncode == 0, result.stderr
    calls = (root / "tools.log").read_text().splitlines()
    assert any("stop ge-release-healer.timer" in c for c in calls) == active
    assert any("disable ge-release-healer.timer" in c for c in calls) == linked
    restart = next(
        i for i, c in enumerate(calls) if "restart ge-dataset-orchestrator" in c
    )
    for i, call in enumerate(calls):
        if (
            "stop ge-release-healer.timer" in call
            or "disable ge-release-healer.timer" in call
        ):
            assert i < restart


def test_the_first_release_makes_the_worktree_then_syncs_and_restarts(
    beast: Beast,
) -> None:
    """A first release syncs, installs and checks the pinned CLIs, then restarts."""
    root: Path = beast["root"]
    first = beast["commits"][0]

    done = _release(beast, first)

    assert done.returncode == 0, done.stderr
    worktree = root / "ge-release"
    assert _git(worktree, "rev-parse", "HEAD") == first
    assert (worktree / ".env").resolve() == (root / "checkout" / ".env").resolve()
    calls = (root / "tools.log").read_text().splitlines()
    assert calls[0].startswith(
        "systemctl --user is-active --quiet ge-release-healer.timer "
    )
    assert calls[1].startswith("systemctl --user show -p LoadState ")
    assert calls[2].startswith("systemctl --user daemon-reload @ ")
    calls = calls[3:]
    assert calls[0] == f"uv sync --frozen --quiet @ {worktree}"
    # The pinned CLIs the unit's PATH names are installed and checked before restart.
    pinned = "uv run --frozen python -m ge_core.pinned_clis"
    assert calls[1].startswith(
        f"{pinned} install --dest .ge-data/tools/clis/bin --cache "
    )
    assert calls[1].endswith(f" @ {worktree}")
    assert calls[2] == (
        f"{pinned} check --bindir .ge-data/tools/clis/bin"
        f" --home-base .ge-data/secrets/cli-homes @ {worktree}"
    )
    assert calls[3].startswith("systemctl --user restart ge-dataset-orchestrator @ ")
    assert [call for call in calls if " restart " in call] == calls[3:4]


def test_a_later_release_moves_the_worktree_and_leaves_the_dev_checkout(
    beast: Beast,
) -> None:
    root: Path = beast["root"]
    first, second = beast["commits"]
    checkout_head = _git(root / "checkout", "rev-parse", "HEAD")

    assert _release(beast, first).returncode == 0
    done = _release(beast, second)

    assert done.returncode == 0, done.stderr
    assert _git(root / "ge-release", "rev-parse", "HEAD") == second
    assert _git(root / "checkout", "rev-parse", "HEAD") == checkout_head


def test_anything_but_a_full_sha_is_refused_before_git_runs(
    beast: Beast,
) -> None:
    root: Path = beast["root"]

    done = _release(beast, "main")

    assert done.returncode == 2
    assert not (root / "ge-release").exists()


def test_an_orchestrator_that_crash_loops_after_restart_fails_the_release(
    beast: Beast,
) -> None:
    """PR 527 review: a Type=simple restart returns once the process spawns, so the
    release waits and checks that the unit stayed up without restarting."""
    beast["env"]["FAKE_CRASHLOOP"] = "1"

    done = _release(beast, beast["commits"][0])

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


# Statuses, newest first, of a release that a later success in the environment retired,
# as production returned them for Deployment 7692273900 on 2026-11-10.
RETIRED = [{"state": "inactive"}, {"state": "success"}, {"state": "in_progress"}]


def _retire(tmp_path: Path, number: int) -> None:
    """Give Deployment `number` the statuses GitHub leaves on a retired release."""
    repo = "repos/davidbzyk/general-environments"
    _api(tmp_path, f"{repo}/deployments/{number}/statuses", RETIRED)


def test_a_release_github_marked_inactive_still_counts_as_released(
    github: dict[str, str], tmp_path: Path
) -> None:
    """2026-11-10: GitHub set every release to `inactive`, and scanning all 762
    Deployments for a `success` timed out Deploy's 5-minute decide step."""
    _retire(tmp_path, 2)

    done = _last(github, "sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == NEW
    calls = (tmp_path / "api" / "calls").read_text().splitlines()
    statuses = [call for call in calls if "/statuses" in call]
    assert [call.split("/deployments/")[1].split("/")[0] for call in statuses] == [
        "3",
        "2",
    ]


def test_a_retired_newest_release_reads_as_succeeded(
    github: dict[str, str], tmp_path: Path
) -> None:
    """An `inactive` newest attempt had succeeded, so it must not read as failed."""
    _retire(tmp_path, 3)

    done = _last(github, "newest-state")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "success"


def test_state_reads_a_retired_deployment_as_succeeded(
    github: dict[str, str], tmp_path: Path
) -> None:
    """Migrate's pending scan reads each Deployment's status through this mode."""
    _retire(tmp_path, 2)

    done = _last(github, "state", "2")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "success"


def test_a_retired_migration_run_still_names_the_database_head(
    github: dict[str, str], tmp_path: Path
) -> None:
    """A migrate run's `inactive` also replaced a `success`, so it counts as applied."""
    _migrations(tmp_path, [(21, "a" * 40, "success"), (20, "b" * 40, "success")])
    _retire(tmp_path, 21)

    done = _last(github, "schema-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "a" * 40


def test_newest_sha_is_the_latest_release_attempts_even_when_it_failed(
    github: dict[str, str],
) -> None:
    """#532 review: a failed newer release may already have moved the VM."""
    done = _last(github, "newest-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == FAILED


def test_pending_args_ask_for_a_retry_after_a_failed_attempt(
    github: dict[str, str],
) -> None:
    """Deploy and Migrate's preflight both pass these to deploy_decide.py pending: a
    failed newest attempt (a rollback can move the VM, then fail) is released again."""
    done = _last(github, "pending-args")

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [f"--since={NEW}", "--retry"]


def test_pending_args_read_only_the_last_release_after_a_success(
    github: dict[str, str], tmp_path: Path
) -> None:
    """Once the newest attempt succeeded (GitHub retired it), it is the last release
    and no retry is asked for."""
    _retire(tmp_path, 3)

    done = _last(github, "pending-args")

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [f"--since={FAILED}"]


def test_pending_args_name_no_release_when_none_is_on_record(tmp_path: Path) -> None:
    env = _github(tmp_path)
    _api(tmp_path, "repos/davidbzyk/general-environments/deployments", [])

    done = _last(env, "pending-args")

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["--since="]


def test_a_runner_without_a_session_still_reaches_the_user_bus(
    beast: Beast,
) -> None:
    """The Actions runner is a system service: no XDG_RUNTIME_DIR, so `systemctl --user`
    finds no bus unless release.sh points it at the lingering user's runtime dir."""
    env = dict(beast["env"])
    env.pop("XDG_RUNTIME_DIR", None)
    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    commits = beast["commits"]
    done = subprocess.run(
        ["bash", str(BEAST_RELEASE), commits[-1]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    seen = set(Path(f"{env['FAKE_LOG']}.xdg").read_text().split())
    assert seen == {f"/run/user/{os.getuid()}"}


def test_a_worktree_made_by_hand_gets_the_env_link(beast: Beast) -> None:
    """PR 527 review: the runbook's manual `git worktree add` leaves no .env, and the
    orchestrator reads its base settings from there."""
    root: Path = beast["root"]
    first, second = beast["commits"]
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


def test_a_hand_written_env_in_the_worktree_is_kept(beast: Beast) -> None:
    root: Path = beast["root"]
    first, second = beast["commits"]
    worktree = root / "ge-release"
    _git(root / "checkout", "worktree", "add", "-q", "--detach", str(worktree), first)
    (worktree / ".env").write_text("GE_API_DATABASE_URL=beast\n")

    done = _release(beast, second)

    assert done.returncode == 0, done.stderr
    assert not (worktree / ".env").is_symlink()
    assert (worktree / ".env").read_text() == "GE_API_DATABASE_URL=beast\n"


def test_a_rollback_to_a_release_without_the_healer_still_restarts(
    beast: Beast,
) -> None:
    """Review P2: a rollback releases a commit older than the healer's units; linking
    them there would fail, so the orchestrator still moves and the timer is removed."""
    root: Path = beast["root"]
    first = beast["commits"][0]
    origin = root / "origin"
    units = origin / "infra" / "beast"
    units.mkdir(parents=True)
    for name in ("ge-release-healer.service", "ge-release-healer.timer"):
        (units / name).write_text("[Unit]\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "healer")
    healer = _git(origin, "rev-parse", "HEAD")

    assert _release(beast, healer).returncode == 0
    log = root / "tools.log"
    # A release that carries the service links it without enabling a timer.
    linked = f"{root}/ge-release/infra/beast/ge-release-healer"
    installed = [call.split(" @ ")[0] for call in log.read_text().splitlines()]
    assert installed[-2:] == [
        f"systemctl --user link {linked}.service",
        "systemctl --user daemon-reload",
    ]
    assert not any("enable --now ge-release-healer.timer" in call for call in installed)
    units_dir = root / "config" / "systemd" / "user"
    (units_dir / "ge-release-healer.timer").symlink_to(f"{linked}.timer")
    env: dict[str, str] = beast["env"]
    env["FAKE_TIMER_ACTIVE"] = "1"
    log.write_text("")
    rolled_back = _release(beast, first)

    assert rolled_back.returncode == 0, rolled_back.stderr
    calls = [call.split(" @ ")[0] for call in log.read_text().splitlines()]
    assert [call for call in calls if " link " in call] == []
    assert "systemctl --user restart ge-dataset-orchestrator" in calls
    # Codex review: the timer it can no longer run is stopped and unlinked.
    assert "systemctl --user stop ge-release-healer.timer" in calls
    assert "systemctl --user disable ge-release-healer.timer" in calls
    stop = calls.index("systemctl --user stop ge-release-healer.timer")
    disable = calls.index("systemctl --user disable ge-release-healer.timer")
    restart = calls.index("systemctl --user restart ge-dataset-orchestrator")
    assert stop < disable < restart
    assert calls[-1] == "systemctl --user daemon-reload"
    assert not (
        root / "config" / "systemd" / "user" / "ge-release-healer.timer"
    ).exists()
    assert not (units_dir / "ge-release-healer.service").is_symlink()


def _bash_version(bash: str) -> str | None:
    """The major.minor of this bash, or None when it will not run."""
    try:
        version = subprocess.run(
            [bash, "-c", 'printf "%s.%s" "${BASH_VERSINFO[0]}" "${BASH_VERSINFO[1]}"'],
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if version.returncode != 0:
        return None
    return version.stdout.strip()


def _bash_32_candidates() -> tuple[str, ...]:
    """Bash executables that might be 3.2.
    /bin/bash is first; a copy elsewhere still counts."""
    ordered = ["/bin/bash", "/usr/local/bin/bash", "/opt/homebrew/bin/bash"]
    found = shutil.which("bash")
    if found is not None and found not in ordered:
        ordered.append(found)
    return tuple(ordered)


def _bash_32() -> str:
    """A bash 3.2 for the listing regression.
    No 3.2 skips that case; a newer bash must not run it."""
    for bash in _bash_32_candidates():
        if _bash_version(bash) == "3.2":
            return bash
    pytest.skip("bash 3.2 is not installed")


def _fake_bash(path: Path, version: str) -> None:
    """A bash stand-in that reports one version.
    It ignores the script it was asked to run."""
    path.write_text(f"#!/bin/sh\nprintf '%s' '{version}'\n")
    path.chmod(0o755)


def test_a_missing_bash_32_skips_the_listing_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No bash 3.2 skips this case instead of failing the file.
    The other tests never call this helper."""
    newer = tmp_path / "bash"
    _fake_bash(newer, "5.2")
    monkeypatch.setattr(
        sys.modules[__name__], "_bash_32_candidates", lambda: (str(newer),)
    )

    with pytest.raises(pytest.skip.Exception, match="bash 3.2 is not installed"):
        _bash_32()


def test_bash_32_is_taken_from_wherever_it_is_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bash 3.2 later in the list runs the case.
    The host /bin/bash is not the only place it can live."""
    newer = tmp_path / "new"
    older = tmp_path / "old"
    _fake_bash(newer, "5.2")
    _fake_bash(older, "3.2")
    monkeypatch.setattr(
        sys.modules[__name__],
        "_bash_32_candidates",
        lambda: (str(newer), str(older)),
    )

    assert _bash_32() == str(older)


def test_a_failed_listing_aborts_instead_of_reading_as_nothing_open(
    beast: Beast,
) -> None:
    """A failed read inside the listing aborts on bash 3.2.
    The TLS read must run, and a startup option error is not that abort."""
    root: Path = beast["root"]
    reached = root / "tls-ca-read"
    sed = root / "bin" / "sed"
    sed.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *TLS_CA_FILE* ]]; then\n'
        '  printf reached >"$GE_TLS_READ"\n'
        "  exit 2\n"
        "fi\n"
        'exec /usr/bin/sed "$@"\n'
    )
    sed.chmod(0o755)
    env = dict(beast["env"])
    env["GE_TLS_READ"] = str(reached)
    done = subprocess.run(
        [_bash_32(), str(BEAST_RELEASE), "--apply"],
        env=env,
        capture_output=True,
        text=True,
    )

    assert reached.is_file(), done.stdout + done.stderr
    assert done.returncode != 0, done.stdout + done.stderr
    assert "inherit_errexit" not in done.stdout + done.stderr


# Review note (STA-198), finding shown invalid: no rule caps a test file's length
# (test_gcp_batch_runner.py runs 9,765 lines), and the cases below exercise
# last-release.sh, so they stay with its other tests.
# A `gh` that answers the `sha` lookup from canned text, failing its first call once.
CANNED_GH = """#!/usr/bin/env bash
if [[ ! -f "$STATE/blipped" ]]; then
  touch "$STATE/blipped"; echo "error connecting to api.github.com" >&2; exit 1
fi
case "$*" in *statuses*) echo success ;; *) echo "2:$NEW" ;; esac
"""


@pytest.fixture(scope="module")
def lookup_gh_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The `sha` lookup's canned `gh`, written once for the module."""
    return write_stub_dir(tmp_path_factory.mktemp("lookup"), "gh", CANNED_GH)


def test_a_network_blip_on_a_lookup_is_retried_not_failed(
    tmp_path: Path, lookup_gh_dir: Path
) -> None:
    """Deploy 46799254696 attempt 2 died on one `error connecting to api.github.com`
    in the skip check's lookup; the lookup now reads again and answers."""
    env = {
        **os.environ,
        "PATH": f"{lookup_gh_dir}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "davidbzyk/general-environments",
        "STATE": str(tmp_path),
        "NEW": NEW,
    }

    done = _last(env, "sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == NEW
    assert "::warning title=Network retry::gh failed on 'error connecting to'" in (
        done.stderr
    )


# A `gh` for a failed release's digest: Deployment 3 fails at $FAILED, blips once, then
# gives $RECORDED or a 404; Deployment 4 succeeded later at $LATER with a billing job.
CANNED_HEAD_GH = """#!/usr/bin/env bash
case "$*" in
  *deployments/3/statuses*) echo failure ;;
  *deployments/4/statuses*) echo success ;;
  *deployments/3*)
    if [[ ! -f "$STATE/blipped" ]]; then
      touch "$STATE/blipped"; echo "error connecting to api.github.com" >&2; exit 1
    fi
    [[ -n "$RECORDED" ]] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
    echo "$RECORDED" ;;
  *join*) printf 'head-r\\tbilling\\n' ;;
  *deployments/4*) echo '{"billing_job": "billing"}' ;;
  *) printf '4:%s\\n3:%s\\n' "$LATER" "$FAILED" ;;
esac
"""


@pytest.fixture(scope="module")
def head_gh_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The `commit_head` test's canned `gh`, written once for the module."""
    return write_stub_dir(tmp_path_factory.mktemp("head"), "gh", CANNED_HEAD_GH)


RETRY_NOTICE = "::warning title=Network retry::gh failed on 'error connecting to'"


def _digest(
    tmp_path: Path, head_gh_dir: Path, recorded: str
) -> subprocess.CompletedProcess[str]:
    """Run `billing-digest` for a failed release whose head read blips once."""
    env = {
        **os.environ,
        "PATH": f"{head_gh_dir}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "davidbzyk/general-environments",
        "STATE": str(tmp_path),
        "RECORDED": recorded,
        "FAILED": FAILED,
        "LATER": "4" * 40,
    }
    return _last(env, "billing-digest", FAILED)


def test_a_head_read_that_recovers_from_a_blip_finds_the_later_digest(
    tmp_path: Path, head_gh_dir: Path
) -> None:
    """The retried read yields head-r, not its retry notice, so the later success of
    that head supplies the digest, and the notice still reaches the log."""
    done = _digest(tmp_path, head_gh_dir, "head-r")

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"billing_job": "billing"}
    assert RETRY_NOTICE in done.stderr


def test_a_404_head_read_after_a_blip_is_no_release_not_a_lookup_error(
    tmp_path: Path, head_gh_dir: Path
) -> None:
    """A 404 on the retried read means no head was recorded: the command says no
    release exists, not that the read failed, and the notice still reaches the log."""
    done = _digest(tmp_path, head_gh_dir, "")

    assert done.returncode == 1
    assert done.stdout == ""
    assert "last-release: no successful production release for" in done.stderr
    assert RETRY_NOTICE in done.stderr


def test_same_public_migration_returns_its_exact_schema_and_release(
    tmp_path: Path, github: dict[str, str]
) -> None:
    """A second migration on the same public SHA changes the billing identity."""
    repo = f"repos/{github['GITHUB_REPOSITORY']}"
    _api(tmp_path, f"{repo}/deployments/21/statuses", [{"state": "success"}])
    for revision, head in [(1, "aa"), (2, "aa,bb")]:
        _api(
            tmp_path,
            f"{repo}/deployments",
            [
                {
                    "id": 21,
                    "sha": NEW,
                    "environment": "production",
                    "task": "database-migration",
                    "payload": {
                        "public_commit": NEW,
                        "private_commit": str(revision) * 40,
                        "release_id": f"88-{revision}",
                        "alembic_head": head,
                    },
                }
            ],
        )
        result = _last(github, "schema-sha")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"{NEW}:88-{revision}:{head}"
