import json
import os
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_release_helpers_script import FAKE_GH, LAST_RELEASE

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/migrate-database.yml"


def workflow() -> dict[str, Any]:
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_a_pause_holds_the_tick_but_not_the_owners_dispatch() -> None:
    """Every event needs the owner's actor, a tick's being its cron line's last editor;
    a tick or a release obeys the pause, and a dispatch runs through it (ADR-0028)."""
    pending = workflow()["jobs"]["pending"]
    assert pending["if"] == (
        "github.ref == 'refs/heads/main' && github.run_attempt == 1 "
        "&& github.actor_id == '130847618' "
        "&& (github.event_name == 'workflow_dispatch' "
        "|| (github.event_name == 'schedule' && vars.DEPLOY_PAUSED != 'true') "
        "|| (github.event.workflow_run.conclusion == 'success' "
        "&& github.event.workflow_run.event == 'release' "
        "&& vars.DEPLOY_PAUSED != 'true'))"
    )


def test_the_migrators_identity_admits_every_event_the_workflow_runs_on() -> None:
    """The trust policy admits a `schedule` tick, and every event, a tick included,
    needs the owner's actor and this workflow on main."""
    provider = (ROOT / "infra/control-plane/dev/github_migrations.tf").read_text()
    assert (
        "\"assertion.event_name in ['workflow_dispatch', 'workflow_run', 'schedule']\""
        in provider
    )
    assert (
        "\"assertion.actor_id == '${var.github_migration_approver_id}'\",\n" in provider
    )
    assert "assertion.event_name == 'schedule'" not in provider
    assert (
        "assertion.workflow_ref == '${var.github_repository}/.github/workflows/"
        "migrate-database.yml@refs/heads/main'" in provider
    )


def test_migration_runs_on_a_tick_the_owner_dispatch_or_a_release() -> None:
    """ADR-0028: an hourly tick, an owner dispatch and a published release migrate,
    not a merge; `pending` starts the migrate job only for an unapplied migration."""
    config = workflow()
    assert config["on"] == {
        "workflow_dispatch": "",
        # Every hour, away from the hour because GitHub starts a cron late.
        "schedule": [{"cron": "23 * * * *"}],
        # No branch filter: a release run's head_branch is its tag, never main.
        "workflow_run": {"workflows": ["Release"], "types": ["completed"]},
    }
    pending = config["jobs"]["pending"]
    assert "environment" not in pending
    check = pending["steps"][-1]["run"]
    # Codex r2: scan deployment records, never one jobs request per no-op run.
    assert (
        'gh api --paginate "repos/${GITHUB_REPOSITORY}/deployments?environment='
        "production&task=database-migration" in check
    )
    assert '"$state" = success' in check
    assert "actions/runs/" not in check
    assert config["permissions"]["deployments"] == "read"
    assert 'git diff --name-only "${applied}...${TESTED_SHA}"' in check
    assert "services/api/migrations/versions" in check
    job = config["jobs"]["migrate"]
    assert job["needs"] == "pending"
    assert job["if"] == "needs.pending.outputs.migrate == 'true'"
    assert job["environment"] == "database-migration-dev"
    assert job["env"]["MIGRATION_SHA"] == "${{ needs.pending.outputs.commit }}"
    assert "timeout-minutes" not in job
    first = job["steps"][0]
    assert first["name"] == "Require the configured migration environment"
    assert 'test "$APPROVAL_GATE" = configured' in first["run"]
    assert (
        'test "$GCP_CLOUD_SQL_INSTANCE" = '
        "general-envs-poc-20260824:us-east1:ge-dev-pg" in first["run"]
    )
    assert 'test "$GE_DATABASE_NAME" = ge' in first["run"]
    assert job["concurrency"]["cancel-in-progress"] == "false"


def test_migration_uses_keyless_migrator_identity_and_exact_tested_sha() -> None:
    config = workflow()
    assert config["permissions"] == {
        "actions": "read",
        "contents": "read",
        "deployments": "read",
    }
    job = config["jobs"]["migrate"]
    assert job["permissions"] == {
        "actions": "read",
        "contents": "read",
        "deployments": "write",
        "id-token": "write",
    }
    steps = {step.get("name", step.get("uses")): step for step in job["steps"]}
    checkout = steps["actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"]
    assert checkout["with"]["ref"] == "${{ env.MIGRATION_SHA }}"
    assert checkout["with"]["persist-credentials"] == "false"
    # test_migration_head_guard.py runs the guard itself against a fake GitHub.
    guard = (
        '"$GITHUB_WORKSPACE/.migration-guard/infra/main-vm/require-migration-head.sh"'
    )
    for name in (
        "Require main's migrations and successful CI before setup",
        "Require main's migrations and successful CI before authentication",
        "Require main's migrations and successful CI before upgrading",
    ):
        assert steps[name]["run"].strip() == guard
        assert steps[name]["env"]["GH_TOKEN"] == "${{ github.token }}"
    auth = steps["google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"]
    assert auth["with"] == {
        "workload_identity_provider": "${{ env.GCP_WORKLOAD_IDENTITY_PROVIDER }}",
        "service_account": "${{ env.GCP_MIGRATOR_SERVICE_ACCOUNT }}",
    }
    assert "GE_MIGRATE_DATABASE_URL" in steps["Build the migrator database URL"]["run"]
    migrate = steps["Upgrade and verify the database"]
    for scope in (config, job, migrate):
        assert {"GH_TOKEN", "GITHUB_TOKEN"}.isdisjoint(scope.get("env", {}))
    names = [step.get("name", step.get("uses")) for step in job["steps"]]
    assert names[names.index("Upgrade and verify the database") - 1] == (
        "Require main's migrations and successful CI before upgrading"
    )
    assert names.index(
        "Require main's migrations and successful CI before setup"
    ) < names.index("Authenticate to the private Harbor fork")
    assert names.index(
        "Require main's migrations and successful CI before authentication"
    ) < names.index(
        "google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"
    )


def test_the_guard_runs_from_the_workflows_commit_not_the_one_it_judges() -> None:
    steps = workflow()["jobs"]["migrate"]["steps"]
    names = [step.get("name", step.get("uses")) for step in steps]
    trusted = "Check out the migration guard from the workflow's commit"
    (step,) = [s for s in steps if s.get("name") == trusted]
    assert step["with"]["ref"] == "${{ github.workflow_sha }}"
    assert step["with"]["path"] == ".migration-guard"
    assert step["with"]["persist-credentials"] == "false"
    # The guard calls the retry helper, which a one-file checkout would leave behind.
    assert step["with"]["sparse-checkout"].split() == [
        "infra/main-vm/require-migration-head.sh",
        "scripts/retry_network.sh",
    ]
    assert names.index(trusted) < names.index(
        "Require main's migrations and successful CI before setup"
    )
    for s in steps:
        assert "$GITHUB_WORKSPACE/infra/main-vm/require-migration-head.sh" not in s.get(
            "run", ""
        )


def test_migration_pins_proxy_and_verifies_repository_head() -> None:
    config = workflow()
    steps = {
        step.get("name", step.get("uses")): step
        for step in config["jobs"]["migrate"]["steps"]
    }
    proxy = steps["Install the pinned Cloud SQL Auth Proxy"]
    assert proxy["env"] == {
        "PROXY_SHA256": (
            "091a9a12eddab6c028b6c563a4f2dacd067e8f7689c25a3fb4afce397e1f0c60"
        ),
        "PROXY_VERSION": "2.25.0",
    }
    start_proxy = steps["Start the migrator proxy"]["run"]
    assert 'kill -0 "$proxy_pid"' in start_proxy
    assert 'connect_ex(("127.0.0.1", 5432))' in start_proxy
    migrate = steps["Upgrade and verify the database"]["run"]
    assert "scripts/migrate.py" in migrate
    assert "scripts/migrations_report.py" in migrate
    assert "| grep -E" in migrate


@pytest.mark.parametrize(
    ("tail", "verified"),
    [
        ("295 migrations, head d34b2c464a82, 0 pending", True),
        ("553 migrations, heads b6f2c8d41a90,e71d462b0f5c, 0 pending", True),
        ("295 migrations, head d34b2c464a82, 1 pending", False),
        ("553 migrations, heads b6f2c8d41a90,e71d462b0f5c, 1 pending", False),
        ("295 migrations, head d34b2c464a82", False),
    ],
)
def test_a_migration_run_verifies_from_the_report_not_the_code(
    tmp_path: Path, tail: str, verified: bool
) -> None:
    """PR 1598 review: a queued run may check out code older than its workflow, which
    names its head another way; the report's single head with none pending is it."""
    steps = workflow()["jobs"]["migrate"]["steps"]
    run = next(s for s in steps if s.get("name") == "Upgrade and verify the database")
    assert "ge_api.db.schema_revision" not in run["run"]
    check = next(line for line in run["run"].splitlines() if "| grep -E" in line)
    report = f"  1  applied  a1  a1.py  first\n{tail}"
    done = subprocess.run(
        ["bash", "-c", f"set -euo pipefail; report={shlex.quote(report)}\n{check}"],
        capture_output=True,
        text=True,
    )
    assert (done.returncode == 0) is verified


REPO = "repos/davidbzyk/general-environments"


@pytest.fixture
def main(tmp_path: Path) -> Path:
    """A main with an applied commit, then a docs commit and a migration commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "t@example.com"),
        ("config", "user.name", "t"),
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    for tag, path in (
        ("applied", "README.md"),
        ("docs", "okf/runbooks/x.md"),
        ("migration", "services/api/migrations/versions/0002_x.py"),
    ):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(f"{tag}\n")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", tag], check=True)
        subprocess.run(["git", "-C", str(repo), "tag", tag], check=True)
    return repo


def _sha(repo: Path, tag: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", tag],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _decide(
    tmp_path: Path,
    repo: Path,
    event: str,
    head: str,
    runs: Sequence[tuple[str, str] | tuple[str, str, str, str]],
) -> str:
    """Run `pending`'s script as Actions would, over Deployments newest first as
    (commit, state) or (commit, state, environment, task) tuples."""
    api = tmp_path / "api"
    api.mkdir(exist_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    script = repo / "infra" / "main-vm" / "last-release.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(LAST_RELEASE, script)
    helper = repo / "scripts" / "retry_network.sh"
    helper.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts" / "retry_network.sh", helper)
    listed = [
        {
            "id": len(runs) - i,
            "sha": entry[0],
            "environment": entry[2] if len(entry) == 4 else "production",
            "task": entry[3] if len(entry) == 4 else "database-migration",
        }
        for i, entry in enumerate(runs)
    ]
    (api / f"{REPO.replace('/', '_')}_deployments.json").write_text(json.dumps(listed))
    for deployment, entry in zip(listed, runs, strict=True):
        name = f"{REPO}/deployments/{deployment['id']}/statuses".replace("/", "_")
        (api / f"{name}.json").write_text(json.dumps([{"state": entry[1]}]))
    output = tmp_path / "output"
    output.write_text("")
    (check,) = [
        s for s in workflow()["jobs"]["pending"]["steps"] if s.get("id") == "check"
    ]
    done = subprocess.run(
        ["bash", "-c", check["run"]],
        cwd=repo,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_API": str(api),
            "GITHUB_REPOSITORY": "davidbzyk/general-environments",
            "GITHUB_OUTPUT": str(output),
            # The event name, which the decision must not depend on.
            "EVENT": event,
            "TESTED_SHA": _sha(repo, head),
        },
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return output.read_text().strip()


@pytest.mark.parametrize("event", ["workflow_dispatch", "workflow_run"])
def test_a_hand_deploy_decides_like_a_merge(
    tmp_path: Path, main: Path, event: str
) -> None:
    """Principal, 2026-09-29: a dispatched Migrate with nothing pending needs no
    approval, so Deploy follows it without a click; one with a migration migrates."""
    applied = [(_sha(main, "applied"), "success")]

    assert _decide(tmp_path, main, event, "docs", applied) == "migrate=false"
    assert _decide(tmp_path, main, event, "migration", applied) == "migrate=true"


@pytest.mark.parametrize("event", ["workflow_dispatch", "workflow_run"])
def test_a_failed_run_never_counts_as_applied(
    tmp_path: Path, main: Path, event: str
) -> None:
    runs = [(_sha(main, "migration"), "failure"), (_sha(main, "applied"), "success")]

    assert _decide(tmp_path, main, event, "migration", runs) == "migrate=true"


def test_pending_reads_each_status_through_last_release() -> None:
    """Pre-push review: which statuses count as applied is stated once, in
    last-release.sh's `state_of`, so the scan cannot drift from Deploy's reading."""
    pending_runs = "\n".join(
        step.get("run", "") for step in workflow()["jobs"]["pending"]["steps"]
    )
    assert "infra/main-vm/last-release.sh state " in pending_runs
    assert "/statuses" not in pending_runs


@pytest.mark.parametrize("event", ["workflow_dispatch", "workflow_run"])
def test_a_run_github_marked_inactive_still_counts_as_applied(
    tmp_path: Path, main: Path, event: str
) -> None:
    """2026-11-10: GitHub writes `inactive` only over a `success`, when a later success
    in the environment retires it, so a retired run is still the applied one."""
    # Review (pre-push), shown not a defect: the scan asks for `statuses?per_page=1`,
    # which production answers with the newest status alone, as this fixture writes.
    applied = [(_sha(main, "applied"), "inactive")]

    assert _decide(tmp_path, main, event, "docs", applied) == "migrate=false"


@pytest.mark.parametrize("event", ["workflow_dispatch", "workflow_run"])
def test_a_failed_newest_run_migrates_even_with_nothing_pending(
    tmp_path: Path, main: Path, event: str
) -> None:
    """last-release.sh schema-sha holds every release after a failed newest run, so a
    run with nothing pending must still migrate or releases would wait forever."""
    runs = [(_sha(main, "applied"), "failure"), (_sha(main, "applied"), "success")]

    assert _decide(tmp_path, main, event, "docs", runs) == "migrate=true"


def test_pending_ignores_actions_deploy_and_release_records_on_mains_tip(
    tmp_path: Path, main: Path
) -> None:
    """STA-245: Actions' task=deploy on main's tip and Deploy's release tasks must not
    mask the last task=database-migration record, so a later migration still runs."""
    runs = [
        (_sha(main, "migration"), "success", "database-migration-dev", "deploy"),
        (_sha(main, "migration"), "success", "production", "main-vm-release"),
        (_sha(main, "applied"), "success", "production", "database-migration"),
    ]

    assert _decide(tmp_path, main, "workflow_run", "migration", runs) == "migrate=true"


def test_first_run_after_merge_migrates_without_legacy_fallback(
    tmp_path: Path, main: Path
) -> None:
    """STA-245 cutover: with only legacy task=deploy and release records (no explicit
    database-migration yet), pending runs Alembic idempotently and seeds the record."""
    runs = [
        (_sha(main, "docs"), "success", "database-migration-dev", "deploy"),
        (_sha(main, "docs"), "success", "production", "main-vm-release"),
    ]

    assert _decide(tmp_path, main, "workflow_run", "docs", runs) == "migrate=true"


def test_migrate_opens_and_closes_explicit_production_deployment_on_migration_sha(
    tmp_path: Path,
) -> None:
    """STA-245: migrate opens a production Deployment on MIGRATION_SHA and posts its
    always() outcome, only after the first guard, so a refusal records nothing."""
    steps = workflow()["jobs"]["migrate"]["steps"]
    names = [step.get("name", step.get("uses")) for step in steps]
    open_step = next(s for s in steps if s.get("name") == "Open the Deployment")
    record_step = next(s for s in steps if s.get("name") == "Record the outcome")

    guard = "Require main's migrations and successful CI before"
    assert (
        names.index("Check out the migration guard from the workflow's commit")
        < names.index(f"{guard} setup")
        < names.index("Open the Deployment")
        < names.index(f"{guard} authentication")
    )
    assert names.index("Stop the migrator proxy") < names.index("Record the outcome")
    assert record_step["if"] == "always() && env.DEPLOYMENT_ID != ''"
    assert (
        record_step["env"]["OUTCOME"]
        == "${{ job.status == 'success' && 'success' || 'failure' }}"
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"
    payload_file = tmp_path / "payload.json"
    (bin_dir / "gh").write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> {shlex.quote(str(log))}
if [[ " $* " == *" --input - "* ]]; then
  cat > {shlex.quote(str(payload_file))}
  echo "99"
fi
"""
    )
    (bin_dir / "gh").chmod(0o755)
    workspace = tmp_path / "workspace"
    helper = workspace / ".migration-guard" / "scripts" / "retry_network.sh"
    helper.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "retry_network.sh", helper)
    github_env = tmp_path / "github_env"
    github_env.write_text("")
    migration_sha = "a" * 40
    tip_sha = "b" * 40
    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_WORKSPACE": str(workspace),
        "GITHUB_REPOSITORY": "davidbzyk/general-environments",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_RUN_ID": "12345",
        "GITHUB_ENV": str(github_env),
        "GITHUB_SHA": tip_sha,
        "MIGRATION_SHA": migration_sha,
    }

    opened = subprocess.run(
        ["bash", "-c", open_step["run"]],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert opened.returncode == 0, opened.stderr
    assert json.loads(payload_file.read_text()) == {
        "ref": migration_sha,
        "environment": "production",
        "task": "database-migration",
        "auto_merge": False,
        "required_contexts": [],
        "description": "Database migration",
    }
    assert github_env.read_text().strip() == "DEPLOYMENT_ID=99"

    for outcome in ("success", "failure"):
        recorded = subprocess.run(
            ["bash", "-c", record_step["run"]],
            env={**base_env, "DEPLOYMENT_ID": "99", "OUTCOME": outcome},
            capture_output=True,
            text=True,
            check=False,
        )
        assert recorded.returncode == 0, recorded.stderr

    calls = log.read_text().splitlines()
    assert calls == [
        "api repos/davidbzyk/general-environments/deployments --input - --jq .id",
        (
            "api repos/davidbzyk/general-environments/deployments/99/statuses "
            "-f state=in_progress"
        ),
        (
            "api repos/davidbzyk/general-environments/deployments/99/statuses "
            "-f state=success "
            "-f log_url=https://github.com/davidbzyk/general-environments/actions/runs/12345"
        ),
        (
            "api repos/davidbzyk/general-environments/deployments/99/statuses "
            "-f state=failure "
            "-f log_url=https://github.com/davidbzyk/general-environments/actions/runs/12345"
        ),
    ]


PREFLIGHT = "Refuse a commit off main or without a built image"
#: The preflight's own reads answer from the test; the real last-release.sh's
#: Deployments reads go to FAKE_GH, which serves the releases the test recorded.
#: RUNS_<sha> answers for one commit's Build runs, and `error` fails that read.
STUB_GH = """#!/usr/bin/env bash
echo "$*" >> "$GH_LOG"
case "$*" in
  "api repos/"*/compare/*) echo "$COMPARE" ;;
  "api --paginate repos/"*/actions/workflows/*)
    sha="$*"; sha="${sha#*head_sha=}"; runs="RUNS_${sha%%&*}"
    ids="${!runs-$RUN_IDS}"
    [ "$ids" != error ] || { echo "HTTP 403: rate limited" >&2; exit 1; }
    printf '%s\\n' $ids ;;
  "run view "*) eval "echo \\"\\$BUILT_$3\\"" ;;
  *) exec "$(dirname "$0")/fake-gh" "$@" ;;
esac
"""
BUILD_JOB = '[.jobs[] | select(.name == "build") | .conclusion][0] // ""'


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, path: str) -> str:
    """Commit a change to `path` and return the new commit's SHA."""
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{path}\n")
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", path)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def release_repo(tmp_path: Path) -> dict[str, str]:
    """A checkout like the preflight's: the real deploy_decide.py, retry helper and
    last-release.sh, and main as a release, then an infra-only commit, then an app
    commit on top of it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    for name in ("deploy_decide.py", "retry_network.sh"):
        (repo / "scripts").mkdir(exist_ok=True)
        shutil.copy2(ROOT / "scripts" / name, repo / "scripts" / name)
    last = repo / "infra" / "main-vm" / "last-release.sh"
    last.parent.mkdir(parents=True)
    shutil.copy2(LAST_RELEASE, last)
    released = _commit(repo, "README.md")
    infra = _commit(repo, "infra/control-plane/dev/main.tf")
    app = _commit(repo, "services/api/src/ge_api/main.py")
    return {"cwd": str(repo), "released": released, "infra": infra, "app": app}


def _preflight(
    tmp_path: Path,
    cwd: Path = ROOT,
    releases: Sequence[tuple[str, str]] = (),
    **answers: str,
) -> subprocess.CompletedProcess:
    """Run the release preflight as Actions would, `gh` answering from `answers`, and
    Deploy's production releases, newest first as (commit, state), from `releases`."""
    (step,) = [
        s for s in workflow()["jobs"]["pending"]["steps"] if s.get("name") == PREFLIGHT
    ]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, text in (("gh", STUB_GH), ("fake-gh", FAKE_GH)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    api = tmp_path / "api"
    api.mkdir(exist_ok=True)
    listed = [
        {
            "id": len(releases) - i,
            "sha": sha,
            "environment": "production",
            "task": "main-vm-release",
        }
        for i, (sha, _) in enumerate(releases)
    ]
    (api / f"{REPO.replace('/', '_')}_deployments.json").write_text(json.dumps(listed))
    for deployment, (_, state) in zip(listed, releases, strict=True):
        name = f"{REPO}/deployments/{deployment['id']}/statuses".replace("/", "_")
        (api / f"{name}.json").write_text(json.dumps([{"state": state}]))
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GH_LOG": str(tmp_path / "gh.log"),
        "FAKE_API": str(api),
        "GITHUB_REPOSITORY": "davidbzyk/general-environments",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "RUNNER_TEMP": str(tmp_path),
        "EVENT": "workflow_run",
        "SHA": "a" * 40,
        "COMPARE": "ahead",
        "RUN_IDS": "",
        **answers,
    }
    return subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


def test_the_build_preflight_runs_first_for_a_release_and_a_tick() -> None:
    """The preflight follows naming the commit and the hosted checkout of the
    workflow's own commit, with full history, that carries the retry helper and
    deploy_decide.py, and precedes every other step, so a refusal stops Migrate (and
    Deploy after it) before beast or the database, for a release and a tick alike."""
    steps = workflow()["jobs"]["pending"]["steps"]
    names = [s.get("name", s.get("uses", "")) for s in steps]
    preflight = names.index(PREFLIGHT)

    assert steps[0].get("id") == "commit"
    assert preflight == 2
    assert steps[1]["uses"].startswith("actions/checkout@")
    assert "ref" not in steps[1].get("with", {})
    assert steps[1]["with"]["fetch-depth"] == "0"
    assert steps[preflight]["if"] == "github.event_name != 'workflow_dispatch'"
    assert workflow()["jobs"]["pending"]["runs-on"] == "ubuntu-latest"


@pytest.mark.parametrize(
    ("answers", "refusal"),
    [
        ({"COMPARE": "diverged", "RUN_IDS": "7", "BUILT_7": "success"}, "not on main"),
        ({"COMPARE": "behind", "RUN_IDS": "7", "BUILT_7": "success"}, "not on main"),
        ({"RUN_IDS": ""}, "has no Build images run whose build job succeeded"),
        (
            {"RUN_IDS": "7 8", "BUILT_7": "failure", "BUILT_8": ""},
            "build job succeeded",
        ),
    ],
)
def test_the_release_preflight_refuses_an_off_main_or_unbuilt_commit(
    tmp_path: Path, answers: dict[str, Any], refusal: str
) -> None:
    """An off-main tag, or a commit with no successful Build images run or
    whose build job failed, is refused whether or not it carries a migration."""
    done = _preflight(tmp_path, **answers)

    assert done.returncode == 1
    assert refusal in done.stderr


@pytest.mark.parametrize("compare", ["ahead", "identical"])
def test_the_release_preflight_admits_a_built_main_commit(
    tmp_path: Path, compare: str
) -> None:
    """A commit on main (its tip or behind it) with a successful build job passes; the
    compare runs SHA...main and the Build lookup asks for SHA's runs on every page."""
    done = _preflight(
        tmp_path, COMPARE=compare, RUN_IDS="7 8", BUILT_7="failure", BUILT_8="success"
    )

    assert done.returncode == 0, done.stderr
    log = (tmp_path / "gh.log").read_text().splitlines()
    assert log[0].startswith(
        f"api repos/davidbzyk/general-environments/compare/{'a' * 40}...main"
    )
    # By commit, every page: no --limit, so an old built commit is still found.
    assert log[1] == (
        "api --paginate repos/davidbzyk/general-environments/actions/workflows/"
        f"build-images.yml/runs?head_sha={'a' * 40}&branch=main&status=success"
        "&per_page=100 --jq .workflow_runs[] | select(.display_title == "
        f'"Build images {"a" * 40}") | .id'
    )
    assert log[2:] == [
        f"run view 7 -R davidbzyk/general-environments --json jobs --jq {BUILD_JOB}",
        f"run view 8 -R davidbzyk/general-environments --json jobs --jq {BUILD_JOB}",
    ]


def test_the_release_preflight_admits_an_infra_only_release_whose_build_skipped(
    tmp_path: Path, release_repo: dict[str, str]
) -> None:
    """Build skips its build job when deploy_decide.py finds nothing the images
    carry changed since the last release; for an infra-only range that skip stands, so
    Deploy's terraform and gateway jobs can ship it."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        releases=[(release_repo["released"], "success")],
        SHA=release_repo["infra"],
        RUN_IDS="7",
        BUILT_7="skipped",
    )

    assert done.returncode == 0, done.stderr
    assert "needs no new images" in done.stdout
    assert "nothing deployable changed" in done.stderr


def test_the_release_preflight_refuses_a_skipped_build_while_images_were_needed(
    tmp_path: Path, release_repo: dict[str, str]
) -> None:
    """A build job skipped although the range changes what the images carry
    (a superseded run, say) leaves no image for the commit, so it is refused."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        releases=[(release_repo["released"], "success")],
        SHA=release_repo["app"],
        RUN_IDS="7",
        BUILT_7="skipped",
    )

    assert done.returncode == 1
    assert "skipped its build job, but Deploy would build it" in done.stderr
    assert "services/api/src/ge_api/main.py" in done.stderr


def test_the_release_preflight_refuses_a_skipped_build_after_a_failed_deploy(
    tmp_path: Path, release_repo: dict[str, str]
) -> None:
    """After a failed production attempt Deploy passes --retry and builds even an
    infra-only commit, but a skipped Build published no sidecar image for it, so the
    preflight reads the same arguments and refuses it."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        releases=[
            (release_repo["app"], "failure"),
            (release_repo["released"], "success"),
        ],
        SHA=release_repo["infra"],
        RUN_IDS="7",
        BUILT_7="skipped",
    )

    assert done.returncode == 1
    assert "skipped its build job, but Deploy would build it" in done.stderr
    assert "--retry" in done.stderr
    assert "the newest release attempt did not succeed" in done.stderr


def test_the_release_preflight_refuses_a_skipped_build_with_no_release_on_record(
    tmp_path: Path, release_repo: dict[str, str]
) -> None:
    """With no production release on record deploy_decide.py ships everything, so a
    skipped build job cannot stand for it."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        SHA=release_repo["infra"],
        RUN_IDS="7",
        BUILT_7="skipped",
    )

    assert done.returncode == 1
    assert "no successful production release on record" in done.stderr


def test_the_release_preflight_takes_a_built_run_over_a_skipped_one(
    tmp_path: Path, release_repo: dict[str, str]
) -> None:
    """A commit with a run whose build job succeeded passes without the range check."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        releases=[(release_repo["released"], "success")],
        SHA=release_repo["app"],
        RUN_IDS="7 8",
        BUILT_7="skipped",
        BUILT_8="success",
    )

    assert done.returncode == 0, done.stderr
    assert "needs no new images" not in done.stdout


@pytest.mark.parametrize(
    ("runs", "chosen", "run_id"),
    [
        ({"app": "8", "infra": "7"}, "app", "8"),
        ({"infra": "7"}, "infra", "7"),
        ({"app": "9", "infra": "7"}, "infra", "7"),
        ({"released": "6"}, "released", "6"),
    ],
    ids=["tip-built", "tip-building", "tip-superseded", "nothing-new-built"],
)
def test_a_tick_ships_the_newest_built_commit(
    tmp_path: Path,
    release_repo: dict[str, str],
    runs: dict[str, str],
    chosen: str,
    run_id: str,
) -> None:
    """A tip still building, or superseded before its images were built, no longer fails
    the tick: it ships the newest built commit and hands that commit to Deploy."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        releases=[(release_repo["released"], "success")],
        EVENT="schedule",
        SHA=release_repo["app"],
        BUILT_6="success",
        BUILT_7="success",
        BUILT_8="success",
        BUILT_9="skipped",
        **{f"RUNS_{release_repo[name]}": ids for name, ids in runs.items()},
    )

    assert done.returncode == 0, done.stderr
    sha = release_repo[chosen]
    assert (tmp_path / "output").read_text() == f"sha={sha}\nrun_id={run_id}\n"
    assert (tmp_path / "tick-commit").read_text() == f"{sha}\n"


def test_a_tick_never_ships_a_commit_older_than_the_last_release(
    tmp_path: Path, release_repo: dict[str, str]
) -> None:
    """The walk stops at the last release, so an older built commit is not taken."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        releases=[(release_repo["infra"], "success")],
        EVENT="schedule",
        SHA=release_repo["app"],
        BUILT_6="success",
        **{f"RUNS_{release_repo['released']}": "6"},
    )

    assert done.returncode == 1
    assert f"{release_repo['infra']} has no Build images run" in done.stderr
    assert not (tmp_path / "output").exists()


def test_a_tick_with_no_release_on_record_judges_only_the_tip(
    tmp_path: Path, release_repo: dict[str, str]
) -> None:
    """With no last release to stop at, the walk would read all of main's history."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        EVENT="schedule",
        SHA=release_repo["app"],
        BUILT_7="success",
        **{f"RUNS_{release_repo['infra']}": "7"},
    )

    assert done.returncode == 1
    assert f"{release_repo['app']} has no Build images run" in done.stderr
    assert f"head_sha={release_repo['infra']}" not in (tmp_path / "gh.log").read_text()


def test_a_tick_stops_when_a_build_lookup_fails(
    tmp_path: Path, release_repo: dict[str, str]
) -> None:
    """A failed GitHub read is not an unbuilt commit, so the tick takes no older one."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        releases=[(release_repo["released"], "success")],
        EVENT="schedule",
        SHA=release_repo["app"],
        BUILT_7="success",
        **{
            f"RUNS_{release_repo['app']}": "error",
            f"RUNS_{release_repo['infra']}": "7",
        },
    )

    assert done.returncode == 1
    assert "HTTP 403" in done.stderr
    assert not (tmp_path / "output").exists()


def test_an_unbuilt_release_is_refused_even_with_an_older_commit_built(
    tmp_path: Path, release_repo: dict[str, str]
) -> None:
    """Only a tick chooses its commit; a release ships the one it names or nothing."""
    done = _preflight(
        tmp_path,
        cwd=Path(release_repo["cwd"]),
        releases=[(release_repo["released"], "success")],
        SHA=release_repo["app"],
        BUILT_7="success",
        **{f"RUNS_{release_repo['infra']}": "7"},
    )

    assert done.returncode == 1
    assert f"{release_repo['app']} has no Build images run" in done.stderr


def test_deploy_and_the_preflight_read_one_set_of_pending_arguments() -> None:
    """Deploy and the preflight must agree on whether Deploy builds, so both
    take `deploy_decide.py pending`'s arguments from last-release.sh pending-args and
    neither works out the retry condition itself."""
    (preflight,) = [
        s for s in workflow()["jobs"]["pending"]["steps"] if s.get("name") == PREFLIGHT
    ]
    deploy = yaml.load(
        (ROOT / ".github/workflows/deploy.yml").read_text(), Loader=yaml.BaseLoader
    )
    (check,) = [s for s in deploy["jobs"]["pending"]["steps"] if s.get("id") == "check"]
    for run in (preflight["run"], check["run"]):
        assert "infra/main-vm/last-release.sh pending-args" in run
        assert "deploy_decide.py pending" in run
        assert '"${args[@]}" --head' in run
        assert "newest-state" not in run
        assert "!= success" not in run


def test_hosted_only_migration_triggers_migrate_while_hosted_docs_skip(
    tmp_path: Path, main: Path
) -> None:
    """When public has no migration diff, a hosted migration or Zero change migrates."""
    api = tmp_path / "api"
    api.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    script = main / "infra" / "main-vm" / "last-release.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(LAST_RELEASE, script)
    guard = main / "infra" / "main-vm" / "require-migration-head.sh"
    shutil.copy2(ROOT / "infra" / "main-vm" / "require-migration-head.sh", guard)
    guard.chmod(0o755)
    helper = main / "scripts" / "retry_network.sh"
    helper.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts" / "retry_network.sh", helper)
    hosted_old = "1" * 40
    hosted_new = "2" * 40
    listed = [
        {
            "id": 1,
            "sha": _sha(main, "applied"),
            "environment": "production",
            "task": "database-migration",
            "payload": {
                "public_commit": _sha(main, "applied"),
                "private_commit": hosted_old,
            },
        }
    ]
    (api / f"{REPO.replace('/', '_')}_deployments.json").write_text(json.dumps(listed))
    statuses = f"{REPO}/deployments/1/statuses".replace("/", "_")
    (api / f"{statuses}.json").write_text(json.dumps([{"state": "success"}]))
    hosted_compare = (
        "repos_standard-envs_standard-environments-cloud_compare_"
        f"{hosted_old}...{hosted_new}.json"
    )
    (check,) = [
        s for s in workflow()["jobs"]["pending"]["steps"] if s.get("id") == "check"
    ]

    def run_check(
        hosted_files: list[str], *, status: str = "ahead", renamed_from: str = ""
    ) -> str:
        """Run pending check with stubbed hosted compare files and status."""
        renamed = {"status": "renamed", "previous_filename": renamed_from}
        (api / hosted_compare).write_text(
            json.dumps(
                {
                    "status": status,
                    "files": [
                        {"filename": f, **(renamed if renamed_from else {})}
                        for f in hosted_files
                    ],
                }
            )
        )
        output = tmp_path / "output"
        output.write_text("")
        done = subprocess.run(
            ["bash", "-c", check["run"]],
            cwd=main,
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "FAKE_API": str(api),
                "GITHUB_REPOSITORY": "davidbzyk/general-environments",
                "GITHUB_OUTPUT": str(output),
                "TESTED_SHA": _sha(main, "docs"),
                "HOSTED_MIGRATION_SHA": hosted_new,
                "HOSTED_REPOSITORY": "standard-envs/standard-environments-cloud",
                "HOSTED_GH_TOKEN": "tok-hosted",
            },
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr
        return output.read_text().strip()

    assert run_check(["docs/migrations.md"]) == "migrate=false"
    assert run_check(["docs/migrations.md"], status="identical") == "migrate=false"
    assert run_check(["docs/migrations.md"], status="diverged") == "migrate=true"
    assert run_check(["docs/migrations.md"], status="behind") == "migrate=true"
    assert run_check(["hosted_web/features/sandbox/web/styles.css"]) == "migrate=false"
    assert run_check(["migrations/versions/20261222_new.py"]) == "migrate=true"
    assert run_check(["ge_hosted/features.toml"]) == "migrate=true"
    assert run_check(["hosted_web/features/x/zero/publication.ts"]) == "migrate=true"
    assert run_check([f"docs/f{i}.md" for i in range(300)]) == "migrate=true"
    assert run_check(["docs/new.md"], renamed_from="docs/old.md") == "migrate=false"
    versions = "migrations/versions/20261222_new.py"
    assert run_check(["docs/old.py"], renamed_from=versions) == "migrate=true"


def _run_pair_step(
    tmp_path: Path,
    record: dict[str, Any],
    scenario: str = "paired",
    *,
    released: dict[str, Any] | None = None,
    docs_sha: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run Migrate's selection with a real ZIP and paged Actions responses."""
    from test_hosted_build_record_script import _record, _upload

    steps = workflow()["jobs"]["pending"]["steps"]
    pair_step = next(s for s in steps if s.get("id") == "pair")
    run, artifact, _, _ = _record()
    if docs_sha:
        run.update(id=35, run_attempt=1, head_sha=docs_sha)
        artifact["workflow_run"]["id"] = 35
    run.update(run_number=5, display_title="Build images " + run["head_sha"])
    tip = "e" * 40 if scenario == "infra" else run["head_sha"]
    skipped = {
        **run,
        "id": 15,
        "run_number": 6,
        "head_sha": tip,
        "display_title": f"Build images {tip}",
    }
    runs = [skipped] if scenario == "infra" else [skipped, run]
    blob = _upload(artifact, "hosted-image-build.json", record)
    (tmp_path / "record.zip").write_bytes(blob)
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/usr/bin/env bash\nset -eu\ncase "$2" in\n'
        '  */workflows/build-images.yml/runs*) echo "$RUNS" ;;\n'
        '  --paginate) [[ "$3" == */deployments?* ]] || exit 2\n'
        '    if [[ "$RELEASED" != "{}" ]]; then echo "91:$LIVE_SHA"; fi ;;\n'
        "  */deployments/91/statuses*) echo success ;;\n"
        '  */deployments/91) echo "$RELEASED" ;;\n'
        '  */runs/15/artifacts*) echo "$EMPTY" ;;\n'
        '  */runs/15/attempts/2/jobs) echo "$SKIPPED" ;;\n'
        '  */runs/"$BUILD_RUN_ID") echo "$BUILD" ;;\n'
        '  */runs/"$PRODUCER"/artifacts*) echo "$ARTIFACTS" ;;\n'
        '  */attempts/2/jobs) echo "$JOBS" ;;\n'
        '  */artifacts/38/zip) [[ "$SCENARIO" != broken_download ]] || exit 1\n'
        '    cat "$RUNNER_TEMP/record.zip" ;;\n'
        "  *) exit 2 ;;\nesac\n"
    )
    gh.chmod(0o755)
    job = {
        "name": "build",
        "conclusion": "success",
        "steps": [
            {
                "name": "Check out the hosted revision",
                "conclusion": "skipped" if scenario == "absent" else "success",
            }
        ],
    }
    output = tmp_path / "output"
    return subprocess.run(
        ["bash", "-c", pair_step["run"]],
        cwd=ROOT,
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "GITHUB_REPOSITORY": "owner/ge",
            "HOSTED_REPOSITORY": "owner/cloud",
            "GITHUB_OUTPUT": str(output),
            "RUNNER_TEMP": str(tmp_path),
            "SHA": tip,
            "RELEASED": json.dumps(released or {}),
            "LIVE_SHA": run["head_sha"],
            "PRODUCER": str(run["id"]),
            "BUILD_RUN_ID": "" if scenario in ("skipped", "infra") else str(run["id"]),
            "RUNS": json.dumps([{"workflow_runs": runs}]),
            "EMPTY": json.dumps([{"artifacts": []}]),
            "SKIPPED": json.dumps(
                [{"jobs": [{"name": "build", "conclusion": "skipped"}]}]
            ),
            "SCENARIO": scenario,
            "BUILD": json.dumps(run),
            "JOBS": json.dumps([{"jobs": [job]}]),
            "ARTIFACTS": json.dumps(
                [
                    {
                        "artifacts": []
                        if scenario in ("absent", "expired_pair")
                        else [artifact]
                    }
                ]
            ),
        },
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "scenario", ["absent", "public", "expired_pair", "broken_download", "paired"]
)
def test_pair_step_distinguishes_absent_artifact_from_download_failure(
    tmp_path: Path, scenario: str
) -> None:
    """An optional public cache miss is distinct from losing a paired Build."""
    from test_hosted_build_record_script import _paired_record, _record

    steps = workflow()["jobs"]["pending"]["steps"]
    pair_step = next(s for s in steps if s.get("id") == "pair")
    relay = next(s for s in steps if s.get("with", {}).get("name") == "hosted-release")
    assert relay["if"] == pair_step["if"] == "vars.HOSTED_READER_APP_ID != ''"
    assert relay["with"]["if-no-files-found"] == "error"
    assert relay["with"]["path"] == "${{ runner.temp }}/hosted-release.json"
    assert steps.index(pair_step) < steps.index(relay)
    _, _, _, public_rows = _record()
    record = _paired_record()
    if scenario == "public":
        del record["pair"]
        record["images"] = public_rows
    done = _run_pair_step(tmp_path, record, scenario)
    output = tmp_path / "output"
    selection = tmp_path / "hosted-release.json"
    if scenario in ("broken_download", "expired_pair"):
        assert done.returncode != 0
        assert not selection.exists()
        return
    assert done.returncode == 0, done.stderr
    result = json.loads(selection.read_text())
    if scenario in ("absent", "public"):
        assert output.read_text().splitlines() == [
            "public_sha=" + "c" * 40,
            "hosted_sha=",
            "release_id=",
            "alembic_head=",
        ]
        assert result == {"commit": "c" * 40, "release_id": None, "payload": None}
    else:
        assert output.read_text().splitlines() == [
            "public_sha=" + "c" * 40,
            "hosted_sha=" + "b" * 40,
            "release_id=14-2",
            "alembic_head=a1,b1",
        ]
        assert result["payload"]["web"] == "registry/web@sha256:" + "a" * 64


@pytest.mark.parametrize(
    "field",
    [
        "run_attempt",
        "release_id",
        "public_repository",
        "private_repository",
        "public_sha",
    ],
)
def test_migrate_refuses_a_record_from_another_build(
    tmp_path: Path, field: str
) -> None:
    """A valid archive digest cannot authorize a different attempt or checkout."""
    from test_hosted_build_record_script import _paired_record

    record = _paired_record()
    pair = record["pair"]
    if field == "run_attempt":
        record["run_attempt"] = 1
    elif field == "release_id":
        pair["release_id"] = "13-2"
    elif field == "public_sha":
        pair["public"]["sha"] = "a" * 40
        for row in record["images"]:
            row["commit"] = "a" * 40
    else:
        pair[field.removesuffix("_repository")]["repository"] = "fork/other"

    done = _run_pair_step(tmp_path, record)
    assert done.returncode != 0
    assert "ValueError:" in done.stderr
    assert not (tmp_path / "output").exists()
    assert not (tmp_path / "hosted-release.json").exists()


def test_failed_migration_retries_checked_pair_after_skipped_build(
    tmp_path: Path, main: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A skipped Build must not clear the hosted revision on a migration retry."""
    from test_hosted_build_record_script import _paired_record

    done = _run_pair_step(tmp_path, _paired_record(), "skipped")
    assert done.returncode == 0, done.stderr
    outputs = dict(
        line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines()
    )
    assert outputs["hosted_sha"] == "b" * 40
    assert outputs["release_id"] == "14-2"
    assert outputs["alembic_head"] == "a1,b1"
    monkeypatch.setenv("HOSTED_MIGRATION_SHA", outputs["hosted_sha"])
    runs = [(_sha(main, "applied"), "failure"), (_sha(main, "applied"), "success")]
    assert _decide(tmp_path, main, "workflow_dispatch", "docs", runs) == "migrate=true"


@pytest.mark.parametrize("failed", [False, True])
def test_docs_tip_builds_and_ships_an_unreleased_private_change(
    tmp_path: Path, main: Path, monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    """An earlier Build or failed Migrate cannot mark the private SHA released."""
    from test_hosted_build_record_script import (
        _checked_pair,
        _jobs,
        _paired_record,
        _resolve,
    )

    from scripts import deploy_decide

    prior = _checked_pair()
    prior["private"]["sha"] = "d" * 40
    live = _checked_pair()
    live["release_id"] = "13-1"
    live["public"]["sha"] = _sha(main, "applied")
    docs = _sha(main, "docs")
    with monkeypatch.context() as patch:
        patch.setenv("APPLIED_PRIVATE", json.dumps(live["private"]))
        selected = _resolve(
            tmp_path, patch, marker="success", prior_pair=prior, public_sha=docs
        )
    assert selected["private_changed"] is True
    assert selected["pair"]["private"]["sha"] == "d" * 40
    step = next(s for s in _jobs()["pending"]["steps"] if s.get("id") == "check")
    output = tmp_path / "build"
    subprocess.run(
        ["bash", "-ec", step["run"]],
        cwd=tmp_path,
        env={
            "GITHUB_OUTPUT": str(output),
            "PRIVATE_CHANGED": json.dumps(selected["private_changed"]),
        },
        check=True,
    )
    assert output.read_text() == "deploy=true\n"
    record = _paired_record()
    record.update(pair=selected["pair"], run_attempt=1)
    for row in record["images"]:
        row["commit"] = docs
        if "tag" in row:
            row["tag"] = f"registry/{row['image']}:sha-{docs}"
        if "private_commit" in row:
            row["private_commit"] = "d" * 40
    done = _run_pair_step(tmp_path, record, docs_sha=docs)
    assert done.returncode == 0, done.stderr
    payload = json.loads((tmp_path / "hosted-release.json").read_text())["payload"]
    assert payload["pair"] == selected["pair"]
    assert payload["commit"] == docs
    runs = [(_sha(main, "applied"), "success")]
    if failed:
        runs.insert(0, (_sha(main, "applied"), "failure"))
    monkeypatch.setenv("HOSTED_MIGRATION_SHA", payload["pair"]["private"]["sha"])
    assert _decide(tmp_path, main, "schedule", "docs", runs) == "migrate=true"
    previous = {
        **payload,
        "pair": live,
        "commit": _sha(main, "applied"),
        "run_number": 3,
        "web": "registry/web@sha256:" + "0" * 64,
    }
    assert deploy_decide.pending_decision(
        previous["commit"],
        payload["commit"],
        cwd=main,
        candidate=payload,
        released=previous,
    )[0]


@pytest.mark.parametrize("paired", [True, False])
def test_skipped_infra_tip_reuses_only_the_released_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paired: bool
) -> None:
    """An infra-only commit keeps its own SHA and the live application's digests."""
    from test_hosted_build_record_script import _load, _paired_record, _upload

    module = _load()
    tip = "e" * 40
    live = module._payload(_paired_record(), "owner/cloud", 5) if paired else {}
    done = _run_pair_step(tmp_path, _paired_record(), "infra", released=live)
    assert done.returncode == 0, done.stderr
    choice = json.loads((tmp_path / "hosted-release.json").read_text())
    outputs = dict(
        line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines()
    )
    if not paired:
        assert choice == {"commit": tip, "payload": None, "release_id": None}
        assert outputs["public_sha"] == tip
        return
    assert outputs == dict(
        public_sha="c" * 40,
        hosted_sha="b" * 40,
        release_id="14-2",
        alembic_head="a1,b1",
    )
    assert choice["payload"] == live
    relay = {
        "name": "hosted-release",
        "id": 51,
        "workflow_run": {"id": 71},
        "expired": False,
    }
    blob = _upload(relay, "hosted-release.json", choice)
    monkeypatch.setattr(module, "_artifact", lambda *args: relay)
    monkeypatch.setattr(module, "_api", lambda *args: blob)
    assert module.migration_release("owner/ge", 71, tip) == live
    with pytest.raises(ValueError):
        module.migration_release("owner/ge", 71, "f" * 40)


def test_migrate_hosted_checkout_and_assembly_match_build_contract() -> None:
    """Paired migrate matches RS-04's App token, checkout, verify, assemble, cleanup."""
    steps = {
        step.get("name", step.get("uses")): step
        for step in workflow()["jobs"]["migrate"]["steps"]
    }
    reader = steps["Authorize checkout of the selected hosted revision"]
    assert reader["uses"] == (
        "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc"
    )
    assert reader["with"]["app-id"] == "${{ vars.HOSTED_READER_APP_ID }}"
    assert reader["with"]["private-key"] == "${{ secrets.HOSTED_READER_PRIVATE_KEY }}"
    assert reader["with"]["permission-contents"] == "read"
    checkout = steps["Check out the hosted revision"]
    assert checkout["with"]["repository"] == "${{ env.HOSTED_REPOSITORY }}"
    assert checkout["with"]["ref"] == "${{ env.HOSTED_MIGRATION_SHA }}"
    assert checkout["with"]["path"] == ".hosted"
    assert checkout["with"]["persist-credentials"] == "false"
    verify = steps["Verify both checkout roots and revisions"]
    assert "python3 scripts/hosted_checkout.py verify" in verify["run"]
    assemble = steps["Assemble combined migrations"]
    assert "scripts.assemble_migrations" in assemble["run"]
    assert "--core-sha" in assemble["run"]
    cleanup = steps["Remove the hosted checkout"]
    assert "always()" in cleanup["if"]
    assert 'rm -rf -- "${GITHUB_WORKSPACE:?}/.hosted"' in cleanup["run"]


def test_migrate_zero_publication_steps_gate_on_hosted_commit_and_precede_db() -> None:
    """Paired migrate assembles Zero publication before opening Deployment or DB."""
    steps = workflow()["jobs"]["migrate"]["steps"]
    names = [step.get("name", step.get("uses")) for step in steps]
    by_name = {step.get("name", step.get("uses")): step for step in steps}

    node_step = by_name["Set up Node for combined Zero publication"]
    zero_step = by_name["Assemble combined Zero publication"]
    assert node_step["if"] == "needs.pending.outputs.hosted_commit != ''"
    assert zero_step["if"] == "needs.pending.outputs.hosted_commit != ''"
    assert (
        node_step["uses"]
        == "actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1"
    )
    assert node_step["with"] == {
        "node-version-file": ".nvmrc",
        "cache": "npm",
        "cache-dependency-path": "services/zero/package-lock.json",
    }
    assert "scripts/assemble_web_zero.py" in zero_step["run"]
    assert "--profile production" in zero_step["run"]
    assert "npm ci --omit=dev --ignore-scripts --no-audit --no-fund" in zero_step["run"]
    assert "npm run publication" in zero_step["run"]
    assert (
        names.index("Require main's migrations and successful CI before setup")
        < names.index("Set up Node for combined Zero publication")
        < names.index("Assemble combined Zero publication")
        < names.index("Open the Deployment")
        < names.index("Authenticate to the private Harbor fork")
        < names.index("Assemble combined migrations")
        < names.index("Install the pinned Cloud SQL Auth Proxy")
        < names.index(
            "Require main's migrations and successful CI before authentication"
        )
        < names.index(
            "google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"
        )
        < names.index("Start the migrator proxy")
        < names.index("Upgrade and verify the database")
    )


def _zero_assembly_fixture(
    tmp_path: Path, *, mode: str = "ok"
) -> tuple[Path, Path, str, str, Path]:
    """Create minimal public + .hosted trees and an offline npm shim (<1s)."""
    workspace = tmp_path / "workspace"
    zero_src = workspace / "services" / "zero" / "src"
    zero_src.mkdir(parents=True)
    for name in (
        "write-publication.ts",
        "publication.ts",
        "publication-extensions.ts",
        "schema-extensions.ts",
    ):
        shutil.copy2(ROOT / "services/zero/src" / name, zero_src / name)
    (zero_src / "schema.ts").write_text(
        "import {createSchema, string, table} from '@rocicorp/zero';\n"
        "import {createExtraRelationships, extraTables} "
        "from './schema-extensions.ts';\n"
        "const scrubOwners = table('scrubOwners').from('users').columns({\n"
        "  userId: string().from('user_id'),\n"
        "  displayName: string().from('display_name').optional(),\n"
        "}).primaryKey('userId');\n"
        "export const coreSchemaTables = {scrubOwners} as const;\n"
        "export type CoreSchemaTables = typeof coreSchemaTables;\n"
        "export const schema = createSchema({\n"
        "  tables: [scrubOwners, ...extraTables],\n"
        "  relationships: [...createExtraRelationships(coreSchemaTables)],\n"
        "});\n",
        encoding="utf-8",
    )
    (workspace / "services/zero/package.json").write_text(
        json.dumps(
            {
                "name": "@ge/zero",
                "type": "module",
                "scripts": {
                    "publication": (
                        "node --experimental-strip-types src/write-publication.ts"
                    )
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (workspace / "services/zero/package-lock.json").write_text("{}\n", encoding="utf-8")
    core_pub = {
        "publication": "ge_zero_display",
        "zero_server_db_login": "ge-dev-zero@general-envs-poc-20260824.iam",
        "server_reads": [
            {"table": "users", "columns": ["user_id", "permissions", "role", "email"]}
        ],
        "tables": [{"table": "users", "columns": ["display_name", "user_id"]}],
    }
    (workspace / "services/zero/publication.json").write_text(
        json.dumps(core_pub, indent=2) + "\n", encoding="utf-8"
    )
    public_sha = "a" * 40
    private_sha = "b" * 40

    hosted = workspace / ".hosted"
    (hosted / "scripts").mkdir(parents=True)
    private_schema = (
        "throw new Error('broken private schema');\n"
        if mode == "publication_fail"
        else (
            "import {string, table} from '@rocicorp/zero';\n"
            "const privateLedger = table('privateLedger').from('private_ledger')"
            ".columns({entryId: string().from('entry_id'), orgId: string()"
            ".from('org_id')}).primaryKey('entryId');\n"
            "export const tables = [privateLedger] as const;\n"
            "export function createRelationships() { return [] as const; }\n"
        )
    )
    priv_zero = hosted / "hosted_web/features/billing/zero"
    priv_zero.mkdir(parents=True)
    (priv_zero / "schema.ts").write_text(private_schema, encoding="utf-8")
    (priv_zero / "publication.ts").write_text(
        "export const extraServerReads = [{table: 'private_audit', "
        "columns: ['audit_id', 'org_id']}];\n"
        "export const publicationOverrides = {};\n",
        encoding="utf-8",
    )
    assembler_body = (
        "import sys; sys.exit('assemble_web_zero failed')\n"
        if mode == "assemble_fail"
        else (
            "import argparse, os, pathlib, shutil\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('dest', type=pathlib.Path)\n"
            "p.add_argument('--profile', required=True)\n"
            "p.add_argument('--core-dir', type=pathlib.Path, required=True)\n"
            "p.add_argument('--core-sha', required=True)\n"
            "p.add_argument('--private-commit', required=True)\n"
            "a = p.parse_args()\n"
            "repo = pathlib.Path(__file__).resolve().parents[1]\n"
            "assert pathlib.Path.cwd() == repo\n"
            "assert os.environ.get('PYTHONPATH') == str(repo)\n"
            "assert a.profile == 'production', a.profile\n"
            f"assert a.core_sha == {public_sha!r}, a.core_sha\n"
            f"assert a.private_commit == {private_sha!r}, a.private_commit\n"
            "shutil.copytree(a.core_dir / 'services/zero', a.dest / 'services/zero')\n"
            "dst = a.dest / 'services/zero/src/hosted/billing'\n"
            "shutil.copytree(repo / 'hosted_web/features/billing/zero', dst)\n"
            "(a.dest / 'services/zero/src/schema-extensions.ts').write_text(\n"
            '    "import {createRelationships as r0, tables as t0} "\n'
            "    \"from './hosted/billing/schema.ts';\\n\"\n"
            '    "export const extraTables = [...t0] as const;\\n"\n'
            '    "export function createExtraRelationships(c) { "\n'
            '    "return [...r0(c)]; }\\n"\n'
            ")\n"
            "(a.dest / 'services/zero/src/publication-extensions.ts').write_text(\n"
            '    "import {extraServerReads as r0, publicationOverrides as o0} "\n'
            "    \"from './hosted/billing/publication.ts';\\n\"\n"
            '    "export const EXTRA_SERVER_READS = [...r0];\\n"\n'
            '    "export const PUBLICATION_OVERRIDES = {...o0};\\n"\n'
            ")\n"
        )
    )
    (hosted / "scripts" / "assemble_web_zero.py").write_text(
        assembler_body, encoding="utf-8"
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm_log = tmp_path / "npm.log"
    zero_shim = (
        "const col = (type, extra = {}) => {\n"
        "  const c = {type, ...extra};\n"
        "  c.from = (serverName) => col(type, {...extra, serverName});\n"
        "  c.optional = () => col(type, {...extra, optional: true});\n"
        "  return c;\n"
        "};\n"
        "export const string = () => col('string');\n"
        "export const number = () => col('number');\n"
        "export const boolean = () => col('boolean');\n"
        "export const table = (name) => ({\n"
        "  _name: name,\n"
        "  from(serverName) { this.serverName = serverName; return this; },\n"
        "  columns(columns) { this.columns = columns; return this; },\n"
        "  primaryKey() { return this; },\n"
        "});\n"
        "export const createSchema = ({tables}) => ({\n"
        "  tables: Object.fromEntries(tables.map((t) => [t._name, t])),\n"
        "});\n"
    )
    (bin_dir / "npm").write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f'echo "$*" >> {shlex.quote(str(npm_log))}\n'
        'if [[ "$1" == "ci" ]]; then\n'
        + ('  echo "npm ci failed" >&2; exit 1\n' if mode == "npm_ci_fail" else "")
        + "  mkdir -p node_modules/@rocicorp/zero\n"
        + '  printf \'{"name":"@rocicorp/zero","type":"module","main":"index.js"}\\n\' '
        + "> node_modules/@rocicorp/zero/package.json\n"
        + f"  cat > node_modules/@rocicorp/zero/index.js <<'EOF'\n{zero_shim}EOF\n"
        + "  exit 0\n"
        + "fi\n"
        + 'if [[ "$1" == "run" && "$2" == "publication" ]]; then\n'
        + "  exec node --experimental-strip-types src/write-publication.ts\n"
        + "fi\n"
        + 'echo "unexpected npm call: $*" >&2; exit 2\n',
        encoding="utf-8",
    )
    (bin_dir / "npm").chmod(0o755)
    return workspace, bin_dir, public_sha, private_sha, npm_log


def test_assembled_zero_publication_includes_private_table_for_migrate(
    tmp_path: Path,
) -> None:
    """Running Migrate's Zero assembly step publishes a private-only Zero table."""
    steps = workflow()["jobs"]["migrate"]["steps"]
    (step,) = [
        s for s in steps if s.get("name") == "Assemble combined Zero publication"
    ]
    workspace, bin_dir, public_sha, private_sha, npm_log = _zero_assembly_fixture(
        tmp_path
    )
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()

    done = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=workspace,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_WORKSPACE": str(workspace),
            "RUNNER_TEMP": str(runner_temp),
            "MIGRATION_SHA": public_sha,
            "HOSTED_MIGRATION_SHA": private_sha,
        },
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert npm_log.read_text().splitlines() == [
        "ci --omit=dev --ignore-scripts --no-audit --no-fund",
        "run publication",
    ]
    loaded = json.loads(
        (workspace / "services/zero/publication.json").read_text(encoding="utf-8")
    )
    tables = {item["table"]: item["columns"] for item in loaded["tables"]}
    assert tables == {
        "private_ledger": ["entry_id", "org_id"],
        "users": ["display_name", "user_id"],
    }
    server_reads = {item["table"]: item["columns"] for item in loaded["server_reads"]}
    assert server_reads["private_audit"] == ["audit_id", "org_id"]


@pytest.mark.parametrize("mode", ["assemble_fail", "npm_ci_fail", "publication_fail"])
def test_assembled_zero_publication_failure_stops_before_replacing_publication(
    tmp_path: Path, mode: str
) -> None:
    """Any Zero assembly, install or generation error fails before overwriting pub."""
    steps = workflow()["jobs"]["migrate"]["steps"]
    (step,) = [
        s for s in steps if s.get("name") == "Assemble combined Zero publication"
    ]
    workspace, bin_dir, public_sha, private_sha, npm_log = _zero_assembly_fixture(
        tmp_path, mode=mode
    )
    pub_path = workspace / "services/zero/publication.json"
    original = pub_path.read_text(encoding="utf-8")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()

    done = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=workspace,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_WORKSPACE": str(workspace),
            "RUNNER_TEMP": str(runner_temp),
            "MIGRATION_SHA": public_sha,
            "HOSTED_MIGRATION_SHA": private_sha,
        },
        capture_output=True,
        text=True,
    )
    assert done.returncode != 0
    assert pub_path.read_text(encoding="utf-8") == original
    if mode == "assemble_fail":
        assert not npm_log.exists()
    elif mode == "npm_ci_fail":
        assert npm_log.read_text().splitlines() == [
            "ci --omit=dev --ignore-scripts --no-audit --no-fund"
        ]
    else:
        assert not (
            runner_temp / "assembled-zero/services/zero/publication.json"
        ).exists()
