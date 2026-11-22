"""An isolated development database owns its listing worker without a VM switch."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import User
from ge_api.services.credentials import register_credential
from ge_api.services.user_cli_models import read_listing, request_listing
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.config import Settings
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.user import Role
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


async def test_isolated_google_key_save_and_refresh_list_without_a_vendor_cli(
    isolated_engine, tmp_path, monkeypatch
) -> None:
    """Saving and refreshing a Google key both persist its actual provider models."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    vault = LocalFileSecretStore(tmp_path / "vault")
    settings = Settings(
        _env_file=None, data_dir=tmp_path, cli_model_listing_enabled=False
    )
    services = replace(build_services(settings), secrets=vault)
    api = ApiSettings(
        _env_file=None,
        database_url="postgresql+asyncpg://ge:ge@localhost:5432/ge_test_dev_alice",
        cloud_sql_instance="",
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    monkeypatch.setenv("PATH", str(tmp_path / "no-vendor-cli"))
    async with sessions() as session, session.begin():
        session.add(User(user_id="google-lister", role=Role.CONTRIBUTOR))
        await session.flush()
        credential = await register_credential(
            session,
            vault,
            user_id="google-lister",
            provider=CredentialProvider.GOOGLE,
            kind=CredentialKind.API_KEY,
            secret="isolated-google-test-key",
            salt="isolated-listing-test",
            label="Isolated Google key",
        )
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Return a changed catalog when Refresh follows the saved key's listing."""
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": f"models/gemini-isolated-{len(requests)}",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            },
        )

    client_factory = httpx.AsyncClient

    def listing_client(**kwargs) -> httpx.AsyncClient:
        """Use a fresh client per sweep, preserving its real lifetime."""
        return client_factory(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr("ge_worker.service.httpx.AsyncClient", listing_client)
    service = JobService(sessions, services, WorkerSettings(_env_file=None))

    for expected_model in ["gemini-isolated-1", "gemini-isolated-2"]:
        if requests:
            async with sessions() as session, session.begin():
                await request_listing(
                    session,
                    user_id="google-lister",
                    harness="google",
                    kind=CredentialKind.API_KEY,
                    version="*",
                    asked=credential.credential_id,
                    sign_in=credential.credential_id,
                )
        assert await service.list_cli_models() == 1
        async with sessions() as session:
            listing = await read_listing(
                session, user_id="google-lister", harness="google"
            )
        assert listing.requested == []
        entry = listing.versions["*"][str(credential.credential_id)]
        assert [model["id"] for model in entry["models"]] == [expected_model]
        assert entry["reason"] is None
    assert len(requests) == 2


@pytest.mark.parametrize("request_before_start", [True, False])
async def test_isolated_worker_lists_a_new_credential_without_the_vm_switch(
    isolated_engine, tmp_path, monkeypatch, request_before_start
) -> None:
    """The real service stores a saved credential's models with the VM switch off."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    vault = LocalFileSecretStore(tmp_path / "vault")
    settings = Settings(
        _env_file=None, data_dir=tmp_path, cli_model_listing_enabled=False
    )
    services = replace(build_services(settings), secrets=vault)
    api = ApiSettings(
        _env_file=None,
        database_url="postgresql+asyncpg://ge:ge@localhost:5432/ge_test_dev_alice",
        cloud_sql_instance="",
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    binary = tmp_path / "bin" / "agy"
    binary.parent.mkdir()
    models = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/cli_listing/agy-1.2.14-models.tsv"
    )
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo 1.2.14; exit 0; fi\n'
        'test -s "$HOME/.gemini/antigravity-cli/antigravity-oauth-token" || exit 9\n'
        f'cat "{models}"\n'
    )
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary.parent}:/usr/bin:/bin")
    async with sessions() as session, session.begin():
        session.add(User(user_id="isolated-lister", role=Role.CONTRIBUTOR))
        await session.flush()
        credential = await register_credential(
            session,
            vault,
            user_id="isolated-lister",
            provider=CredentialProvider.ANTIGRAVITY,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            secret='{"access_token":"isolated-access","refresh_token":"isolated-refresh"}',
            salt="isolated-listing-test",
            label="Isolated sign-in",
        )
        if request_before_start:
            await request_listing(
                session,
                user_id="isolated-lister",
                harness="antigravity-cli",
                kind=CredentialKind.OAUTH_SUBSCRIPTION,
                version="1.2.14",
                asked=credential.credential_id,
            )
    service = JobService(sessions, services, WorkerSettings(_env_file=None))

    assert service.cli_model_listing_enabled is True
    if not request_before_start:
        assert await service.request_stale_cli_lists() == 1
    assert await service.list_cli_models() == 1

    async with sessions() as session:
        listing = await read_listing(
            session, user_id="isolated-lister", harness="antigravity-cli"
        )
    assert listing.requested == []
    assert listing.versions["1.2.14"]["oauth_subscription"]["models"]
    assert settings.cli_model_listing_enabled is False


@pytest.mark.parametrize(
    ("database_url", "cloud_sql_instance"),
    [
        ("", ""),
        ("postgresql+asyncpg://ge:ge@localhost:5432/ge", ""),
        ("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_ticket", ""),
        ("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_dev_", ""),
        ("postgresql+asyncpg://ge:ge@shared.example/ge_test_dev_alice", ""),
        ("postgresql+asyncpg://ge:ge@localhost/ge_test_dev_alice", "p:r:i"),
        ("postgresql+asyncpg://ge:ge@localhost/ge_test_dev_alice?host=shared", ""),
        ("postgresql+asyncpg://ge:ge@localhost/ge_test_dev_alice?dsn=shared", ""),
        ("mysql://ge:ge@localhost/ge_test_dev_alice", ""),
    ],
)
async def test_a_worker_without_the_switch_cannot_list_outside_its_isolated_db(
    database_url, cloud_sql_instance, monkeypatch, tmp_path
) -> None:
    """Shared databases stay disabled in the consumer and both service guards."""
    api = ApiSettings(
        _env_file=None,
        database_url=database_url,
        cloud_sql_instance=cloud_sql_instance,
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    settings = Settings(
        _env_file=None, data_dir=tmp_path, cli_model_listing_enabled=False
    )
    service = object.__new__(JobService)
    service._services = SimpleNamespace(settings=settings)

    assert service.cli_model_listing_enabled is False
    assert await service.list_cli_models() == 0
    assert await service.request_stale_cli_lists() == 0


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_isolated_loopback_addresses_enable_the_consumer(host, monkeypatch, tmp_path):
    """Every address the isolated dev database contract accepts activates listing."""
    api = ApiSettings(
        _env_file=None,
        database_url=f"postgresql+asyncpg://ge:ge@{host}:5432/ge_test_dev_alice",
        cloud_sql_instance="",
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    service = object.__new__(JobService)
    service._services = SimpleNamespace(
        settings=Settings(
            _env_file=None, data_dir=tmp_path, cli_model_listing_enabled=False
        )
    )

    assert service.cli_model_listing_enabled is True


def test_the_existing_switch_still_enables_the_shared_database(monkeypatch, tmp_path):
    """The deployed VM's explicit switch retains its existing authority."""
    api = ApiSettings(
        _env_file=None,
        database_url="postgresql+asyncpg://ge:ge@localhost/ge",
        cloud_sql_instance="p:r:i",
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    service = object.__new__(JobService)
    service._services = SimpleNamespace(
        settings=Settings(
            _env_file=None, data_dir=tmp_path, cli_model_listing_enabled=True
        )
    )

    assert service.cli_model_listing_enabled is True
