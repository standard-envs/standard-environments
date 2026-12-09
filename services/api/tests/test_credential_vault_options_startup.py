"""Zero snapshot publishers are started only when Zero is enabled."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import ge_api.main as main_module
from ge_api.main import create_app, lifespan
from ge_api.settings import ApiSettings
from ge_api.testing import test_database_url as _test_database_url


@pytest.fixture(autouse=True)
def _isolate_startup_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep startup tests on the named test DSN and suppress unrelated probes."""
    monkeypatch.setenv("GE_API_DATABASE_URL", _test_database_url())
    monkeypatch.setattr(main_module, "schedule_live_report", lambda *_: [])
    monkeypatch.setattr(main_module.SiteCountsPublisher, "start", lambda *_: None)


@pytest.mark.parametrize("zero_enabled", [False, True])
async def test_startup_stores_zero_snapshots_only_when_zero_is_enabled(
    zero_enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup writes options and cards and schedules the source checks and the
    harness catalog."""

    class StopAfterSnapshot(Exception):
        """Stop startup immediately after the options persistence branch."""

    sessionmaker = object()
    services = SimpleNamespace(
        storage=SimpleNamespace(close=AsyncMock()),
        secrets=SimpleNamespace(close=AsyncMock()),
    )
    settings = ApiSettings(zero_enabled=zero_enabled)
    core_settings = SimpleNamespace(
        identity=SimpleNamespace(backend="dev_header", api_key_prefix="test")
    )
    persist_options = AsyncMock()
    publish_cards = AsyncMock()
    publish_sources = AsyncMock()
    publish_catalog = AsyncMock()
    start_background = Mock()

    def stop_after_snapshot(_settings):
        """Skip the rest of API initialization after checking startup wiring."""
        raise StopAfterSnapshot

    monkeypatch.setattr(main_module, "get_settings", Mock(return_value=core_settings))
    monkeypatch.setattr(
        main_module, "get_sessionmaker", Mock(return_value=sessionmaker)
    )
    monkeypatch.setattr(main_module, "DatabasePrincipalRepository", Mock())
    monkeypatch.setattr(main_module, "ApiKeyRepository", Mock())
    monkeypatch.setattr(main_module, "PostgresHandleStore", Mock())
    monkeypatch.setattr(main_module, "build_services", Mock(return_value=services))
    monkeypatch.setattr(
        main_module, "persist_deployment_credential_options", persist_options
    )
    monkeypatch.setattr(main_module, "publish_plugin_cards", publish_cards)
    monkeypatch.setattr(main_module, "publish_plugin_sources", publish_sources)
    monkeypatch.setattr(main_module, "publish_harness_catalog", publish_catalog)
    monkeypatch.setattr(main_module, "run_beside", start_background)
    monkeypatch.setattr(main_module, "build_object_storage", stop_after_snapshot)
    monkeypatch.setattr(main_module, "start_cpu_line", Mock())
    monkeypatch.setattr(main_module.studio_control_router, "stop_loads", AsyncMock())
    monkeypatch.setattr(main_module, "stop_beside", AsyncMock())
    monkeypatch.setattr(main_module, "cancel_live_report", AsyncMock())
    monkeypatch.setattr(main_module, "dispose_engine", AsyncMock())
    for setter in (
        "set_rebuild_starter",
        "set_score_drain_starter",
        "set_gateway_cleanup_starter",
        "set_round_registry_starter",
        "set_catalog_search",
    ):
        monkeypatch.setattr(main_module, setter, Mock())
    app = create_app(settings)

    with pytest.raises(StopAfterSnapshot):
        async with lifespan(app):
            pass

    if zero_enabled:
        persist_options.assert_awaited_once_with(sessionmaker, services)
        publish_cards.assert_awaited_once_with(sessionmaker)
        (bootstrap, _), (catalog, _) = (
            call.args for call in start_background.call_args_list
        )
        publish_sources.assert_not_awaited()
        publish_catalog.assert_not_awaited()
        await bootstrap()
        publish_sources.assert_awaited_once_with(sessionmaker, services)
        await catalog()
        publish_catalog.assert_awaited_once_with(sessionmaker)
    else:
        persist_options.assert_not_awaited()
        publish_cards.assert_not_awaited()
        start_background.assert_not_called()
        publish_sources.assert_not_awaited()
        publish_catalog.assert_not_awaited()
    assert app.state.sessionmaker is sessionmaker
    assert app.state.services is services
