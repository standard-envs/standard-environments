"""API start-up pieces that need no database: settings and cleanup."""

import asyncio
import gc
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from starlette.requests import Request

import ge_api.main as main_module
from ge_api.deps import get_api_config
from ge_api.main import create_app, lifespan
from ge_api.performance import _count_gc
from ge_api.settings import ApiSettings
from ge_api.testing import configure_test_database_url, test_database_url
from ge_core.config import get_settings


@pytest.fixture(autouse=True)
def _a_named_database(monkeypatch) -> None:
    """Give settings a URL that nothing here connects to; mute background probes."""
    monkeypatch.setenv("GE_API_DATABASE_URL", test_database_url())
    monkeypatch.setattr(main_module, "schedule_live_report", lambda *_: [])
    monkeypatch.setattr(main_module.SiteCountsPublisher, "start", lambda *_: None)


async def test_lifespan_closes_primary_storage_when_artifact_storage_build_fails(
    monkeypatch,
) -> None:
    events: list[str] = []

    class PrimaryStorage:
        async def close(self) -> None:
            events.append("primary storage closed")

    def fail_artifact_storage(_settings):
        raise RuntimeError("artifact storage build failed")

    async def dispose_engine() -> None:
        events.append("engine disposed")

    monkeypatch.setattr(
        main_module,
        "build_services",
        lambda *_args, **_kwargs: SimpleNamespace(
            storage=PrimaryStorage(), secrets=None
        ),
    )
    monkeypatch.setattr(main_module, "build_object_storage", fail_artifact_storage)
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    app = create_app(ApiSettings())

    with pytest.raises(RuntimeError, match="artifact storage build failed"):
        async with lifespan(app):
            pass

    assert events == ["primary storage closed", "engine disposed"]


def test_api_mcp_catalog_root_is_explicit_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_API_MCP_CATALOG_ROOT", str(tmp_path))

    assert ApiSettings().mcp_catalog_root == tmp_path


def test_api_config_dependency_uses_app_scoped_settings() -> None:
    configured = ApiSettings(trial_artifact_snapshot_max_bytes=1234)
    app = create_app(configured)
    request = Request({"type": "http", "app": app})

    assert get_api_config(request) is configured


def test_test_database_configuration_invalidates_preimported_settings(
    monkeypatch,
) -> None:
    from ge_api.settings import get_api_settings

    monkeypatch.setenv(
        "GE_API_DATABASE_URL", "postgresql+asyncpg://ge:ge@localhost:5432/ge"
    )
    get_api_settings.cache_clear()
    assert get_api_settings().database_url.endswith("/ge")

    configure_test_database_url("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_ci")

    assert get_api_settings().database_url.endswith("/ge_test_ci")


def test_credential_model_catalog_keys_must_be_unique() -> None:
    duplicate = {
        "provider": "openai",
        "kind": "oauth_subscription",
        "choices": ["openai/gpt-5.4"],
    }

    with pytest.raises(ValidationError, match="provider/kind keys must be unique"):
        ApiSettings(credential_model_catalogs=[duplicate, duplicate])


async def test_a_failed_start_up_still_removes_the_step_timer(
    tmp_path: Path, monkeypatch
) -> None:
    """When start-up raises before the lifespan yields, the step timer still comes off:
    the task factory is restored and the GC callback removed."""

    def fail_artifact_storage(_settings):
        """Fail the first start-up step, as a bad storage setting would."""
        raise RuntimeError("artifact storage build failed")

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main_module, "build_object_storage", fail_artifact_storage)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="artifact storage build failed"):
            async with lifespan(create_app(ApiSettings())):
                pass
    finally:
        get_settings.cache_clear()
    assert asyncio.get_running_loop().get_task_factory() is None
    assert _count_gc not in gc.callbacks


def test_routers_package_lazy_exports_and_unknown_attribute() -> None:
    """`ge_api.routers` resolves every `__all__` export lazily and rejects unknowns."""
    import importlib

    import ge_api.routers as routers

    assert sorted(routers.__all__) == dir(routers)
    for name in routers.__all__:
        assert routers.__getattr__(name) is importlib.import_module(
            f"ge_api.routers.{name}"
        )
    with pytest.raises(AttributeError):
        routers.__getattr__("no_such_router")
