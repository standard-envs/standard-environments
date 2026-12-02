import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from test_release_helpers_script import FAKE_GH, LAST_RELEASE

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/migrate-database.yml"


def workflow() -> dict[str, object]:
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_automatic_migration_requires_a_successful_build() -> None:
    """A cancelled or failed Build cannot start automatic migration work."""
    pending = workflow()["jobs"]["pending"]
    assert pending["if"] == (
        "github.ref == 'refs/heads/main' && github.actor_id == '130847618' "
        "&& github.run_attempt == 1 && (github.event_name == 'workflow_dispatch' "
        "|| (github.event.workflow_run.conclusion == 'success' "
        "&& vars.DEPLOY_PAUSED != 'true'))"
    )


def test_migration_runs_on_owner_dispatch_or_after_build_images() -> None:
    """Every merge migrates once Build images succeeds, unless releases are paused;
    the `pending` job starts the approval-gated migrate job only when a migration is
    pending since the last applied run (PR 426)."""
    config = workflow()
    assert config["on"] == {
        "workflow_dispatch": "",
        "workflow_run": {
            "workflows": ["Build images"],
            "types": ["completed"],
            "branches": ["main"],
        },
    }
    pending = config["jobs"]["pending"]
    assert "environment" not in pending
    check = pending["steps"][-1]["run"]
    # Codex r2: scan deployment records, never one jobs request per no-op run.
    assert (
        'gh api --paginate "repos/${GITHUB_REPOSITORY}/deployments?environment='
        "database-migration-dev" in check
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
        "id-token": "write",
    }
    job = config["jobs"]["migrate"]
    steps = {step.get("name", step.get("uses")): step for step in job["steps"]}
    checkout = steps["actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"]
    assert checkout["with"]["ref"] == "${{ env.MIGRATION_SHA }}"
    # test_migration_head_guard.py runs the guard itself against a fake GitHub.
    guard = (
        '"$GITHUB_WORKSPACE/.migration-guard/infra/main-vm/require-migration-head.sh"'
    )
    for name in (
        "Require main's migrations and successful CI before setup",
        "Require main's migrations and successful CI before authentication",
    ):
        assert steps[name]["run"].strip() == guard
    auth = steps["google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"]
    assert auth["with"] == {
        "workload_identity_provider": "${{ env.GCP_WORKLOAD_IDENTITY_PROVIDER }}",
        "service_account": "${{ env.GCP_MIGRATOR_SERVICE_ACCOUNT }}",
    }
    assert "GE_MIGRATE_DATABASE_URL" in steps["Build the migrator database URL"]["run"]
    migrate = steps["Upgrade and verify the database"]["run"]
    assert migrate.index(guard) < migrate.index("scripts/migrate.py")
    names = [step.get("name", step.get("uses")) for step in job["steps"]]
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
        ("295 migrations, head d34b2c464a82, 1 pending", False),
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
    tmp_path: Path, repo: Path, event: str, head: str, runs: list[tuple[str, str]]
) -> str:
    """Run `pending`'s script as Actions would, over `database-migration-dev`
    Deployments newest first as (commit, newest status) pairs."""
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
    listed = [{"id": len(runs) - i, "sha": sha} for i, (sha, _) in enumerate(runs)]
    (api / f"{REPO.replace('/', '_')}_deployments.json").write_text(json.dumps(listed))
    for deployment, (_, state) in zip(listed, runs, strict=True):
        name = f"{REPO}/deployments/{deployment['id']}/statuses".replace("/", "_")
        (api / f"{name}.json").write_text(json.dumps([{"state": state}]))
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
    text = WORKFLOW.read_text()
    assert "infra/main-vm/last-release.sh state " in text
    assert "/statuses" not in text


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
