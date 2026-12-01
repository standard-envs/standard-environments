"""API test configuration.

Fixtures are imported from `ge_api.testing` rather than declared here, so the
worker suite gets the identical database, migrations, and user rows. Imported
by name rather than via `pytest_plugins` because that directive is only honored
in a root conftest, and putting it there would load this module for every suite
in the monorepo -- including packages that have nothing to do with the API.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.services.catalog_search import CatalogIndex, set_catalog_search
from ge_api.services.catalog_search_build import read_catalog_into
from ge_api.testing import (  # noqa: F401 -- re-exported as fixtures
    _reset_settings_cache,
    anyio_backend,
    api_app,
    bundle_dir,
    bundle_storage,
    client,
    credential_guard,
    database_url,
    engine,
    isolated_engine,
    migrated_database,
    pass_gate,
    published_corpus_images,
    session,
    users,
)


@pytest.fixture(autouse=True)
def _ready_local_docker(monkeypatch) -> None:
    """No API test reaches the host's Docker daemon; a test of the probe restores
    `run_groups_api_support._REAL_REQUIRE_LOCAL_DOCKER` itself."""

    async def ready() -> None:
        """Report the local Docker lane as reachable."""
        return None

    monkeypatch.setattr("ge_api.services.run_group_lanes.require_local_docker", ready)


@pytest.fixture(autouse=True)
def _fresh_log_admission(monkeypatch) -> None:
    """A prior test's log read cannot rate-limit this one."""
    from ge_api.routers import jobs
    from ge_api.services.job_logs import LogReadAdmission

    monkeypatch.setattr(jobs, "LOG_READS", LogReadAdmission())


@pytest.fixture
def give_compaction_setting(monkeypatch):
    """A function that puts a compaction setting on one registry row, entered the
    way a real row enters one: its `compaction` field, beside the channel."""
    from dataclasses import replace

    from ge_core.harbor import provider_support
    from ge_core.harbor.compaction import CompactionSetting

    def give(harness: str, **fields) -> None:
        """Replace *harness*'s row with one that states a compaction setting."""
        row = provider_support.PINNED_HARNESS_PROVIDER_SUPPORT[harness]
        setting = CompactionSetting(
            **(fields or {"env": {"FIXTURE_COMPACT_AT": "{compact_at}"}})
        )
        monkeypatch.setitem(
            provider_support.PINNED_HARNESS_PROVIDER_SUPPORT,
            harness,
            replace(row, compaction=setting),
        )

    return give


@pytest.fixture
def compacting_goose(give_compaction_setting) -> str:
    """Goose with a compaction setting on its registry row."""
    give_compaction_setting("goose")
    return "goose"


def fake_live_catalog_service(**slugs_by_provider: list):
    """Hermetic live catalogs by provider id (191): CI has no keys. An entry is
    a slug, or `(slug, efforts)`; stored CLI lists use `seed_cli_listing`."""
    from ge_core.adapters.model_catalogs import build_model_catalog_service
    from ge_core.models.model_providers import MODEL_PROVIDERS, CatalogSource
    from ge_core.ports.model_gateway import CatalogFreshness, CatalogModel, ModelCatalog

    listed = [
        pid
        for pid in slugs_by_provider
        if MODEL_PROVIDERS[pid].catalog_source is CatalogSource.USER_LISTED
    ]
    assert not listed, f"{listed} read stored lists: seed them with seed_cli_listing"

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
                            efforts=tuple(efforts),
                        )
                        for slug, efforts in (
                            entry if isinstance(entry, tuple) else (entry, ())
                            for entry in slugs
                        )
                    ),
                    observed_at=None,
                    fresh_until=None,
                    stale_until=None,
                    provider_total=len(slugs),
                )

        return _Fake

    from ge_api.testing import InertOpenRouterGateway as _NoOpenRouterGateway

    fakes = {pid: source_for(pid, slugs) for pid, slugs in slugs_by_provider.items()}
    return build_model_catalog_service(
        _NoOpenRouterGateway(), secret_store=object(), http_adapters=fakes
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


@pytest.fixture
def index_catalog(tmp_path_factory):
    """Build the real search index from what a test's session sees, and serve it."""
    root = tmp_path_factory.mktemp("catalog-index")

    async def build(db) -> None:
        """Index the catalog as it stands; call again after changing it."""
        target = root / uuid4().hex
        await db.flush()
        await read_catalog_into(db, target)
        set_catalog_search(SimpleNamespace(index=CatalogIndex(target, target.name)))

    yield build
    set_catalog_search(None)
