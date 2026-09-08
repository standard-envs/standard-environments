"""API test configuration.

Fixtures are imported from `ge_api.testing` rather than declared here, so the
worker suite gets the identical database, migrations, and user rows. Imported
by name rather than via `pytest_plugins` because that directive is only honored
in a root conftest, and putting it there would load this module for every suite
in the monorepo -- including packages that have nothing to do with the API.
"""

import pytest

from ge_api.testing import (  # noqa: F401 -- re-exported as fixtures
    _reset_settings_cache,
    anyio_backend,
    api_app,
    bundle_dir,
    bundle_storage,
    client,
    database_url,
    engine,
    isolated_engine,
    migrated_database,
    pass_gate,
    session,
    users,
)


def fake_live_catalog_service(**slugs_by_provider: list[str]):
    """Hermetic live catalogs by provider id (191): CI has no CLIs or keys."""
    from ge_core.adapters.model_catalogs import build_model_catalog_service
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog

    def source_for(provider_id: str, slugs: list[str]):
        row = MODEL_PROVIDERS[provider_id]

        class _Fake:
            def __init__(self, provider, *args, **kwargs) -> None:
                del provider, args, kwargs

            async def list_models(self, credential, freshness) -> ModelCatalog:
                del credential, freshness
                return ModelCatalog(
                    provider=row.credential_provider,
                    credential_id=None,
                    endpoint=f"fake {provider_id}",
                    freshness=CatalogFreshness.FRESH,
                    models=tuple(
                        CatalogModel(
                            provider_model_id=slug,
                            harbor_model_name=row.harbor_model_name(slug),
                            display_name=slug,
                        )
                        for slug in slugs
                    ),
                    observed_at=None,
                    fresh_until=None,
                    stale_until=None,
                    provider_total=len(slugs),
                )

        return _Fake

    class _NoOpenRouterGateway:
        """`model_gateway` placeholder for callers not passing `openrouter=`:
        193's public catalog now reaches it even with no caller credential."""

        async def list_models(self, credential, freshness) -> ModelCatalog:
            from ge_core.adapters.model_catalogs import unavailable_catalog
            from ge_core.ports.model_gateway import CatalogUnavailableReason

            del credential, freshness
            return unavailable_catalog(
                MODEL_PROVIDERS["openrouter"],
                "openrouter (unexercised fake)",
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
            )

    fakes = {pid: source_for(pid, slugs) for pid, slugs in slugs_by_provider.items()}
    return build_model_catalog_service(
        _NoOpenRouterGateway(),
        cli_adapters={pid: fake for pid, fake in fakes.items() if pid == "codex"},
        secret_store=object(),
        http_adapters={pid: fake for pid, fake in fakes.items() if pid != "codex"},
    )


@pytest.fixture
def fake_catalogs(request):
    """Install `fake_live_catalog_service(...)` as the app's catalog dependency."""
    from ge_api.deps import get_model_catalogs

    app = request.getfixturevalue("api_app")

    def install(**slugs_by_provider: list[str]):
        service = fake_live_catalog_service(**slugs_by_provider)
        app.dependency_overrides[get_model_catalogs] = lambda: service
        return service

    yield install
    app.dependency_overrides.pop(get_model_catalogs, None)
