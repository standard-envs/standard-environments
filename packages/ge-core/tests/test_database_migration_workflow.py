from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/migrate-database.yml"


def workflow() -> dict[str, object]:
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_migration_requires_owner_dispatch_from_main() -> None:
    config = workflow()
    assert config["on"] == {"workflow_dispatch": ""}
    job = config["jobs"]["migrate"]
    assert job["environment"] == "database-migration-dev"
    assert job["if"] == (
        "github.ref == 'refs/heads/main' && github.actor_id == '130847618'"
    )
    assert job["env"]["MIGRATION_SHA"] == "${{ github.sha }}"
    first = job["steps"][0]
    assert first["name"] == "Require the configured migration environment"
    assert 'test "$APPROVAL_GATE" = configured' in first["run"]
    assert config["concurrency"]["cancel-in-progress"] == "false"


def test_migration_uses_keyless_migrator_identity_and_exact_tested_sha() -> None:
    config = workflow()
    assert config["permissions"] == {
        "actions": "read",
        "contents": "read",
        "id-token": "write",
    }
    job = config["jobs"]["migrate"]
    steps = {step.get("name", step.get("uses")): step for step in job["steps"]}
    checkout = steps["actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"]
    assert checkout["with"]["ref"] == "${{ env.MIGRATION_SHA }}"
    assert (
        "origin/main"
        in steps["Require the tested commit to remain current main"]["run"]
    )
    ci_gate = steps["Require successful CI for the current main commit"]["run"]
    assert "actions/workflows/ci.yml/runs" in ci_gate
    assert 'test "$conclusion" = success' in ci_gate
    auth = steps["google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"]
    assert auth["with"] == {
        "workload_identity_provider": "${{ env.GCP_WORKLOAD_IDENTITY_PROVIDER }}",
        "service_account": "${{ env.GCP_MIGRATOR_SERVICE_ACCOUNT }}",
    }
    assert "GE_MIGRATE_DATABASE_URL" in steps["Build the migrator database URL"]["run"]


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
    migrate = steps["Upgrade and verify the database"]["run"]
    assert "scripts/migrate.py" in migrate
    assert "scripts/migrations_report.py" in migrate
    assert 'grep -F "head ${expected}, 0 pending"' in migrate
