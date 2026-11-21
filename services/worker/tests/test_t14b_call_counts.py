"""Provider calls across the four-key credential-listing flow."""

from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_cli_model_listing import FakeCli, _deps

from ge_api.db.tables import User, UserCredential
from ge_api.services.credentials import (
    register_credential,
    validate_credential_material,
)
from ge_api.services.model_catalogs import credential_models_catalog
from ge_api.services.user_cli_models import (
    read_listing,
    request_sign_in_listings,
    request_unlisted_groups,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.adapters.provider_http_catalogs import OpenAICompatibleModelsCatalog
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.user import Role
from ge_worker.cli_model_listing import run_listing_sweep


@pytest.fixture
def sessions(isolated_engine):
    """Committed sessions on this test's own database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


@pytest.fixture
def store(tmp_path):
    """A local vault for this test's synthetic credentials."""
    return LocalFileSecretStore(tmp_path / "vault")


async def test_four_key_provider_call_counts(
    isolated_engine, sessions, store, tmp_path
):
    """Count the real provider adapter's requests in each event-driven stage."""
    body = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
    ).read_bytes()
    calls = []

    def respond(request):
        """Count each request and supply the recorded provider list."""
        calls.append(request.url.path)
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        async with sessions() as session, session.begin():
            session.add(User(user_id="call-counts", role=Role.CONTRIBUTOR))
        ids = []
        for i in range(4):
            secret = "sk-deepseek-" + f"Q{i}w9e8r7" * 5
            listed = await validate_credential_material(
                CredentialProvider.DEEPSEEK,
                CredentialKind.API_KEY,
                secret,
                store,
                http=http,
            )
            async with sessions() as session, session.begin():
                key = await register_credential(
                    session,
                    store,
                    user_id="call-counts",
                    provider=CredentialProvider.DEEPSEEK,
                    kind=CredentialKind.API_KEY,
                    secret=secret,
                    salt="t14b-counts",
                    label=f"key {i}",
                    listed=listed,
                )
                ids.append(key.credential_id)
        add = len(calls)
        calls.clear()
        async with sessions() as session, session.begin():
            await request_sign_in_listings(
                session,
                user_id="call-counts",
                credential_id=ids[0],
                provider=CredentialProvider.DEEPSEEK,
                kind=CredentialKind.API_KEY,
            )
        refresh = len(calls)
        cli = FakeCli(tmp_path, "exit 99", "never")
        deps = _deps(isolated_engine, store, tmp_path, cli, http)
        assert await run_listing_sweep(deps, limit=4) == 1
        refresh_sweep = len(calls)
        calls.clear()
        source = OpenAICompatibleModelsCatalog(
            MODEL_PROVIDERS["deepseek"], store, transport=http
        )
        service = ModelCatalogService({"deepseek": source}, MODEL_PROVIDERS)
        async with sessions() as session:
            for key_id in ids:
                credential = await session.get(UserCredential, key_id)
                catalog = await credential_models_catalog(session, service, credential)
                assert {model.provider_model_id for model in catalog.models} == {
                    "deepseek-flash",
                    "deepseek-v4-pro",
                }
        page = len(calls)
        calls.clear()
        async with sessions() as session, session.begin():
            row = await read_listing(session, user_id="call-counts", harness="deepseek")
            row.versions = {}
            row.requested = []
            await session.flush()
            await request_unlisted_groups(session, baked={"deepseek": "*"})
        while await run_listing_sweep(deps, limit=4):
            pass
        sweep = len(calls)
    counts = (add, refresh, refresh_sweep, page, sweep)
    print(f"four-key calls add/refresh/refresh-sweep/page/start-sweep={counts}")
    assert counts == (4, 0, 1, 0, 4)
