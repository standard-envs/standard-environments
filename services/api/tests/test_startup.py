"""API start-up pieces that need no database: restless requests, settings, cleanup."""

import asyncio
import gc
import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pydantic import ValidationError
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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


class RestlessRequest:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = {name.lower(): value for name, value in headers.items()}

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


class RecordingRestlessClient:
    def mask(self, value: str | None) -> str | None:
        return f"masked:{value}" if value is not None else None


async def _invoke_asgi_path(
    application: ASGIApp,
    path: str,
    *,
    method: str = "GET",
    query_string: bytes = b"",
) -> None:
    messages = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive() -> Message:
        return messages.pop()

    async def send(_message: Message) -> None:
        return None

    scope = cast(
        Scope,
        {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query_string,
        },
    )
    await application(scope, cast(Receive, receive), cast(Send, send))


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


def test_restless_key_loads_from_dotenv_without_leaking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "restless-dotenv-secret"
    env_file = tmp_path / ".env"
    env_file.write_text(f"RESTLESS_KEY={key}\n")
    monkeypatch.delenv("RESTLESS_KEY", raising=False)

    settings = ApiSettings(_env_file=env_file)

    assert settings.restless_key is not None
    assert settings.restless_key.get_secret_value() == key
    assert "RESTLESS_KEY" not in os.environ
    assert key not in repr(settings)
    assert "restless_key" not in settings.model_dump()


def test_restless_client_prefers_explicit_environment_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("RESTLESS_KEY=dotenv-secret\n")
    monkeypatch.setenv("RESTLESS_KEY", "environment-secret")
    captured: list[str | None] = []
    monkeypatch.setattr(
        main_module.restless,
        "Restless",
        lambda key: captured.append(key),
    )

    settings = ApiSettings(_env_file=env_file)
    main_module._build_restless_client(settings)

    assert captured == ["environment-secret"]


@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/health/ready",
    ],
)
async def test_restless_capture_boundary_monitors_allowlisted_paths(path: str) -> None:
    calls: list[str] = []

    async def application(_scope: Scope, _receive: Receive, _send: Send) -> None:
        calls.append("application")

    async def monitored_application(
        _scope: Scope, _receive: Receive, _send: Send
    ) -> None:
        calls.append("monitored")

    boundary = main_module._RestlessCaptureBoundary(application, monitored_application)

    await _invoke_asgi_path(boundary, path)

    assert calls == ["monitored"]


@pytest.mark.parametrize(
    ("path", "method", "query_string"),
    [
        ("/settings/endpoints", "POST", b""),
        ("/relay/plugin/restricted-operator-secret", "POST", b""),
        ("/health/whoami", "GET", b""),
        ("/health", "POST", b""),
        ("/health", "GET", b"diagnostic=private"),
    ],
)
async def test_restless_capture_boundary_bypasses_unreviewed_requests(
    path: str, method: str, query_string: bytes
) -> None:
    calls: list[str] = []

    async def application(_scope: Scope, _receive: Receive, _send: Send) -> None:
        calls.append("application")

    async def monitored_application(
        _scope: Scope, _receive: Receive, _send: Send
    ) -> None:
        calls.append("monitored")

    boundary = main_module._RestlessCaptureBoundary(application, monitored_application)

    await _invoke_asgi_path(
        boundary,
        path,
        method=method,
        query_string=query_string,
    )

    assert calls == ["application"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Dev-User": "dev-user"},
        {"Authorization": "Basic opaque", "X-Dev-User": "dev-user"},
        {"Authorization": "Bearer ge-sk-bearer-user"},
    ],
)
def test_restless_context_does_not_infer_owner(headers: dict[str, str]) -> None:
    request_context = main_module._restless_request_context_factory(
        RecordingRestlessClient(),  # type: ignore[arg-type]
    )

    context = request_context(RestlessRequest(headers))  # type: ignore[arg-type]

    assert context["api_key"] == (
        f"masked:{headers['Authorization']}" if "Authorization" in headers else None
    )
    assert "owner" not in context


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
