"""Vault usage belongs to the credential inputs that began the provider check."""

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import StoredCredentialUsage, UserCredential
from ge_api.services import credential_usage as usage
from ge_api.services.credentials import CredentialUnusable
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.credentials.usage import (
    KeySpend,
    UsageBalance,
    UsageRead,
    UsageStatus,
    UsageWindow,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.secrets import SecretNotFound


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

    await usage.store_usage_reports(session, [report], user_id="owner")

    statement = session.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert compiled.params["usage_version_m0"] == version
    assert "usage_version = excluded.usage_version" in str(compiled)


@pytest.mark.anyio
async def test_stored_write_sets_authenticated_owner_before_upsert() -> None:
    """Scope is transaction-local and installed before any report row can lock."""
    session = AsyncMock()
    report = usage.CredentialUsageReport(
        uuid4(), UsageRead(UsageStatus.OK, "synthetic"), datetime.now(UTC), "fp"
    )

    await usage.store_usage_reports(session, [report], user_id="owner'quoted")

    assert session.execute.await_count == 2
    scope, upsert = session.execute.await_args_list
    assert str(scope.args[0]) == (
        "SELECT set_config('ge.credential_usage_owner', :user_id, true)"
    )
    assert scope.args[1] == {"user_id": "owner'quoted"}
    assert str(upsert.args[0]).startswith("INSERT INTO credential_usage_reads")
    session.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_empty_stored_write_does_not_set_transaction_scope() -> None:
    """An empty click acquires no owner scope or locks."""
    session = AsyncMock()

    await usage.store_usage_reports(session, [], user_id="owner")

    session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_usage_endpoint_scopes_write_and_commits_immediately(monkeypatch) -> None:
    """The authenticated owner reaches SQL, and the endpoint ends that transaction."""
    from ge_api.routers import settings

    report = usage.CredentialUsageReport(
        uuid4(), UsageRead(UsageStatus.OK, "synthetic"), datetime.now(UTC), "fp"
    )
    read = AsyncMock(return_value=[report])
    monkeypatch.setattr(settings, "check_credential_usage", read)
    monkeypatch.setattr(settings, "usage_http_client", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(settings, "_USAGE_TENANT_SLOTS", {})
    session = AsyncMock()

    result = await settings.check_user_credential_usage(
        Mock(user_id="authenticated-owner"), session, Mock()
    )

    assert read.await_args.kwargs["user_id"] == "authenticated-owner"
    assert session.execute.await_args_list[0].args[1] == {
        "user_id": "authenticated-owner"
    }
    assert session.mock_calls[-1] == call.commit()
    session.commit.assert_awaited_once()
    assert result[0].credential_id == report.credential_id


@pytest.mark.anyio
@pytest.mark.parametrize("matching_version", [True, False], ids=["current", "stale"])
async def test_stored_reads_require_the_captured_usage_version(
    matching_version,
) -> None:
    """REST requires the generation even when the secret and balance still match."""
    version = uuid4()
    credential = UserCredential(
        credential_id=uuid4(),
        user_id="owner",
        fingerprint="same-fingerprint",
        usage_version=version,
        stated_balance=Decimal("12.50"),
        stated_balance_on=date(2026, 12, 1),
    )
    stored = StoredCredentialUsage(
        credential_id=credential.credential_id,
        fingerprint=credential.fingerprint,
        usage_version=version if matching_version else uuid4(),
        status="ok",
        detail="saved allowance",
        windows=[],
        balance=None,
        spent=None,
        checked_at=datetime(2026, 12, 2, tzinfo=UTC),
        stated_balance=credential.stated_balance,
        stated_balance_on=credential.stated_balance_on,
    )
    assert (stored.usage_version == credential.usage_version) is matching_version
    session = AsyncMock()
    session.scalars.return_value = [stored] if matching_version else []

    reports = await usage.stored_usage_reports(session, user_id="owner")

    statement = session.scalars.await_args.args[0]
    sql = " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
    assert (
        "user_credentials.usage_version = credential_usage_reads.usage_version"
    ) in sql
    assert "user_credentials.fingerprint = credential_usage_reads.fingerprint" in sql
    assert (
        "user_credentials.stated_balance IS NOT DISTINCT FROM"
        " credential_usage_reads.stated_balance"
    ) in sql
    assert (
        "user_credentials.stated_balance_on IS NOT DISTINCT FROM"
        " credential_usage_reads.stated_balance_on"
    ) in sql
    assert statement.compile().params["user_id_1"] == "owner"
    if matching_version:
        assert len(reports) == 1
        assert reports[0].credential_id == stored.credential_id
        assert reports[0].usage_version == version
        assert reports[0].read.detail == "saved allowance"
        assert reports[0].stated == usage.StatedBalance(
            Decimal("12.50"), date(2026, 12, 1)
        )
    else:
        assert reports == []


@pytest.fixture
def migration_sql(monkeypatch: pytest.MonkeyPatch) -> str:
    """Capture the upgrade's actual SQL with Alembic operations mocked."""
    return _migration_sql(monkeypatch, "20261202_credential_vault_zero.py")


def _migration_sql(monkeypatch, filename, action="upgrade") -> str:
    """Capture one revision's SQL without opening a database connection."""
    migration = run_path(
        str(Path(__file__).parents[1] / "migrations/versions" / filename)
    )
    operations = Mock()
    operation = migration[action]
    monkeypatch.setitem(operation.__globals__, "op", operations)
    operation()
    return " ".join(
        " ".join(str(call.args[0]).split())
        for call in operations.execute.call_args_list
    )


@pytest.fixture
def effective_migration_sql(migration_sql, monkeypatch) -> str:
    """Expose the latest installed trigger definitions in revision order."""
    return (
        migration_sql
        + " "
        + _migration_sql(monkeypatch, "20261202_credential_usage_identity.py")
    )


@pytest.mark.parametrize("column", ["provider", "kind"])
def test_migration_identity_edit_rotates_and_clears_usage(
    effective_migration_sql, column
) -> None:
    """Either identity edit independently invalidates saved and in-flight usage."""
    inputs = effective_migration_sql.rsplit(
        "FUNCTION credential_vault_inputs_changed() RETURNS trigger", 1
    )[1].split("CREATE TRIGGER credential_vault_inputs", 1)[0]
    comparison = inputs.split("IS DISTINCT FROM", 1)
    assert f"OLD.{column}" in comparison[0]
    assert f"NEW.{column}" in comparison[1].split("THEN", 1)[0]
    assert (
        "NEW.usage_version := gen_random_uuid();"
        " NEW.usage_inputs_edited := true; NEW.vault_usage := NULL;"
    ) in inputs
    assert "NEW.vault_stated_balance := CASE" in inputs
    trigger = effective_migration_sql.rsplit(
        "CREATE TRIGGER credential_vault_inputs", 1
    )[1].split("EXECUTE FUNCTION", 1)[0]
    watched = trigger.split("UPDATE OF", 1)[1].split(" ON ", 1)[0]
    assert column in {name.strip() for name in watched.split(",")}


def test_identity_downgrade_restores_the_original_input_trigger(
    monkeypatch, migration_sql
) -> None:
    """Downgrade restores the issued function and watched columns exactly."""
    restored = _migration_sql(
        monkeypatch, "20261202_credential_usage_identity.py", "downgrade"
    )
    function_start = "FUNCTION credential_vault_inputs_changed() RETURNS trigger"
    original_function = migration_sql.split(function_start, 1)[1].split("$$;", 1)[0]
    restored_function = restored.split(function_start, 1)[1].split("$$;", 1)[0]
    assert restored_function == original_function
    trigger_start = "CREATE TRIGGER credential_vault_inputs"
    original_trigger = migration_sql.split(trigger_start, 1)[1].split(";", 1)[0]
    restored_trigger = restored.split(trigger_start, 1)[1].split(";", 1)[0]
    assert restored_trigger == original_trigger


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


def test_scoped_usage_locks_registry_before_owner(effective_migration_sql) -> None:
    """Scoped UPSERTs share the old registry lock; legacy writes remain exclusive."""
    # STA-107 keeps this unit suite off PostgreSQL. The STA-253 PR records the
    # isolated benchmark and its concurrent same-owner and mixed-writer probes.
    lock = effective_migration_sql.rsplit(
        "FUNCTION credential_vault_usage_lock() RETURNS trigger", 1
    )[1].split("$$;", 1)[0]
    cascade = "IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN RETURN NULL;"
    assert cascade in lock
    assert "NULLIF(current_setting('ge.credential_usage_owner', true), '')" in lock
    scoped = lock.split(
        "IF TG_OP IN ('INSERT', 'UPDATE') AND owner_id IS NOT NULL THEN", 1
    )[1]
    shared, legacy = scoped.split("ELSE", 1)
    assert shared.index("pg_advisory_xact_lock_shared(") < shared.index(
        "pg_advisory_xact_lock("
    )
    assert "hashtextextended('ge:secret-reference-registry', 0)" in shared
    assert "hashtextextended('ge:credential-usage-owner:' || owner_id, 0)" in shared
    assert "pg_advisory_xact_lock_shared" not in legacy
    assert (
        "PERFORM pg_advisory_xact_lock("
        " hashtextextended('ge:secret-reference-registry', 0));"
    ) in legacy
    assert lock.index(cascade) < lock.index("PERFORM pg_advisory_xact_lock")


def test_scoped_usage_filters_parent_owner_before_lock(
    effective_migration_sql, migration_sql
) -> None:
    """A foreign report cannot lock another owner, and freshness guards remain."""
    start = "FUNCTION credential_vault_usage_guard() RETURNS trigger"
    guard = effective_migration_sql.rsplit(start, 1)[1].split("$$;", 1)[0]
    parent = guard.split("SELECT * INTO credential FROM user_credentials", 1)[1]
    predicate = parent.split("FOR UPDATE;", 1)[0]
    assert "credential_id = NEW.credential_id" in predicate
    assert (
        "AND (NULLIF(current_setting('ge.credential_usage_owner', true), '') IS NULL"
        " OR user_id = current_setting('ge.credential_usage_owner', true))"
    ) in predicate
    original = migration_sql.split(start, 1)[1].split("$$;", 1)[0]
    assert guard.split("IF NOT FOUND", 1)[1] == original.split("IF NOT FOUND", 1)[1]


@pytest.mark.parametrize("function", ["lock", "guard"])
def test_usage_downgrade_restores_original_lock_and_guard(
    monkeypatch, migration_sql, function
) -> None:
    """Downgrade restores issued lock and row guard bodies exactly."""
    restored = _migration_sql(
        monkeypatch, "20261202_credential_usage_identity.py", "downgrade"
    )
    start = f"FUNCTION credential_vault_usage_{function}() RETURNS trigger"
    original_body = migration_sql.split(start, 1)[1].split("$$;", 1)[0]
    restored_body = restored.split(start, 1)[1].split("$$;", 1)[0]
    assert restored_body == original_body


def _make_usage_credential(
    provider: CredentialProvider,
    kind: CredentialKind,
    *,
    label: str,
    secret_ref: str,
    hint: str = "tail",
    admin_credential_id=None,
    revoked_at: datetime | None = None,
) -> UserCredential:
    """Construct a synthetic UserCredential row for usage-check unit tests."""
    credential = UserCredential(
        credential_id=uuid4(),
        user_id="owner",
        provider=provider,
        kind=kind,
        label=label,
        fingerprint=f"fp-{label}",
        secret_ref=secret_ref,
        hint=hint,
        admin_credential_id=admin_credential_id,
        revoked_at=revoked_at,
    )
    credential.usage_version = uuid4()
    return credential


@pytest.mark.anyio
async def test_usage_http_client_disables_redirects_and_sets_timeout() -> None:
    """usage_http_client returns an AsyncClient that does not follow redirects."""
    client = usage.usage_http_client()
    try:
        assert isinstance(client, httpx.AsyncClient)
        assert client.follow_redirects is False
        assert client.timeout == httpx.Timeout(5.0)
    finally:
        await client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected_detail"),
    [
        (OAuthRefreshRefused("revoked"), "The sign-in needs to be connected again."),
        (OAuthRefreshUnavailable("timeout"), "The sign-in could not be refreshed."),
        (CredentialUnusable("expired"), "The sign-in could not be refreshed."),
        (RuntimeError("vault timeout"), "The sign-in could not be refreshed."),
    ],
)
async def test_secret_for_read_rolls_back_on_refresh_failures(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected_detail: str
) -> None:
    """Refresh failures roll back the transaction and yield fixed messages."""
    monkeypatch.setattr(
        usage,
        "refresh_subscription_credential_if_due",
        AsyncMock(side_effect=error),
    )
    session = AsyncMock()
    store = AsyncMock()

    result = await usage._secret_for_read(
        session,
        store,
        credential_id=uuid4(),
        user_id="owner",
        http=AsyncMock(),
    )

    assert result == UsageRead(UsageStatus.UNAVAILABLE, expected_detail)
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()
    store.get.assert_not_awaited()


@pytest.mark.anyio
async def test_secret_for_read_uses_refreshed_or_rotated_ref_and_handles_store_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Secret loading uses refreshed or rotated ref and maps SecretStore failures."""
    credential_id = uuid4()
    session = AsyncMock()
    store = AsyncMock()
    store.get.return_value = "synth-refreshed-secret"
    read_stub = AsyncMock()
    monkeypatch.setattr(usage, "read_credential", read_stub)
    monkeypatch.setattr(
        usage,
        "refresh_subscription_credential_if_due",
        AsyncMock(return_value=SimpleNamespace(secret_ref="vault://refreshed")),
    )

    loaded = await usage._secret_for_read(
        session,
        store,
        credential_id=credential_id,
        user_id="owner",
        http=AsyncMock(),
    )
    assert loaded == "synth-refreshed-secret"
    store.get.assert_awaited_once_with("vault://refreshed")
    session.commit.assert_awaited_once()
    read_stub.assert_not_awaited()

    session_rotated = AsyncMock()
    store_rotated = AsyncMock()
    store_rotated.get.return_value = "synth-rotated-secret"
    monkeypatch.setattr(
        usage, "refresh_subscription_credential_if_due", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        usage,
        "read_credential",
        AsyncMock(
            return_value=SimpleNamespace(
                credential_id=credential_id,
                secret_ref="vault://rotated",
                revoked_at=None,
            )
        ),
    )
    loaded_rotated = await usage._secret_for_read(
        session_rotated,
        store_rotated,
        credential_id=credential_id,
        user_id="owner",
        http=AsyncMock(),
    )
    assert loaded_rotated == "synth-rotated-secret"
    store_rotated.get.assert_awaited_once_with("vault://rotated")
    session_rotated.commit.assert_awaited_once()

    for store_error in (SecretNotFound("missing"), RuntimeError("kms down")):
        err_session = AsyncMock()
        err_session.scalar.return_value = "vault://rotated"
        err_store = AsyncMock()
        err_store.get.side_effect = store_error
        err_result = await usage._secret_for_read(
            err_session,
            err_store,
            credential_id=credential_id,
            user_id="owner",
            http=AsyncMock(),
        )
        assert err_result == UsageRead(
            UsageStatus.UNAVAILABLE, "The stored credential could not be read."
        )


@pytest.mark.anyio
async def test_check_usage_isolates_refresh_store_and_provider_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """check_credential_usage isolates refresh, SecretStore, and provider errors."""
    unsupported = _make_usage_credential(
        CredentialProvider.GOOGLE,
        CredentialKind.API_KEY,
        label="google-unsupported",
        secret_ref="vault://google",
    )
    refresh_ok = _make_usage_credential(
        CredentialProvider.OPENAI,
        CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex-ok",
        secret_ref="vault://codex-ok",
    )
    refresh_fail = _make_usage_credential(
        CredentialProvider.OPENAI,
        CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex-fail",
        secret_ref="vault://codex-fail",
    )
    missing_secret = _make_usage_credential(
        CredentialProvider.DEEPSEEK,
        CredentialKind.API_KEY,
        label="deepseek-missing",
        secret_ref="vault://missing",
    )
    kms_error = _make_usage_credential(
        CredentialProvider.OPENROUTER,
        CredentialKind.API_KEY,
        label="openrouter-kms",
        secret_ref="vault://kms-error",
    )
    provider_error = _make_usage_credential(
        CredentialProvider.ANTHROPIC,
        CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-error",
        secret_ref="vault://claude-error",
    )
    rows = [
        unsupported,
        refresh_ok,
        refresh_fail,
        missing_secret,
        kms_error,
        provider_error,
    ]
    monkeypatch.setattr(usage, "list_credentials", AsyncMock(return_value=rows))

    async def fake_secret_get(ref: str) -> str:
        """Return synthetic secrets or simulate missing/broken vault entries."""
        if ref == "vault://missing":
            raise SecretNotFound(ref)
        if ref == "vault://kms-error":
            raise RuntimeError("kms unreachable")
        return f"secret:{ref}"

    store = AsyncMock()
    store.get.side_effect = fake_secret_get

    async def fake_refresh(
        _session: object,
        _store: object,
        *,
        credential_id: object,
        **_kwargs: object,
    ) -> SimpleNamespace:
        """Succeed for codex-ok and refuse codex-fail."""
        if credential_id == refresh_fail.credential_id:
            raise OAuthRefreshRefused("revoked grant")
        return SimpleNamespace(secret_ref="vault://codex-refreshed")

    monkeypatch.setattr(usage, "refresh_subscription_credential_if_due", fake_refresh)

    async def fake_read_usage(
        provider: CredentialProvider,
        _kind: CredentialKind,
        secret: str,
        **_kwargs: object,
    ) -> UsageRead:
        """Return ok read or raise on Anthropic error row."""
        if provider is CredentialProvider.ANTHROPIC:
            raise RuntimeError("network reset")
        return UsageRead(UsageStatus.OK, f"ok:{secret}")

    monkeypatch.setattr(usage, "read_usage", fake_read_usage)

    reports = await usage.check_credential_usage(
        AsyncMock(), store, user_id="owner", http=AsyncMock()
    )
    by_id = {report.credential_id: report for report in reports}

    assert by_id[unsupported.credential_id].read.status is UsageStatus.UNSUPPORTED
    assert (
        by_id[refresh_ok.credential_id].read.detail
        == "ok:secret:vault://codex-refreshed"
    )
    assert by_id[refresh_fail.credential_id].read == UsageRead(
        UsageStatus.UNAVAILABLE, "The sign-in needs to be connected again."
    )
    assert by_id[missing_secret.credential_id].read == UsageRead(
        UsageStatus.UNAVAILABLE, "The stored credential could not be read."
    )
    assert by_id[kms_error.credential_id].read == UsageRead(
        UsageStatus.UNAVAILABLE, "The stored credential could not be read."
    )
    assert by_id[provider_error.credential_id].read == UsageRead(
        UsageStatus.UNAVAILABLE, "The provider did not answer."
    )


@pytest.mark.anyio
async def test_no_sign_in_is_still_read_when_the_check_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STA-1547: a commit lost with its connection fails the check, and by then no
    other sign-in's read runs on with the request's session."""
    rows = [
        _make_usage_credential(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            label=label,
            secret_ref=f"vault://{label}",
        )
        for label in ("lost", "second", "third")
    ]
    session, store, read = AsyncMock(), AsyncMock(), []
    # The list's own commit, then one for each sign-in.
    session.commit.side_effect = [None, ConnectionError("dropped"), None, None]
    store.get.side_effect = lambda ref: ref
    monkeypatch.setattr(usage, "list_credentials", AsyncMock(return_value=rows))
    monkeypatch.setattr(
        usage,
        "refresh_subscription_credential_if_due",
        AsyncMock(side_effect=rows),
    )

    async def read_usage(_provider, _kind, secret, **_kwargs) -> UsageRead:
        """The provider's answer, some steps after the first sign-in's failure."""
        for _ in range(5):
            await asyncio.sleep(0)
        read.append(secret)
        return UsageRead(UsageStatus.OK, "ok")

    monkeypatch.setattr(usage, "read_usage", read_usage)

    with pytest.raises(ConnectionError, match="dropped"):
        await usage.check_credential_usage(
            session, store, user_id="owner", http=AsyncMock()
        )

    assert read == ["vault://second", "vault://third"]


@pytest.mark.anyio
async def test_check_usage_assigns_admin_spend_and_suppresses_revoked_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Assigned API keys inherit live admin spend while revoked admins stay hidden."""
    live_admin = _make_usage_credential(
        CredentialProvider.OPENAI,
        CredentialKind.ADMIN_KEY,
        label="live-admin",
        secret_ref="vault://live-admin",
        hint="...adm1",
    )
    revoked_admin = _make_usage_credential(
        CredentialProvider.OPENAI,
        CredentialKind.ADMIN_KEY,
        label="dead-admin",
        secret_ref="vault://dead-admin",
        hint="...adm2",
        revoked_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    key_with_live_admin = _make_usage_credential(
        CredentialProvider.OPENAI,
        CredentialKind.API_KEY,
        label="child-live",
        secret_ref="vault://child-live",
        hint="key\u20261111",
        admin_credential_id=live_admin.credential_id,
    )
    key_with_dead_admin = _make_usage_credential(
        CredentialProvider.OPENAI,
        CredentialKind.API_KEY,
        label="child-dead",
        secret_ref="vault://child-dead",
        hint="...2222",
        admin_credential_id=revoked_admin.credential_id,
    )
    key_with_missing_admin = _make_usage_credential(
        CredentialProvider.OPENAI,
        CredentialKind.API_KEY,
        label="child-orphan",
        secret_ref="vault://child-orphan",
        hint="...3333",
        admin_credential_id=uuid4(),
    )
    every = [
        live_admin,
        revoked_admin,
        key_with_live_admin,
        key_with_dead_admin,
        key_with_missing_admin,
    ]
    monkeypatch.setattr(usage, "list_credentials", AsyncMock(return_value=every))

    store = AsyncMock()
    store.get.side_effect = lambda ref: f"secret:{ref}"

    async def fake_admin_usage(
        _provider: CredentialProvider,
        _kind: CredentialKind,
        _secret: str,
        **_kwargs: object,
    ) -> UsageRead:
        """Return synthetic admin-key spend map keyed by key tail."""
        return UsageRead(
            UsageStatus.OK,
            "admin spend",
            spent=UsageBalance("3.50", "USD", "Used"),
            key_spend=(KeySpend("1111", UsageBalance("0.42", "USD", "Used")),),
        )

    monkeypatch.setattr(usage, "read_usage", fake_admin_usage)

    reports = await usage.check_credential_usage(
        AsyncMock(), store, user_id="owner", http=AsyncMock()
    )
    by_id = {report.credential_id: report for report in reports}

    assert revoked_admin.credential_id not in by_id
    assert by_id[live_admin.credential_id].read.status is UsageStatus.OK
    assert by_id[key_with_live_admin.credential_id].read.status is UsageStatus.OK
    assert by_id[key_with_live_admin.credential_id].read.spent == UsageBalance(
        "0.42", "USD", "Used"
    )
    assert "live-admin" in by_id[key_with_live_admin.credential_id].read.detail
    assert (
        by_id[key_with_dead_admin.credential_id].read.detail
        == "Its admin key dead-admin was revoked."
    )
    assert (
        by_id[key_with_missing_admin.credential_id].read.status
        is UsageStatus.UNSUPPORTED
    )

    links = usage._admin_links([revoked_admin, key_with_dead_admin])
    assert links[key_with_dead_admin.credential_id].admin_live is False
    stale_reports = [
        by_id[key_with_dead_admin.credential_id],
        usage.CredentialUsageReport(
            revoked_admin.credential_id,
            UsageRead(
                UsageStatus.OK,
                "stale admin report",
                key_spend=(KeySpend("2222", UsageBalance("9.99", "USD", "Used")),),
            ),
            datetime.now(UTC),
            "fp-dead",
        ),
    ]
    suppressed = usage._with_assigned_spend(stale_reports, links)
    assert suppressed[0].read.detail == "Its admin key dead-admin was revoked."
    live_links = {
        key_with_dead_admin.credential_id: usage._AdminLink(
            "2222", revoked_admin.credential_id, "dead-admin", True
        )
    }
    unsuppressed = usage._with_assigned_spend(stale_reports, live_links)
    assert unsuppressed[0].read.status is UsageStatus.OK
    assert unsuppressed[0].read.spent == UsageBalance("9.99", "USD", "Used")


@pytest.mark.anyio
async def test_store_and_read_usage_round_trips_windows_and_money_chips() -> None:
    """Windows and money balances survive JSON storage and ORM hydration."""
    reset_at = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)
    checked_at = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    credential_id = uuid4()
    version = uuid4()
    report = usage.CredentialUsageReport(
        credential_id=credential_id,
        read=UsageRead(
            UsageStatus.OK,
            "within quota",
            windows=(
                UsageWindow("5h", 25.0, 75.0, reset_at),
                UsageWindow("weekly", 10.0, 90.0, None),
            ),
            balance=UsageBalance("18.25", "USD", "Remaining"),
            spent=UsageBalance("1.75", "USD", "Used"),
        ),
        checked_at=checked_at,
        fingerprint="fp-chips",
        usage_version=version,
    )
    session = AsyncMock()
    await usage.store_usage_reports(session, [report], user_id="owner")

    upsert = session.execute.await_args_list[1].args[0]
    params = upsert.compile(dialect=postgresql.dialect()).params
    assert params["balance_m0"] == {
        "amount": "18.25",
        "currency": "USD",
        "label": "Remaining",
    }
    assert params["spent_m0"] == {"amount": "1.75", "currency": "USD", "label": "Used"}
    assert params["windows_m0"] == [
        {
            "label": "5h",
            "used_percent": 25.0,
            "remaining_percent": 75.0,
            "resets_at": reset_at.isoformat(),
        },
        {
            "label": "weekly",
            "used_percent": 10.0,
            "remaining_percent": 90.0,
            "resets_at": None,
        },
    ]

    stored_row = StoredCredentialUsage(
        credential_id=credential_id,
        fingerprint="fp-chips",
        usage_version=version,
        status="ok",
        detail="within quota",
        windows=params["windows_m0"],
        balance=params["balance_m0"],
        spent=params["spent_m0"],
        checked_at=checked_at,
        stated_balance=None,
        stated_balance_on=None,
    )
    read_session = AsyncMock()
    read_session.scalars.return_value = [stored_row]
    hydrated = await usage.stored_usage_reports(read_session, user_id="owner")

    assert len(hydrated) == 1
    assert hydrated[0].read == report.read
