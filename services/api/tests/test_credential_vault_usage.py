"""Vault usage belongs to the credential inputs that began the provider check."""

from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import UserCredential
from ge_api.services import credential_usage as usage
from ge_core.credentials.usage import UsageRead, UsageStatus
from ge_core.models.credential import CredentialKind, CredentialProvider


@pytest.mark.anyio
async def test_check_captures_usage_version_before_provider_io(monkeypatch) -> None:
    """A concurrent edit cannot give an old read the credential's new version."""
    version = uuid4()
    credential = UserCredential(
        credential_id=uuid4(),
        provider=CredentialProvider.DEEPSEEK,
        kind=CredentialKind.API_KEY,
        label="synthetic",
        fingerprint="synthetic-fingerprint",
        secret_ref="synthetic-ref",
        hint="synthetic",
    )
    credential.usage_version = version
    monkeypatch.setattr(usage, "list_credentials", AsyncMock(return_value=[credential]))

    async def provider_read(*_args, **_kwargs):
        """Change the input version while the external read is running."""
        credential.usage_version = uuid4()
        return UsageRead(UsageStatus.OK, "synthetic answer")

    monkeypatch.setattr(usage, "read_usage", provider_read)
    store = AsyncMock()
    store.get.return_value = "synthetic material"
    reports = await usage.check_credential_usage(
        AsyncMock(), store, user_id="owner", http=AsyncMock()
    )

    assert reports[0].usage_version == version
    assert reports[0].read.detail == "synthetic answer"


@pytest.mark.anyio
async def test_stored_write_keeps_the_captured_usage_version() -> None:
    """The database guard receives the input version beside the old read."""
    version = uuid4()
    report = usage.CredentialUsageReport(
        uuid4(),
        UsageRead(UsageStatus.OK, "synthetic"),
        datetime.now(UTC),
        "fp",
        usage_version=version,
    )
    session = AsyncMock()

    await usage.store_usage_reports(session, [report])

    statement = session.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert compiled.params["usage_version_m0"] == version
    assert "usage_version = excluded.usage_version" in str(compiled)


@pytest.fixture
def migration_sql(monkeypatch: pytest.MonkeyPatch) -> str:
    """Capture the upgrade's actual SQL with Alembic operations mocked."""
    migration = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261202_credential_vault_zero.py"
        )
    )
    operations = Mock()
    upgrade = migration["upgrade"]
    monkeypatch.setitem(upgrade.__globals__, "op", operations)
    upgrade()
    return " ".join(
        " ".join(str(call.args[0]).split())
        for call in operations.execute.call_args_list
    )


def test_migration_backfill_sql_accepts_only_matching_live_reports(
    migration_sql,
) -> None:
    """Backfill SQL copies matching live reports and preserves exact balance text."""
    report_backfill = migration_sql.split("UPDATE credential_usage_reads r SET", 1)[
        1
    ].split(";", 1)[0]
    for predicate in (
        "usage_version = c.usage_version",
        "r.credential_id = c.credential_id",
        "AND c.revoked_at IS NULL",
        "AND r.fingerprint = c.fingerprint",
        "AND r.stated_balance IS NOT DISTINCT FROM c.stated_balance",
        "AND r.stated_balance_on IS NOT DISTINCT FROM c.stated_balance_on",
    ):
        assert predicate in report_backfill

    display_backfill = migration_sql.split(
        "UPDATE user_credentials c SET vault_usage =", 1
    )[1].split(";", 1)[0]
    assert "credential_vault_usage_json(r)" in display_backfill
    assert "r.credential_id = c.credential_id" in display_backfill
    assert "AND r.usage_version = c.usage_version" in display_backfill

    balance_backfill = migration_sql.split(
        "UPDATE user_credentials SET vault_stated_balance =", 1
    )[1].split(";", 1)[0]
    assert "'amount', stated_balance::text, 'on', stated_balance_on::text" in (
        balance_backfill
    )
    assert "WHERE stated_balance IS NOT NULL AND stated_balance_on IS NOT NULL" in (
        balance_backfill
    )


def test_migration_guard_sql_fences_edits_and_older_reports(migration_sql) -> None:
    """Input edits rotate versions and the write guard rejects stale generations."""
    inputs = migration_sql.split(
        "CREATE FUNCTION credential_vault_inputs_changed()", 1
    )[1].split("CREATE TRIGGER credential_vault_inputs", 1)[0]
    assert (
        "(OLD.fingerprint, OLD.stated_balance, OLD.stated_balance_on, OLD.revoked_at)"
        " IS DISTINCT FROM"
        " (NEW.fingerprint, NEW.stated_balance, NEW.stated_balance_on, NEW.revoked_at)"
    ) in inputs
    assert (
        "NEW.usage_version := gen_random_uuid();"
        " NEW.usage_inputs_edited := true; NEW.vault_usage := NULL;"
    ) in inputs

    guard = migration_sql.split("CREATE FUNCTION credential_vault_usage_guard()", 1)[
        1
    ].split("CREATE TRIGGER credential_vault_usage_guard", 1)[0]
    for predicate in (
        "WHERE credential_id = NEW.credential_id FOR UPDATE",
        "IF NOT FOUND OR credential.revoked_at IS NOT NULL",
        "OR NEW.fingerprint IS DISTINCT FROM credential.fingerprint",
        "OR NEW.stated_balance IS DISTINCT FROM credential.stated_balance",
        "OR NEW.stated_balance_on IS DISTINCT FROM credential.stated_balance_on",
        "IF credential.usage_inputs_edited THEN RETURN NULL; END IF;",
        "ELSIF NEW.usage_version <> credential.usage_version THEN RETURN NULL;",
        "IF OLD.usage_version = credential.usage_version"
        " AND NEW.checked_at <= OLD.checked_at THEN RETURN NULL;",
        "NEW.usage_version := credential.usage_version;",
    ):
        assert predicate in guard
    assert guard.index("IF NEW.usage_version IS NULL THEN") < guard.index(
        "IF credential.usage_inputs_edited THEN"
    )
    assert (
        "BEFORE INSERT OR UPDATE ON credential_usage_reads FOR EACH ROW"
        " EXECUTE FUNCTION credential_vault_usage_guard();"
    ) in migration_sql


def test_migration_lock_sql_runs_before_rows_and_skips_parent_cascades(
    migration_sql,
) -> None:
    """Report statements lock the registry first and nested deletes skip that lock."""
    lock_function = migration_sql.split(
        "CREATE FUNCTION credential_vault_usage_lock()", 1
    )[1].split("CREATE TRIGGER credential_vault_usage_lock", 1)[0]
    cascade_guard = "IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN RETURN NULL;"
    assert cascade_guard in lock_function
    assert "hashtextextended('ge:secret-reference-registry', 0)" in lock_function
    assert lock_function.index(cascade_guard) < lock_function.index(
        "PERFORM pg_advisory_xact_lock"
    )
    assert (
        "BEFORE INSERT OR UPDATE OR DELETE ON credential_usage_reads"
        " FOR EACH STATEMENT EXECUTE FUNCTION credential_vault_usage_lock();"
    ) in migration_sql
