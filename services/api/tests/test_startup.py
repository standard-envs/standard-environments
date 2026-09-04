"""The HTTP control plane does not require the optional execution binary."""

import os
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from test_harbor_dataset_import_cli import canonical_write_args, stub_canonical_write

import ge_api.main as main_module
import ge_core.adapters.factory as storage_factory
from ge_api import cli
from ge_api.main import create_app, lifespan
from ge_api.settings import ApiSettings
from ge_api.testing import configure_test_database_url
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import IdentityBackend, IdentitySettings, get_settings

GCS_BUCKET = "ticket-119-cas"
GCS_KWARGS: dict[str, object] = {
    "project": "ticket-119-project",
    "signing_service_account": "storage-signer@example.iam.gserviceaccount.com",
    # The layered-upload pool size, forwarded from `StorageSettings`. Asserted
    # rather than defaulted so that the API process and the CLI are pinned to
    # building storage the *same* way -- which is the whole point of the two
    # tests below.
    "upload_concurrency": 32,
}


class RecordingGcsStorage:
    """Stands in for the real GCS adapter, which needs credentials to build."""

    def __init__(self, bucket: str, **kwargs: object) -> None:
        self.bucket = bucket
        self.kwargs = kwargs


class RestlessRequest:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = {name.lower(): value for name, value in headers.items()}

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


class RecordingRestlessClient:
    def mask(self, value: str | None) -> str | None:
        return f"masked:{value}" if value is not None else None


async def _invoke_asgi_path(application: ASGIApp, path: str) -> None:
    messages = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive() -> Message:
        return messages.pop()

    async def send(_message: Message) -> None:
        return None

    scope = cast(Scope, {"type": "http", "path": path})
    await application(scope, cast(Receive, receive), cast(Send, send))


def configure_gcs_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> list[tuple[str, dict[str, object]]]:
    """Point the process at a configured GCS backend and record what it builds."""
    constructed: list[tuple[str, dict[str, object]]] = []

    def record(bucket: str, **kwargs: object) -> RecordingGcsStorage:
        constructed.append((bucket, kwargs))
        return RecordingGcsStorage(bucket, **kwargs)

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GE_STORAGE__BACKEND", "gcs")
    monkeypatch.setenv("GE_STORAGE__BUCKET", GCS_BUCKET)
    monkeypatch.setenv("GE_STORAGE__PROJECT", str(GCS_KWARGS["project"]))
    monkeypatch.setenv(
        "GE_STORAGE__SIGNING_SERVICE_ACCOUNT",
        str(GCS_KWARGS["signing_service_account"]),
    )
    monkeypatch.setattr(storage_factory, "GcsStorage", record)
    return constructed


async def test_api_only_process_starts_without_harbor(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(
        "GE_RUNNER__HARBOR_BIN", str(tmp_path / "not-installed" / "harbor")
    )
    get_settings.cache_clear()
    try:
        app = create_app(ApiSettings())
        async with lifespan(app):
            assert isinstance(app.state.services.runner, LocalHarborRunner)
    finally:
        # Do not leak a Settings object pointing at tmp_path into a later test
        # when collection order or randomization changes.
        get_settings.cache_clear()


async def test_lifespan_disposes_engine_when_listener_close_fails(monkeypatch) -> None:
    events: list[str] = []

    class FailingListener:
        def __init__(self, *_args) -> None:
            return None

        async def start(self) -> None:
            events.append("started")

        async def close(self) -> None:
            events.append("close failed")
            raise RuntimeError("listener close failed")

    async def dispose_engine() -> None:
        events.append("engine disposed")

    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", FailingListener)
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    app = create_app(ApiSettings())

    with pytest.raises(RuntimeError, match="listener close failed"):
        async with lifespan(app):
            pass

    assert events == ["started", "close failed", "engine disposed"]


def test_api_mcp_catalog_root_is_explicit_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_API_MCP_CATALOG_ROOT", str(tmp_path))

    assert ApiSettings().mcp_catalog_root == tmp_path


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


async def test_restless_capture_boundary_excludes_relay_plugin_paths() -> None:
    calls: list[str] = []

    async def application(_scope: Scope, _receive: Receive, _send: Send) -> None:
        calls.append("application")

    async def monitored_application(
        _scope: Scope, _receive: Receive, _send: Send
    ) -> None:
        calls.append("monitored")

    boundary = main_module._RestlessCaptureBoundary(application, monitored_application)

    await _invoke_asgi_path(boundary, "/relay/plugin/restricted-operator-secret")

    assert calls == ["application"]


async def test_restless_capture_boundary_monitors_ordinary_paths() -> None:
    calls: list[str] = []

    async def application(_scope: Scope, _receive: Receive, _send: Send) -> None:
        calls.append("application")

    async def monitored_application(
        _scope: Scope, _receive: Receive, _send: Send
    ) -> None:
        calls.append("monitored")

    boundary = main_module._RestlessCaptureBoundary(application, monitored_application)

    await _invoke_asgi_path(boundary, "/health")

    assert calls == ["monitored"]


@pytest.mark.parametrize(
    ("identity", "headers", "expected_owner"),
    [
        (
            IdentitySettings(dev_header="X-Ambient-User"),
            {"X-Ambient-User": "configured-user"},
            {"id": "configured-user"},
        ),
        (
            IdentitySettings(dev_default_user_id="default-user"),
            {},
            {"id": "default-user"},
        ),
        (
            IdentitySettings(dev_default_user_id=None),
            {},
            None,
        ),
        (
            IdentitySettings(dev_default_user_id="default-user"),
            {"X-Dev-User": "   "},
            {"id": "default-user"},
        ),
        (
            IdentitySettings(dev_default_user_id="default-user"),
            {"X-Dev-User": ""},
            {"id": "default-user"},
        ),
        (
            IdentitySettings(dev_header="X-Ambient-User"),
            {
                "Authorization": "Bearer ge-sk-bearer-user",
                "X-Ambient-User": "header-user",
            },
            None,
        ),
        (
            IdentitySettings(backend=IdentityBackend.OIDC),
            {"X-Dev-User": "dev-user"},
            None,
        ),
    ],
)
def test_restless_owner_follows_configured_identity(
    identity: IdentitySettings,
    headers: dict[str, str],
    expected_owner: dict[str, str] | None,
) -> None:
    request_context = main_module._restless_request_context_factory(
        RecordingRestlessClient(),  # type: ignore[arg-type]
        identity,
    )

    context = request_context(RestlessRequest(headers))  # type: ignore[arg-type]

    assert context["api_key"] == (
        f"masked:{headers['Authorization']}" if "Authorization" in headers else None
    )
    assert context.get("owner") == expected_owner


async def test_api_process_starts_with_configured_gcs_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructed = configure_gcs_environment(monkeypatch, tmp_path)
    get_settings.cache_clear()
    try:
        app = create_app(ApiSettings())
        async with lifespan(app):
            assert isinstance(app.state.services.storage, RecordingGcsStorage)
    finally:
        get_settings.cache_clear()

    assert constructed == [(GCS_BUCKET, GCS_KWARGS)]


async def test_api_and_canonical_cli_share_object_storage_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One configured backend serves API startup and canonical publication.

    The CLI is driven through its real write path rather than through a helper
    import, because the claim is about the publisher the operator's command
    actually constructs: a canonical import that reached a second factory --
    or a local default -- would write the corpus somewhere the API cannot read.
    """
    reached: dict[str, Any] = {}
    constructed = configure_gcs_environment(monkeypatch, tmp_path)
    stub_canonical_write(monkeypatch, reached)
    get_settings.cache_clear()
    try:
        app = create_app(ApiSettings())
        async with lifespan(app):
            api_storage = app.state.services.storage
        assert await cli._run_dataset(canonical_write_args()) == 0
    finally:
        get_settings.cache_clear()

    cli_storage = reached["storage"]
    assert isinstance(api_storage, RecordingGcsStorage)
    assert isinstance(cli_storage, RecordingGcsStorage)
    assert constructed == [(GCS_BUCKET, GCS_KWARGS), (GCS_BUCKET, GCS_KWARGS)]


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
