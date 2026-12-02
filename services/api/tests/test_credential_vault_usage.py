"""Vault usage belongs to the credential inputs that began the provider check."""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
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


@pytest.mark.anyio
async def test_usage_projection_guards_legacy_writes_and_restores(session) -> None:
    """PostgreSQL invalidates old answers even when an edit restores earlier inputs."""
    import sqlalchemy as sa

    from ge_api.db.tables import User
    from ge_core.ports.identity import Role

    owner = f"usage-{uuid4()}"
    session.add(User(user_id=owner, role=Role.CONTRIBUTOR))
    await session.flush()
    credential = UserCredential(
        user_id=owner,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.ADMIN_KEY,
        label="synthetic",
        fingerprint="synthetic-fingerprint",
        secret_ref=f"synthetic:{uuid4()}",
        hint="synthetic",
        stated_balance="100.1200",
        stated_balance_on=datetime(2026, 12, 1).date(),
    )
    session.add(credential)
    await session.flush()
    await session.refresh(credential)
    credential_id = credential.credential_id
    version = credential.usage_version
    assert credential.vault_stated_balance == {"amount": "100.1200", "on": "2026-12-01"}

    def report(input_version=version):
        """An allowance that belongs to the input snapshot it checked."""
        return usage.CredentialUsageReport(
            credential_id,
            UsageRead(UsageStatus.OK, "synthetic allowance"),
            datetime.now(UTC),
            "synthetic-fingerprint",
            usage.StatedBalance(
                credential.stated_balance, credential.stated_balance_on
            ),
            input_version,
        )

    original = report()
    await usage.store_usage_reports(session, [original])
    await session.refresh(credential)
    assert (
        datetime.fromisoformat(credential.vault_usage["checked_at"])
        == original.checked_at
    )
    assert {
        key: value
        for key, value in credential.vault_usage.items()
        if key != "checked_at"
    } == {
        "credential_id": str(credential_id),
        "status": "ok",
        "detail": "synthetic allowance",
        "windows": [],
        "balance": None,
        "spent": None,
    }
    assert len(await usage.stored_usage_reports(session, user_id=owner)) == 1
    assert await usage.stored_usage_reports(session, user_id="another-owner") == []

    # A provider refresh preserves its fingerprint and the saved usage answer.
    credential.secret_ref = f"synthetic:{uuid4()}"
    await session.flush()
    await session.refresh(credential)
    assert credential.usage_version == version
    assert credential.vault_usage is not None

    for fingerprint in ("synthetic-replaced", "synthetic-fingerprint"):
        await session.execute(
            sa.text(
                "UPDATE user_credentials SET fingerprint = :fp"
                " WHERE credential_id = :id"
            ),
            {"fp": fingerprint, "id": credential_id},
        )
    await session.refresh(credential)
    assert credential.usage_version != version
    assert credential.vault_usage is None
    assert await usage.stored_usage_reports(session, user_id=owner) == []

    # Both the captured UUID and a legacy check's start time reject the stale check.
    await usage.store_usage_reports(session, [report()])
    await usage.store_usage_reports(session, [original])
    await usage.store_usage_reports(session, [replace(original, usage_version=None)])
    await session.refresh(credential)
    assert credential.vault_usage is None

    # Old deployed code omits the version on both INSERT and the UPSERT update arm.
    legacy = sa.text(
        "INSERT INTO credential_usage_reads"
        " (credential_id, fingerprint, status, detail,"
        " windows, checked_at, stated_balance, stated_balance_on) VALUES"
        " (:id, 'synthetic-fingerprint', 'ok', 'legacy answer', '[]',"
        " clock_timestamp(),"
        " 100.1200, '2026-12-01') ON CONFLICT (credential_id) DO UPDATE SET"
        " detail = excluded.detail, checked_at = excluded.checked_at"
    )
    await session.execute(legacy, {"id": credential_id})
    await session.refresh(credential)
    assert credential.vault_usage["detail"] == "legacy answer"
    assert (await usage.stored_usage_reports(session, user_id=owner))[
        0
    ].read.detail == "legacy answer"

    await session.execute(
        sa.text(
            "UPDATE user_credentials SET stated_balance = 99 WHERE credential_id = :id"
        ),
        {"id": credential_id},
    )
    await session.refresh(credential)
    assert credential.vault_usage is None
    assert credential.vault_stated_balance == {"amount": "99", "on": "2026-12-01"}
    assert await usage.stored_usage_reports(session, user_id=owner) == []

    await usage.store_usage_reports(session, [report(credential.usage_version)])
    await session.refresh(credential)
    assert credential.vault_usage is not None
    fresh_usage = credential.vault_usage
    await usage.store_usage_reports(session, [original])
    await session.refresh(credential)
    assert credential.vault_usage == fresh_usage
    await session.execute(
        sa.text("DELETE FROM credential_usage_reads WHERE credential_id = :id"),
        {"id": credential_id},
    )
    await session.refresh(credential)
    assert credential.vault_usage is None
    assert await usage.stored_usage_reports(session, user_id=owner) == []
    await usage.store_usage_reports(session, [report(credential.usage_version)])
    credential.revoked_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(credential)
    assert credential.vault_usage is None
    assert await usage.stored_usage_reports(session, user_id=owner) == []


def test_usage_cascade_keeps_registry_before_row_lock_order(migrated_database) -> None:
    """Report writes wait first on the registry; parent cascades need no new lock."""
    import psycopg
    import sqlalchemy as sa

    url = sa.make_url(migrated_database).set(drivername="postgresql")
    assert url.database and url.database.startswith("ge_test")
    dsn = url.render_as_string(hide_password=False)
    owner, credential_id = f"usage-lock-{uuid4()}", uuid4()
    with psycopg.connect(dsn, autocommit=True) as setup:
        setup.execute(
            "INSERT INTO users(user_id, role) VALUES (%s, 'contributor')", (owner,)
        )
        try:
            setup.execute(
                "INSERT INTO user_credentials (credential_id,user_id,provider,kind,"
                "label,secret_ref,fingerprint,hint)"
                " VALUES (%s,%s,'openai','api_key','synthetic',%s,'fp','hint')",
                (credential_id, owner, f"synthetic:{uuid4()}"),
            )
            insert_report = (
                "INSERT INTO credential_usage_reads"
                " (credential_id,fingerprint,status,detail,checked_at)"
                " VALUES (%s,'fp','ok','synthetic',clock_timestamp())"
            )
            setup.execute(insert_report, (credential_id,))
            with psycopg.connect(dsn) as editing, psycopg.connect(dsn) as writing:
                editing.execute(
                    "SELECT pg_advisory_xact_lock("
                    "hashtextextended('ge:secret-reference-registry',0))"
                )
                writing.execute("SET LOCAL lock_timeout='120ms'")
                with pytest.raises(psycopg.errors.LockNotAvailable) as blocked:
                    writing.execute(insert_report, (credential_id,))
                assert "credential_vault_usage_lock" in blocked.value.diag.context
                writing.rollback()
                writing.execute("SET LOCAL lock_timeout='120ms'")
                deleted = writing.execute(
                    "DELETE FROM users WHERE user_id=%s", (owner,)
                )
                assert deleted.rowcount == 1
        finally:
            setup.execute("DELETE FROM users WHERE user_id=%s", (owner,))
