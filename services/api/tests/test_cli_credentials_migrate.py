"""Moving every secret between vault backends with no loss: copy,
read back, and only then rewrite the references in one transaction."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from kms_fakes import kms_store

from ge_api.db.tables import UserCredential
from ge_api.services.credentials import (
    collect_orphaned_secrets,
    migrate_secret_store,
    register_credential,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.config import get_settings
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.run_plugins import DEFAULT_ROLE

SALT = "migrate-test-salt"


async def _credential(session, store, users, label: str, secret: str) -> str:
    row = await register_credential(
        session,
        store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label=label,
        secret=secret,
        salt=SALT,
    )
    return row.secret_ref


async def test_file_to_kms_moves_every_reference_and_keeps_its_hex(
    session, users, tmp_path: Path
) -> None:
    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    first = await _credential(session, files, users, "one", "sk-ant-api03-" + "a" * 40)
    second = await _credential(session, files, users, "two", "sk-ant-api03-" + "b" * 40)

    report = await migrate_secret_store(session, files, vault)

    refs = set(await session.scalars(sa.select(UserCredential.secret_ref)))
    assert refs == {"kms:" + first[5:], "kms:" + second[5:]}
    assert (report.material, report.copied, report.verified) == (2, 2, 2)
    assert report.rewritten["user_credentials.secret_ref"] == 2
    for ref in refs:
        assert (await vault.get(ref)).startswith("sk-ant-api03-")
    # The source is the rollback artifact and is never modified.
    assert await files.get(first) == "sk-ant-api03-" + "a" * 40


async def test_a_reference_with_no_material_refuses_the_rewrite(
    session, users, tmp_path: Path
) -> None:
    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    ref = await _credential(session, files, users, "gone", "sk-ant-api03-" + "c" * 40)
    await files.delete(ref)

    with pytest.raises(ValueError, match=ref):
        await migrate_secret_store(session, files, vault)

    assert set(await session.scalars(sa.select(UserCredential.secret_ref))) == {ref}


async def test_a_read_back_that_differs_refuses_the_rewrite(
    session, users, tmp_path: Path, monkeypatch
) -> None:
    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    ref = await _credential(session, files, users, "one", "sk-ant-api03-" + "d" * 40)

    async def corrupted(_ref: str) -> str:
        return "not-what-was-written"

    monkeypatch.setattr(vault, "get", corrupted)

    with pytest.raises(ValueError, match="read back"):
        await migrate_secret_store(session, files, vault)

    assert set(await session.scalars(sa.select(UserCredential.secret_ref))) == {ref}


async def test_kms_back_to_file_restores_the_original_references(
    session, users, tmp_path: Path
) -> None:
    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    ref = await _credential(session, files, users, "one", "sk-ant-api03-" + "e" * 40)

    await migrate_secret_store(session, files, vault)
    await migrate_secret_store(session, vault, files)

    assert set(await session.scalars(sa.select(UserCredential.secret_ref))) == {ref}


async def test_a_dry_run_copies_nothing_and_rewrites_nothing(
    session, users, tmp_path: Path
) -> None:
    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    ref = await _credential(session, files, users, "one", "sk-ant-api03-" + "f" * 40)

    report = await migrate_secret_store(session, files, vault, dry_run=True)

    assert (report.material, report.copied) == (1, 0)
    assert [r async for r in vault.iter_refs()] == []
    assert set(await session.scalars(sa.select(UserCredential.secret_ref))) == {ref}


async def test_the_orphan_sweep_works_on_the_kms_store(
    session, users, tmp_path: Path
) -> None:
    vault = kms_store(tmp_path / "vault")
    kept = await _credential(session, vault, users, "kept", "sk-ant-api03-" + "g" * 40)
    orphan = await vault.put("unreferenced")

    swept = await collect_orphaned_secrets(session, vault)

    assert swept == [orphan]
    assert (await vault.get(kept)).startswith("sk-ant-api03-")


async def test_a_routes_copy_of_the_admitted_reference_moves_with_it(
    session, users, tmp_path: Path
) -> None:
    """Launch refuses a route whose admitted reference differs from its
    credential's (jobs.py), so the copy must move in the same transaction."""
    from uuid import uuid4

    from ge_api.db.tables import JobGatewayRoute, JobSubmission
    from ge_core.ports.runner import RunStatus

    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    ref = await _credential(session, files, users, "one", "sk-ant-api03-" + "h" * 40)
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.PENDING,
        harbor_job_config={},
    )
    route_key = await files.put("route-key")
    job.gateway_route = JobGatewayRoute(
        gateway_id="gw",
        key_alias=f"ge-job-{job.job_id}",
        model="openrouter/openai/gpt-4.1",
        secret_ref=route_key,
        credential_secret_ref=ref,
    )
    session.add(job)
    await session.flush()

    await migrate_secret_store(session, files, vault)

    await session.refresh(job.gateway_route)
    assert job.gateway_route.secret_ref == "kms:" + route_key[5:]
    assert job.gateway_route.credential_secret_ref == "kms:" + ref[5:]


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _wire_cli(monkeypatch, session, stores: dict[str, object]) -> None:
    import ge_api.cli as api_cli

    @asynccontextmanager
    async def scope(settings=None):
        yield session

    monkeypatch.setattr(api_cli, "session_scope", scope)
    monkeypatch.setattr(
        api_cli, "build_secret_store", lambda s: stores[s.secrets.backend.value]
    )


async def test_the_cli_refuses_the_same_backend_twice(capsys) -> None:
    import ge_api.cli as api_cli

    args = api_cli.build_parser().parse_args(
        ["credentials", "migrate-store", "--from", "file", "--to", "file"]
    )

    assert await api_cli._run_credentials_migrate_store(args) == 2
    assert "must differ" in capsys.readouterr().err


async def test_the_cli_refuses_kms_without_its_key_and_bucket(
    monkeypatch, capsys
) -> None:
    import ge_api.cli as api_cli

    monkeypatch.delenv("GE_SECRETS__KMS_KEY", raising=False)
    monkeypatch.delenv("GE_SECRETS__VAULT_BUCKET", raising=False)
    get_settings.cache_clear()
    args = api_cli.build_parser().parse_args(
        ["credentials", "migrate-store", "--from", "file", "--to", "kms"]
    )

    assert await api_cli._run_credentials_migrate_store(args) == 2
    assert "kms_key and vault_bucket" in capsys.readouterr().err


async def test_a_revoked_credential_or_released_route_does_not_block_the_move(
    session, users, tmp_path: Path
) -> None:
    """Revoke and release destroy material on purpose and keep the reference."""
    from uuid import uuid4

    from ge_api.db.tables import JobGatewayRoute, JobSubmission
    from ge_api.services.credentials import revoke_credential
    from ge_core.ports.runner import RunStatus

    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    live = await _credential(session, files, users, "live", "sk-ant-api03-" + "i" * 40)
    gone = await _credential(session, files, users, "gone", "sk-ant-api03-" + "j" * 40)
    credential = await session.scalar(
        sa.select(UserCredential).where(UserCredential.secret_ref == gone)
    )
    await revoke_credential(
        session,
        files,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
    )
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    route_key = await files.put("route-key")
    job.gateway_route = JobGatewayRoute(
        gateway_id="gw",
        key_alias=f"ge-job-{job.job_id}",
        model="openrouter/openai/gpt-4.1",
        secret_ref=route_key,
        credential_secret_ref=live,
        released_at=datetime.now(UTC),
    )
    session.add(job)
    await session.flush()
    await files.delete(route_key)

    report = await migrate_secret_store(session, files, vault)

    assert report.copied == 1
    assert await vault.get("kms:" + live[5:]) == "sk-ant-api03-" + "i" * 40


async def test_gc_sweeps_the_retired_platform_worker_key(
    session, users, tmp_path: Path, monkeypatch, capsys
) -> None:
    """OQ4: a stale `GE_GCPBATCH__WORKER_CREDENTIAL_REF` no longer keeps the key."""
    import ge_api.cli as api_cli

    vault = kms_store(tmp_path / "vault")
    worker = await vault.put('{"type": "service_account"}')
    orphan = await vault.put("unreferenced")
    monkeypatch.setenv("GE_GCPBATCH__WORKER_CREDENTIAL_REF", worker)
    get_settings.cache_clear()
    _wire_cli(monkeypatch, session, {"file": vault})
    args = api_cli.build_parser().parse_args(["credentials", "gc"])

    assert await api_cli._run_credentials_gc(args) == 0

    out = capsys.readouterr().out
    assert worker in out and orphan in out
    assert [ref async for ref in vault.iter_refs()] == []


async def test_a_capture_over_the_kms_limit_moves_to_the_vault(
    session, users, tmp_path: Path
) -> None:
    """Redaction captures reach 1 MiB, past what KMS encrypts directly."""
    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    capture = await files.put("m" * (90 * 1024))
    await _credential(session, files, users, "one", "sk-ant-api03-" + "k" * 40)

    report = await migrate_secret_store(session, files, vault)

    assert report.verified == 2
    assert await vault.get("kms:" + capture[5:]) == "m" * (90 * 1024)


async def test_material_a_revoke_failed_to_delete_is_left_behind(
    session, users, tmp_path: Path
) -> None:
    """A revoked secret whose delete failed must not come back in the new vault."""
    from ge_api.services.credentials import revoke_credential

    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    live = await _credential(session, files, users, "live", "sk-ant-api03-" + "l" * 40)
    gone = await _credential(session, files, users, "gone", "sk-ant-api03-" + "n" * 40)
    credential = await session.scalar(
        sa.select(UserCredential).where(UserCredential.secret_ref == gone)
    )
    await revoke_credential(
        session,
        files,
        credential_id=credential.credential_id,
        user_id=users["contributor"],
    )
    await files.put_at(gone, "sk-ant-api03-" + "n" * 40)  # the delete that failed

    report = await migrate_secret_store(session, files, vault)

    assert (report.copied, report.retired) == (1, 1)
    assert [ref async for ref in vault.iter_refs()] == ["kms:" + live[5:]]


async def test_a_gateway_route_with_no_key_yet_does_not_refuse_the_migration(
    session, users, tmp_path: Path
) -> None:
    """A queued plugin run or an unlaunched conversation names its key's reference
    before any key exists, so the migration moves the reference and asks no material."""
    from uuid import uuid4

    from ge_api.db.tables import PluginRunGatewayRoute

    files = LocalFileSecretStore(tmp_path / "secrets")
    vault = kms_store(tmp_path / "vault")
    ref = await _credential(session, files, users, "one", "sk-ant-api03-" + "e" * 40)
    credential_id = await session.scalar(
        sa.select(UserCredential.credential_id).where(UserCredential.secret_ref == ref)
    )
    run_id = uuid4()
    unminted = files.reference_for(f"gateway:gateway-test:{run_id}")
    session.add(
        PluginRunGatewayRoute(
            run_id=run_id,
            gateway_id="gateway-test",
            key_alias=f"ge-job-{run_id}",
            model="anthropic/claude-x",
            cli_model="claude-x",
            protocol="anthropic_compatible",
            secret_ref=unminted,
            credential_id=credential_id,
            credential_secret_ref=ref,
            provider=CredentialProvider.ANTHROPIC,
            upstream_model="anthropic/claude-x",
            deployment_alias="ge-own-test-claude-x",
            input_cost_per_token=1e-6,
            output_cost_per_token=5e-6,
            catalog_observed_at=datetime.now(UTC),
        )
    )
    await session.flush()

    await migrate_secret_store(session, files, vault)

    route = await session.get(PluginRunGatewayRoute, (run_id, DEFAULT_ROLE))
    assert route is not None and route.secret_ref == "kms:" + unminted[5:]
