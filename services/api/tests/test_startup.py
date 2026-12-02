"""The HTTP control plane does not require the optional execution binary."""

import asyncio
import gc
import json
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from test_harbor_dataset_import_cli import canonical_write_args, stub_canonical_write

import ge_api.db.background as background
import ge_api.main as main_module
import ge_api.services.analyze_rebuild as analyze_rebuild
import ge_api.services.round_registry_ask as round_registry_ask
import ge_api.services.score_drain as score_drain
import ge_core.adapters.factory as storage_factory
from ge_api import cli
from ge_api.deps import get_api_config
from ge_api.main import create_app, lifespan
from ge_api.performance import SLOW_STEP_CPU_SECONDS, _count_gc
from ge_api.settings import ApiSettings
from ge_api.testing import configure_test_database_url, test_database_url
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import get_settings
from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE

GCS_BUCKET = "ticket-119-cas"


@pytest.fixture(autouse=True)
def _a_named_database(monkeypatch) -> None:
    """Use the isolated database and suppress unrelated background probes."""
    monkeypatch.setenv("GE_API_DATABASE_URL", test_database_url())
    monkeypatch.setattr(main_module, "schedule_live_report", lambda *_: [])
    monkeypatch.setattr(main_module.SiteCountsPublisher, "start", lambda *_: None)


GCS_KWARGS: dict[str, object] = {
    "project": "ticket-119-project",
    "signing_service_account": "storage-signer@example.iam.gserviceaccount.com",
    # The HTTP and layered-upload pool sizes, forwarded from `StorageSettings`. Asserted
    # rather than defaulted so that the API process and the CLI are pinned to
    # building storage the *same* way -- which is the whole point of the two
    # tests below.
    "http_pool_size": DEFAULT_HTTP_POOL_SIZE,
    "upload_concurrency": 32,
    "upload_chunk_bytes": 8 * 1024 * 1024,
}


class RecordingGcsStorage:
    """Stands in for the real GCS adapter, which needs credentials to build."""

    def __init__(self, bucket: str, **kwargs: object) -> None:
        self.bucket = bucket
        self.kwargs = kwargs
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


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


@pytest.mark.parametrize("zero_enabled", [False, True])
async def test_startup_stores_deployment_options_only_when_zero_is_enabled(
    zero_enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API lifespan writes the Zero options row with its configured ports."""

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
    monkeypatch.setattr(main_module, "build_object_storage", stop_after_snapshot)
    monkeypatch.setattr(main_module, "start_cpu_line", Mock())
    monkeypatch.setattr(main_module.studio_control_router, "stop_loads", AsyncMock())
    monkeypatch.setattr(main_module, "stop_beside", AsyncMock())
    monkeypatch.setattr(main_module, "cancel_live_report", AsyncMock())
    monkeypatch.setattr(main_module, "dispose_engine", AsyncMock())
    for setter in (
        "set_dispatcher_waker",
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
    else:
        persist_options.assert_not_awaited()
    assert app.state.sessionmaker is sessionmaker
    assert app.state.services is services


async def test_lifespan_disposes_engine_when_listener_close_fails(monkeypatch) -> None:
    events: list[str] = []

    class FailingListener:
        connected = False

        def __init__(self, *_args, **_kwargs) -> None:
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


async def test_lifespan_ends_its_start_pass_before_disposing_the_engine(
    monkeypatch,
) -> None:
    """The API's start runs the start pass, the drain's ask and the registry's ask on
    its own sessions; a pass still reading at shutdown ends before engine disposal."""
    loop = asyncio.get_running_loop()
    running_at_dispose: list[list[asyncio.Task[object]]] = []

    class Listener:
        """A LISTEN connection that never connects."""

        connected = False

        def __init__(self, *_args, **_kwargs) -> None:
            """Take the real listener's arguments."""

        async def start(self) -> None:
            """Nothing to start."""

        async def close(self) -> None:
            """Nothing to close."""

    asked: list[object] = []
    drain_asked: list[object] = []
    registry_asked: list[object] = []
    started, drain_started = asyncio.Event(), asyncio.Event()
    registry_started = asyncio.Event()

    async def owed_forever(sessions) -> int:
        """A start pass whose read never returns; records the sessions it was given."""
        asked.append(sessions)
        started.set()
        await asyncio.Event().wait()
        return 0

    async def waiting_forever(sessions) -> bool:
        """A drain ask whose read never returns; records the sessions it was given."""
        drain_asked.append(sessions)
        drain_started.set()
        await asyncio.Event().wait()
        return False

    async def marks_forever(sessions) -> bool:
        """A registry ask whose read never returns; records the sessions it got."""
        registry_asked.append(sessions)
        registry_started.set()
        await asyncio.Event().wait()
        return False

    async def dispose_engine() -> None:
        """Record this loop's background starts still running."""
        running_at_dispose.append(
            [task for task in background._running if task.get_loop() is loop]
        )

    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", Listener)
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    monkeypatch.setattr(analyze_rebuild, "ask_owed_rebuilds", owed_forever)
    monkeypatch.setattr(score_drain, "ask_waiting_drain", waiting_forever)
    monkeypatch.setattr(round_registry_ask, "marks_wait", marks_forever)
    app = create_app(ApiSettings())

    async with lifespan(app):
        await asyncio.wait_for(started.wait(), timeout=5)
        await asyncio.wait_for(drain_started.wait(), timeout=5)
        await asyncio.wait_for(registry_started.wait(), timeout=5)

    assert (asked, drain_asked, registry_asked, running_at_dispose) == (
        [app.state.sessionmaker],
        [app.state.sessionmaker],
        [app.state.sessionmaker],
        [[]],
    )


async def test_lifespan_disposes_engine_when_artifact_storage_close_fails(
    monkeypatch,
) -> None:
    events: list[str] = []

    class Listener:
        connected = False

        def __init__(self, *_args, **_kwargs) -> None:
            return None

        async def start(self) -> None:
            return None

        async def close(self) -> None:
            events.append("listener closed")

    class FailingStorage:
        async def close(self) -> None:
            events.append("storage close failed")
            raise RuntimeError("storage close failed")

    async def dispose_engine() -> None:
        events.append("engine disposed")

    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", Listener)
    monkeypatch.setattr(
        main_module, "build_object_storage", lambda _settings: FailingStorage()
    )
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    app = create_app(ApiSettings())

    with pytest.raises(RuntimeError, match="storage close failed"):
        async with lifespan(app):
            pass

    assert events == ["listener closed", "storage close failed", "engine disposed"]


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


async def test_api_process_starts_with_configured_gcs_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructed = configure_gcs_environment(monkeypatch, tmp_path)
    get_settings.cache_clear()
    try:
        app = create_app(ApiSettings())
        async with lifespan(app):
            primary = app.state.services.storage
            artifacts = app.state.artifact_storage
            assert isinstance(primary, RecordingGcsStorage)
            assert isinstance(artifacts, RecordingGcsStorage)
            assert artifacts is not primary
    finally:
        get_settings.cache_clear()

    assert constructed == [(GCS_BUCKET, GCS_KWARGS)] * 2
    assert primary.close_calls == artifacts.close_calls == 1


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
    assert constructed == [(GCS_BUCKET, GCS_KWARGS)] * 3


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


async def test_lifespan_closes_the_secret_store(monkeypatch, tmp_path) -> None:
    """The KMS vault holds a bucket client and a KMS HTTP session of its own."""
    from ge_core.adapters import factory
    from ge_core.adapters.local_secrets import LocalFileSecretStore

    class ClosingVault(LocalFileSecretStore):
        closed = False

        async def close(self) -> None:
            type(self).closed = True

    class Listener:
        connected = False

        def __init__(self, *_args, **_kwargs) -> None:
            return None

        async def start(self) -> None:
            return None

        async def close(self) -> None:
            return None

    async def dispose_engine() -> None:
        return None

    monkeypatch.setattr(
        factory, "build_secret_store", lambda _s: ClosingVault(tmp_path / "vault")
    )
    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", Listener)
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    app = create_app(ApiSettings())

    async with lifespan(app):
        pass

    assert ClosingVault.closed


@pytest.mark.parametrize("connected", [True, False])
async def test_lifespan_listens_for_task_qa_events(
    monkeypatch, connected: bool
) -> None:
    """Register live and worker channels with their connection lifecycle."""
    from ge_api.services.catalog_search import (
        CHANGED_CHANNEL,
        READY_CHANNEL,
        CatalogSearchHolder,
    )
    from ge_api.services.live_changes import LIVE_CHANNEL, live_wakes
    from ge_api.services.site_counts import SITE_COUNTS_CHANNEL, SiteCountsPublisher
    from ge_api.services.task_qa_commands import COMMAND_CHANNEL, command_wakes
    from ge_api.services.task_qa_wakes import TASK_QA_EVENT_CHANNEL, task_qa_wakes
    from ge_api.services.worker_wakes import QUEUE_CHANNEL, worker_wakes

    seen: dict[str, Any] = {}

    class Listener:
        """Record what lifespan passes, connecting to nothing."""

        def __init__(self, *_args, **kwargs) -> None:
            """Keep the keyword arguments for the assertion."""
            seen.update(kwargs)
            self.connected = connected

        async def start(self) -> None:
            """Connect to nothing."""
            return None

        async def close(self) -> None:
            """Apply the same disconnect callbacks as the real listener."""
            for callback in seen["on_disconnect"]:
                callback()

    async def dispose_engine() -> None:
        """Dispose of nothing."""
        return None

    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", Listener)
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    worker_wakes.disconnect()
    if connected:
        live_wakes.disconnect()
    else:
        live_wakes.resync()

    async with lifespan(create_app(ApiSettings())):
        channels = seen["channels"]
        assert worker_wakes.available is connected
        with live_wakes.subscribe(frozenset({"docs"})) as stream:
            assert stream.safe_to_end is connected
        with worker_wakes.subscription(["queue:test"]) as changed:
            channels[QUEUE_CHANNEL](None, 0, QUEUE_CHANNEL, "queue:test")
            assert changed.is_set()
        worker_wakes.disconnect()
        assert not worker_wakes.available
        for callback in seen["on_reconnect"]:
            callback()
        assert worker_wakes.available

    assert not worker_wakes.available
    assert set(channels) == {
        TASK_QA_EVENT_CHANNEL,
        COMMAND_CHANNEL,
        SITE_COUNTS_CHANNEL,
        LIVE_CHANNEL,
        QUEUE_CHANNEL,
        CHANGED_CHANNEL,
        READY_CHANNEL,
    }
    assert channels[TASK_QA_EVENT_CHANNEL] == task_qa_wakes.receive
    assert channels[COMMAND_CHANNEL] == command_wakes.receive
    assert channels[LIVE_CHANNEL] == main_module._receive_live_change
    assert channels[QUEUE_CHANNEL] == worker_wakes.receive
    assert seen["on_reconnect"][:3] == (
        live_wakes.resync,
        command_wakes.resync,
        worker_wakes.resync,
    )
    # A reconnect may have lost a catalog notice, so search re-reads and asks too.
    assert seen["on_reconnect"][3].__func__ is CatalogSearchHolder.resync
    assert channels[CHANGED_CHANNEL].__func__ is CatalogSearchHolder.receive_changed
    assert channels[READY_CHANNEL].__func__ is CatalogSearchHolder.receive_ready
    assert seen["on_disconnect"] == (
        live_wakes.disconnect,
        command_wakes.resync,
        worker_wakes.disconnect,
    )
    # The landing's counts recount on catalog notifications through the same connection.
    assert channels[SITE_COUNTS_CHANNEL].__func__ is SiteCountsPublisher.receive
    # A lost notice would leave facet marks waiting, so a reconnect runs a pass too.
    assert SiteCountsPublisher.resync in {
        getattr(callback, "__func__", None) for callback in seen["on_reconnect"]
    }


async def test_lifespan_counts_only_while_listening(monkeypatch, tmp_path):
    """The boot recount starts once LISTEN is up, and stops only after it is closed."""
    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    order: list[str] = []

    class Listener:
        """Record when lifespan listens and stops listening."""

        connected = False

        def __init__(self, *_args, **_kwargs) -> None:
            """Connect to nothing."""

        async def start(self) -> None:
            """Record the subscription."""
            order.append("listen")

        async def close(self) -> None:
            """Record the unsubscription."""
            order.append("unlisten")

    async def dispose_engine() -> None:
        """Dispose of nothing."""
        return None

    def count(_self) -> None:
        """Record the publisher's boot recount."""
        order.append("count")

    async def stop(_self) -> None:
        """Record the publisher's shutdown."""
        order.append("stop")

    publisher = main_module.SiteCountsPublisher
    monkeypatch.setattr(publisher, "start", count)
    monkeypatch.setattr(publisher, "close", stop)
    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", Listener)
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)

    async with lifespan(create_app(ApiSettings())):
        pass

    # A commit between a count and LISTEN, or a pass after it, would go unrecounted.
    assert order == ["listen", "count", "unlisten", "stop"]


@pytest.mark.parametrize("api_key", [None, "startup-workos-key"])
async def test_lifespan_wires_workos_recovery_into_oidc_authentication(
    monkeypatch, tmp_path, api_key
):
    """Startup attaches recovery to the authenticating repository only with a key."""
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_api.services.workos_users import WorkOSUsers
    from ge_core.adapters.api_key_identity import ApiKeyIdentity
    from ge_core.adapters.oidc_identity import OidcIdentity

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")
    monkeypatch.setenv("GE_IDENTITY__OIDC_ISSUER", "https://api.workos.com/")
    monkeypatch.setenv("GE_IDENTITY__WORKOS_CLIENT_ID", "client_startup")
    monkeypatch.delenv("WORKOS_API_KEY", raising=False)
    get_settings.cache_clear()
    try:
        app = create_app(ApiSettings(workos_api_key=api_key))
        async with lifespan(app):
            identity = app.state.services.identity
            assert isinstance(identity, ApiKeyIdentity)
            assert isinstance(identity._delegate, OidcIdentity)
            repository = identity._delegate._repository
            assert isinstance(repository, DatabasePrincipalRepository)
            recovery = repository._workos_users
            if api_key is None:
                assert recovery is None
            else:
                assert isinstance(recovery, WorkOSUsers)
                assert (
                    recovery.provider == "oidc:https://api.workos.com/:client_startup"
                )
                assert recovery._api_key == api_key
                assert repository._sessions is app.state.sessionmaker
    finally:
        get_settings.cache_clear()


async def test_the_lifespan_times_the_steps_of_every_task_started_under_it(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A task the running API starts logs `loop_slow_step` when one step holds the loop,
    and the API leaves the loop's task factory as it found it on shutdown."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")

    async def busy() -> None:
        """Hold the loop past the threshold in one step."""
        until = time.thread_time() + SLOW_STEP_CPU_SECONDS + 0.05
        while time.thread_time() < until:
            pass

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    try:
        async with lifespan(create_app(ApiSettings())):
            await asyncio.create_task(busy())
    finally:
        get_settings.cache_clear()
    coros = [
        json.loads(record.getMessage().removeprefix("loop_slow_step "))["coro"]
        for record in caplog.records
        if record.getMessage().startswith("loop_slow_step ")
    ]
    assert any(coro.endswith(".busy") for coro in coros)
    assert asyncio.get_running_loop().get_task_factory() is None


async def test_the_lifespan_still_times_steps_while_it_shuts_down(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A task shutdown starts, here one inside the engine's disposal, logs a slow step:
    the timer comes off only after the last cleanup."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    dispose_engine = main_module.dispose_engine

    async def closing() -> None:
        """Hold the loop past the threshold in one step, as a slow cleanup would."""
        until = time.thread_time() + SLOW_STEP_CPU_SECONDS + 0.05
        while time.thread_time() < until:
            pass

    async def dispose_after_a_slow_task() -> None:
        """Run a slow task during shutdown, then dispose of the engine as usual."""
        await asyncio.create_task(closing())
        await dispose_engine()

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main_module, "dispose_engine", dispose_after_a_slow_task)
    get_settings.cache_clear()
    try:
        async with lifespan(create_app(ApiSettings())):
            pass
    finally:
        get_settings.cache_clear()
    coros = [
        json.loads(record.getMessage().removeprefix("loop_slow_step "))["coro"]
        for record in caplog.records
        if record.getMessage().startswith("loop_slow_step ")
    ]
    assert any(coro.endswith(".closing") for coro in coros)
    assert asyncio.get_running_loop().get_task_factory() is None


async def test_a_failed_shutdown_still_removes_the_step_timer(
    tmp_path: Path, monkeypatch
) -> None:
    """When the engine's disposal raises, the lifespan still restores the task factory
    and removes its GC callback."""

    async def dispose_fails() -> None:
        """Fail the last cleanup step, as a broken database connection would."""
        raise RuntimeError("dispose failed")

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main_module, "dispose_engine", dispose_fails)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="dispose failed"):
            async with lifespan(create_app(ApiSettings())):
                pass
    finally:
        get_settings.cache_clear()
    assert asyncio.get_running_loop().get_task_factory() is None
    assert _count_gc not in gc.callbacks


async def test_a_task_started_during_start_up_logs_its_slow_step(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A task the lifespan starts before it yields, as the live report does, logs a
    slow step: the timer is in place before any start-up work."""
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    started: list[asyncio.Task[None]] = []

    async def reporting() -> None:
        """Hold the loop past the threshold in one step, as a slow report would."""
        until = time.thread_time() + SLOW_STEP_CPU_SECONDS + 0.05
        while time.thread_time() < until:
            pass

    def start_reporting(*_args: object) -> list[asyncio.Task[None]]:
        """Start one task during start-up, as the real live report does."""
        started.append(asyncio.create_task(reporting()))
        return list(started)

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main_module, "schedule_live_report", start_reporting)
    get_settings.cache_clear()
    try:
        async with lifespan(create_app(ApiSettings())):
            await started[0]
    finally:
        get_settings.cache_clear()
    coros = [
        json.loads(record.getMessage().removeprefix("loop_slow_step "))["coro"]
        for record in caplog.records
        if record.getMessage().startswith("loop_slow_step ")
    ]
    assert any(coro.endswith(".reporting") for coro in coros)


async def test_start_up_asks_no_provider_for_a_catalog(
    tmp_path: Path, monkeypatch
) -> None:
    """No catalog list is held across requests, so booting reads none to fill one."""
    from ge_core.adapters.model_catalogs import ModelCatalogService

    asked: list[str] = []

    async def catalog(self, provider_id: str, *_args: object, **_kwargs: object):
        """Record the provider a start-up read asked for."""
        asked.append(provider_id)
        raise RuntimeError("no catalog read at start-up")

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(ModelCatalogService, "catalog", catalog)
    get_settings.cache_clear()
    try:
        async with lifespan(create_app(ApiSettings())):
            await asyncio.sleep(0)
            await asyncio.sleep(0)
    finally:
        get_settings.cache_clear()
    assert asked == []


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


async def test_lifespan_cancels_studio_loads_before_disposing_the_engine(
    monkeypatch,
) -> None:
    """Shutdown cancels API-owned Studio load tasks before the engine is disposed."""
    events: list[str] = []
    loads: dict[object, asyncio.Task[None]] = {}

    class Listener:
        """A LISTEN connection that never connects."""

        connected = False

        def __init__(self, *_args, **_kwargs) -> None:
            """Take the real listener's arguments."""

        async def start(self) -> None:
            """Nothing to start."""

        async def close(self) -> None:
            """Nothing to close."""

    async def dispose_engine() -> None:
        """Record whether the load was already finished when the engine went."""
        events.append(f"engine disposed, load done={loads['endpoint'].done()}")

    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", Listener)
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    app = create_app(ApiSettings())
    try:
        async with lifespan(app):
            loads["endpoint"] = asyncio.create_task(asyncio.Event().wait())
            app.state.studio_loads = {"endpoint": loads["endpoint"]}
    finally:
        loads["endpoint"].cancel()
        await asyncio.gather(loads["endpoint"], return_exceptions=True)

    assert events == ["engine disposed, load done=True"]
