from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/migrate-database.yml"


def workflow() -> dict[str, object]:
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_migration_runs_on_owner_dispatch_or_the_release_window() -> None:
    """Main VM layer 3: the release window triggers it (not CI), unless releases are
    paused; the `pending` job starts the approval-gated migrate job only when a
    migration is pending since the last applied run (PR 426)."""
    config = workflow()
    assert config["on"] == {
        "workflow_dispatch": "",
        "workflow_run": {
            "workflows": ["Release window"],
            "types": ["completed"],
            "branches": ["main"],
        },
    }
    pending = config["jobs"]["pending"]
    assert pending["if"] == (
        "github.ref == 'refs/heads/main' && github.actor_id == '130847618' "
        "&& github.run_attempt == 1 && (github.event_name == 'workflow_dispatch' "
        "|| (github.event.workflow_run.conclusion == 'success' "
        "&& vars.DEPLOY_PAUSED != 'true'))"
    )
    assert "environment" not in pending
    check = pending["steps"][-1]["run"]
    assert 'if [ "$EVENT" = workflow_dispatch ]' in check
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
    assert job["env"]["MIGRATION_SHA"] == "${{ github.sha }}"
    assert job["timeout-minutes"] == "60"
    first = job["steps"][0]
    assert first["name"] == "Require the configured migration environment"
    assert 'test "$APPROVAL_GATE" = configured' in first["run"]
    assert (
        'test "$GCP_CLOUD_SQL_INSTANCE" = '
        "general-envs-poc-20260824:us-east1:ge-dev-pg" in first["run"]
    )
    assert 'test "$GE_DATABASE_NAME" = ge' in first["run"]
    assert config["concurrency"]["cancel-in-progress"] == "false"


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
    setup_gate = steps["Require current main with successful CI before setup"]["run"]
    assert "git/ref/heads/main" in setup_gate
    assert "actions/workflows/ci.yml/runs" in setup_gate
    assert 'test "$conclusion" = success' in setup_gate
    ci_gate = steps["Require current main with successful CI before authentication"][
        "run"
    ]
    assert "git/ref/heads/main" in ci_gate
    assert "actions/workflows/ci.yml/runs" in ci_gate
    assert 'test "$conclusion" = success' in ci_gate
    auth = steps["google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"]
    assert auth["with"] == {
        "workload_identity_provider": "${{ env.GCP_WORKLOAD_IDENTITY_PROVIDER }}",
        "service_account": "${{ env.GCP_MIGRATOR_SERVICE_ACCOUNT }}",
    }
    assert "GE_MIGRATE_DATABASE_URL" in steps["Build the migrator database URL"]["run"]
    migrate = steps["Upgrade and verify the database"]["run"]
    assert "git/ref/heads/main" in migrate
    names = [step.get("name", step.get("uses")) for step in job["steps"]]
    assert names.index(
        "Require current main with successful CI before setup"
    ) < names.index("Authenticate to the private Harbor fork")
    assert names.index(
        "Require current main with successful CI before authentication"
    ) < names.index(
        "google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"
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
    assert 'grep -F "head ${expected}, 0 pending"' in migrate
