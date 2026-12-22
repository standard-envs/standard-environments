"""The real API lifespan, run with its database, LISTEN and Temporal reaches stubbed."""
# ruff: noqa: F811 -- fixtures imported by name are used as same-named parameters

from __future__ import annotations

import asyncio
import gc
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request
from lifespan_stubs import LifespanStubs, lifespan_stubs  # noqa: F401
from pydantic import SecretStr
from test_harbor_dataset_import_cli import canonical_write_args, stub_canonical_write

import ge_api.db.background as background
import ge_api.main as main_module
import ge_api.services.analyze_rebuild as analyze_rebuild
import ge_api.services.capabilities as capabilities
import ge_api.services.round_registry_ask as round_registry_ask
import ge_api.services.score_drain as score_drain
import ge_core.adapters.factory as storage_factory
from ge_api import cli, deps
from ge_api.deps import CurrentUser, WorkOSProfiles
from ge_api.main import create_app, lifespan
from ge_api.performance import SLOW_STEP_CPU_SECONDS, _count_gc
from ge_api.services.live_changes import LIVE_CHANNEL, LiveWakes
from ge_api.services.worker_wakes import WorkerWakes
from ge_api.settings import ApiSettings
from ge_cli_core.harbor.pin import harbor_pin
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import get_settings
from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE
from ge_core.ports.identity import Principal, Role

GCS_BUCKET = "ticket-119-cas"
GCS_KWARGS: dict[str, object] = {
    "project": "ticket-119-project",
    "signing_service_account": "storage-signer@example.iam.gserviceaccount.com",
    "http_pool_size": DEFAULT_HTTP_POOL_SIZE,
    "upload_concurrency": 32,
    "upload_chunk_bytes": 8 * 1024 * 1024,
}
CAPABILITIES_LOGGER = "ge_api.services.capabilities"
SLOW_LOGGER = "uvicorn.error.ge_api.performance"


async def test_harness_syncs_stop_before_api_engine(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shared refreshes stop before the API disposes its engine."""
    events: list[str] = []
    monkeypatch.setattr(
        main_module,
        "cancel_inflight_harness_syncs",
        AsyncMock(side_effect=lambda: events.append("sync stopped")),
    )
    monkeypatch.setattr(
        main_module,
        "dispose_engine",
        AsyncMock(side_effect=lambda: events.append("engine disposed")),
    )
    async with lifespan(create_app(ApiSettings())):
        pass
    assert events == ["sync stopped", "engine disposed"]


class RecordingGcsStorage:
    """Stands in for the real GCS adapter, which needs credentials to build."""

    def __init__(self, bucket: str, **kwargs: object) -> None:
        """Keep what the factory passed."""
        self.bucket = bucket
        self.kwargs = kwargs
        self.close_calls = 0

    async def close(self) -> None:
        """Count the closes."""
        self.close_calls += 1


def configure_gcs_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, dict[str, object]]]:
    """Point the process at a configured GCS backend and record what it builds."""
    constructed: list[tuple[str, dict[str, object]]] = []

    def record(bucket: str, **kwargs: object) -> RecordingGcsStorage:
        """Record one build and hand back the stand-in."""
        constructed.append((bucket, kwargs))
        return RecordingGcsStorage(bucket, **kwargs)

    monkeypatch.setenv("GE_STORAGE__BACKEND", "gcs")
    monkeypatch.setenv("GE_STORAGE__BUCKET", GCS_BUCKET)
    monkeypatch.setenv("GE_STORAGE__PROJECT", str(GCS_KWARGS["project"]))
    monkeypatch.setenv(
        "GE_STORAGE__SIGNING_SERVICE_ACCOUNT",
        str(GCS_KWARGS["signing_service_account"]),
    )
    monkeypatch.setattr(storage_factory, "GcsStorage", record)
    monkeypatch.setattr(deps, "GcsNamedObjectStore", RecordingGcsStorage)
    get_settings.cache_clear()
    return constructed


def slow_steps(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The coroutine names of every `loop_slow_step` line logged."""
    return [
        json.loads(record.getMessage().removeprefix("loop_slow_step "))["coro"]
        for record in caplog.records
        if record.getMessage().startswith("loop_slow_step ")
    ]


def hold_the_loop() -> None:
    """Hold the loop past the slow-step threshold in one step."""
    until = time.thread_time() + SLOW_STEP_CPU_SECONDS + 0.05
    while time.thread_time() < until:
        pass


# Review finding (this file repeats test_startup.py) shown invalid: on main, where
# #3577 deleted its database tests, that file keeps no Harbor, listener, WorkOS or
# timer test beyond the two dropped here. This branch's older base still shows them.
# The merged tree holds no second copy of any check named here.
async def test_api_only_process_starts_without_harbor(
    lifespan_stubs: LifespanStubs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing Harbor binary leaves the local runner in place instead of failing."""
    monkeypatch.setenv(
        "GE_RUNNER__HARBOR_BIN", str(tmp_path / "not-installed" / "harbor")
    )
    get_settings.cache_clear()
    app = create_app(ApiSettings())
    async with lifespan(app):
        assert isinstance(app.state.services.runner, LocalHarborRunner)


async def test_lifespan_disposes_engine_when_listener_close_fails(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listener that fails to close still leaves the engine disposed after it."""

    class FailingListener:
        """A LISTEN connection whose close raises."""

        connected = False

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            """Take the real listener's arguments."""

        async def start(self) -> None:
            """Record the subscription."""
            lifespan_stubs.events.append("started")

        async def close(self) -> None:
            """Record, then fail."""
            lifespan_stubs.events.append("close failed")
            raise RuntimeError("listener close failed")

    async def close_publisher(_publisher) -> None:
        """Record publisher shutdown without starting a real recount."""
        lifespan_stubs.events.append("publisher closed")

    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", FailingListener)
    monkeypatch.setattr(main_module.SiteCountsPublisher, "close", close_publisher)

    with pytest.raises(RuntimeError, match="listener close failed"):
        async with lifespan(create_app(ApiSettings())):
            pass

    assert lifespan_stubs.events == [
        "started",
        "close failed",
        "publisher closed",
        "engine disposed",
    ]


async def test_lifespan_ends_its_start_pass_before_disposing_the_engine(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start pass still reading at shutdown ends before the engine is disposed."""
    loop = asyncio.get_running_loop()
    running_at_dispose: list[list[asyncio.Task[object]]] = []
    asked: list[object] = []
    started = [asyncio.Event() for _ in range(3)]

    def hangs(kind: int, result: object):
        """A read that never returns, recording the sessions it was given."""

        async def read(sessions: object) -> object:
            """Record the ask, then wait forever."""
            asked.append(sessions)
            started[kind].set()
            await asyncio.Event().wait()
            return result

        return read

    async def dispose_engine() -> None:
        """Record this loop's background starts still running."""
        running_at_dispose.append(
            [task for task in background._running if task.get_loop() is loop]
        )

    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    monkeypatch.setattr(main_module, "ask_owed_beside", analyze_rebuild.ask_owed_beside)
    monkeypatch.setattr(
        main_module, "ask_waiting_beside", score_drain.ask_waiting_beside
    )
    monkeypatch.setattr(
        main_module, "ask_marked_beside", round_registry_ask.ask_marked_beside
    )
    monkeypatch.setattr(analyze_rebuild, "ask_owed_rebuilds", hangs(0, 0))
    monkeypatch.setattr(score_drain, "ask_waiting_drain", hangs(1, False))
    monkeypatch.setattr(round_registry_ask, "marks_wait", hangs(2, False))
    app = create_app(ApiSettings())

    async with lifespan(app):
        for event in started:
            await asyncio.wait_for(event.wait(), timeout=0.5)

    assert asked == [lifespan_stubs.sessionmaker] * 3
    assert running_at_dispose == [[]]


async def test_lifespan_disposes_engine_when_artifact_storage_close_fails(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A storage that fails to close still leaves the engine disposed after it."""

    class FailingStorage:
        """An object store whose close raises."""

        async def close(self) -> None:
            """Record, then fail."""
            lifespan_stubs.events.append("storage close failed")
            raise RuntimeError("storage close failed")

    class RecordingStorage:
        """A distinct client that records its close."""

        def __init__(self, name: str) -> None:
            """Keep the client name for the close record."""
            self.name = name

        async def close(self) -> None:
            """Record the close."""
            lifespan_stubs.events.append(self.name)

    def failing_storage(_settings):
        """Build the client that fails first."""
        return FailingStorage()

    def evidence_storage(_settings, _api_settings, _artifact):
        """Build a separate original-evidence client."""
        return RecordingStorage("evidence closed")

    monkeypatch.setattr(main_module, "build_object_storage", failing_storage)
    monkeypatch.setattr(main_module, "build_private_evidence_storage", evidence_storage)
    app = create_app(ApiSettings())
    with pytest.raises(RuntimeError, match="storage close failed"):
        async with lifespan(app):
            app.state.services = replace(
                app.state.services,
                storage=RecordingStorage("primary closed"),
                secrets=RecordingStorage("secrets closed"),
            )

    assert lifespan_stubs.events == [
        "listen",
        "unlisten",
        "storage close failed",
        "evidence closed",
        "primary closed",
        "secrets closed",
        "engine disposed",
    ]


async def test_lifespan_closes_the_secret_store(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The KMS vault holds a bucket client and a KMS HTTP session of its own."""
    from ge_core.adapters.local_secrets import LocalFileSecretStore

    class ClosingVault(LocalFileSecretStore):
        """A secret store that notes its close."""

        closed = False

        async def close(self) -> None:
            """Note the close."""
            type(self).closed = True

    monkeypatch.setattr(
        storage_factory,
        "build_secret_store",
        lambda _settings: ClosingVault(tmp_path / "vault"),
    )

    async with lifespan(create_app(ApiSettings())):
        pass

    assert ClosingVault.closed


async def test_lifespan_cancels_studio_loads_before_disposing_the_engine(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shutdown cancels API-owned Studio load tasks before the engine is disposed."""
    loads: dict[str, asyncio.Future[Any]] = {}

    async def dispose_engine() -> None:
        """Record whether the load was already finished when the engine went."""
        lifespan_stubs.events.append(f"load done={loads['endpoint'].done()}")

    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    app = create_app(ApiSettings())
    try:
        async with lifespan(app):
            loads["endpoint"] = asyncio.ensure_future(asyncio.Event().wait())
            app.state.studio_loads = {"endpoint": loads["endpoint"]}
    finally:
        loads["endpoint"].cancel()
        await asyncio.gather(loads["endpoint"], return_exceptions=True)

    assert lifespan_stubs.events[-1] == "load done=True"


@pytest.mark.parametrize("connected", [True, False])
async def test_lifespan_wires_the_listen_channels_and_their_callbacks(
    lifespan_stubs: LifespanStubs, connected: bool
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

    lifespan_stubs.listener_connected = connected
    worker_wakes.disconnect()
    if connected:
        live_wakes.disconnect()
    else:
        live_wakes.resync()

    async with lifespan(create_app(ApiSettings())):
        seen = lifespan_stubs.listener_kwargs
        channels = seen["channels"]
        assert worker_wakes.available is connected
        with live_wakes.subscribe(frozenset({"docs"})) as stream:
            assert stream.safe_to_end is connected
        with worker_wakes.subscription(["queue:test"]) as changed:
            channels[QUEUE_CHANNEL](None, 0, QUEUE_CHANNEL, "queue:test")
            assert changed.is_set()
        worker_wakes.disconnect()
        for callback in seen["on_reconnect"]:
            callback()
        assert worker_wakes.available

    assert set(channels) == {
        main_module.dataset_upload_alerts.CHANNEL,
        TASK_QA_EVENT_CHANNEL,
        COMMAND_CHANNEL,
        SITE_COUNTS_CHANNEL,
        LIVE_CHANNEL,
        QUEUE_CHANNEL,
        CHANGED_CHANNEL,
        READY_CHANNEL,
    }
    assert (
        channels["ge_dataset_upload_alerts"]
        is main_module.dataset_upload_alerts.receive
    )
    assert channels[TASK_QA_EVENT_CHANNEL] == task_qa_wakes.receive
    assert channels[COMMAND_CHANNEL] == command_wakes.receive
    assert channels[LIVE_CHANNEL] == main_module._receive_live_change
    assert channels[QUEUE_CHANNEL] == worker_wakes.receive
    assert seen["on_reconnect"][:3] == (
        live_wakes.resync,
        command_wakes.resync,
        worker_wakes.resync,
    )
    assert seen["on_reconnect"][3].__func__ is CatalogSearchHolder.resync
    assert channels[CHANGED_CHANNEL].__func__ is CatalogSearchHolder.receive_changed
    assert channels[READY_CHANNEL].__func__ is CatalogSearchHolder.receive_ready
    assert seen["on_disconnect"] == (
        live_wakes.disconnect,
        command_wakes.resync,
        worker_wakes.disconnect,
    )
    assert channels[SITE_COUNTS_CHANNEL].__func__ is SiteCountsPublisher.receive
    assert SiteCountsPublisher.resync in {
        getattr(callback, "__func__", None) for callback in seen["on_reconnect"]
    }


async def test_receive_live_change_wires_deployment_and_wakes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`main._receive_live_change` reads deployment from settings and forwards wakes."""
    wakes = LiveWakes()
    workers = WorkerWakes()
    monkeypatch.setattr(main_module, "live_wakes", wakes)
    monkeypatch.setattr(main_module, "worker_wakes", workers)
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(deployment="wired-local"),
    )
    with (
        wakes.subscribe(frozenset({"lane_readiness", "docs"})) as stream,
        workers.subscription(["docs"]) as worker_event,
    ):
        main_module._receive_live_change(None, 1, LIVE_CHANNEL, "lane_readiness:other")
        assert not stream.wake.is_set()
        main_module._receive_live_change(
            None, 1, LIVE_CHANNEL, "lane_readiness:wired-local"
        )
        assert stream.take() == (["lane_readiness"], False, False)
        assert not worker_event.is_set()
        main_module._receive_live_change(None, 1, LIVE_CHANNEL, "docs")
        assert stream.take() == (["docs"], False, False)
        assert worker_event.is_set()


async def test_lifespan_counts_only_while_listening(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The boot recount starts once LISTEN is up, and stops only after it is closed."""

    def count(_self: object) -> None:
        """Record the publisher's boot recount."""
        lifespan_stubs.events.append("count")

    async def stop(_self: object) -> None:
        """Record the publisher's shutdown."""
        lifespan_stubs.events.append("stop")

    publisher = main_module.SiteCountsPublisher
    monkeypatch.setattr(publisher, "start", count)
    monkeypatch.setattr(publisher, "close", stop)

    async with lifespan(create_app(ApiSettings())):
        pass

    assert lifespan_stubs.events == [
        "listen",
        "count",
        "unlisten",
        "stop",
        "engine disposed",
    ]


@pytest.mark.parametrize("api_key", [None, "startup-workos-key"])
async def test_lifespan_wires_workos_recovery_into_oidc_authentication(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch, api_key: str | None
) -> None:
    """Startup attaches recovery to the authenticating repository only with a key."""
    from ge_api.services.identity import DatabasePrincipalRepository
    from ge_api.services.workos_users import WorkOSUsers
    from ge_core.adapters.api_key_identity import ApiKeyIdentity
    from ge_core.adapters.oidc_identity import OidcIdentity

    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")
    monkeypatch.setenv("GE_IDENTITY__OIDC_ISSUER", "https://api.workos.com/")
    monkeypatch.setenv("GE_IDENTITY__WORKOS_CLIENT_ID", "client_startup")
    monkeypatch.delenv("WORKOS_API_KEY", raising=False)
    get_settings.cache_clear()
    app = create_app(
        ApiSettings(workos_api_key=SecretStr(api_key) if api_key else None)
    )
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
            assert recovery.provider == "oidc:https://api.workos.com/:client_startup"
            assert recovery._api_key == api_key
            assert repository._sessions is app.state.sessionmaker


async def test_api_process_starts_with_configured_gcs_storage(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API builds primary, artifact and live batch storage from the configured GCS
    backend, and closes each once. The stand-in answers no call, so start-up asks
    the live batch bucket nothing."""
    constructed = configure_gcs_environment(monkeypatch)
    app = create_app(ApiSettings())
    async with lifespan(app):
        primary = app.state.services.storage
        artifacts = app.state.artifact_storage
        assert isinstance(primary, RecordingGcsStorage)
        assert isinstance(artifacts, RecordingGcsStorage)
        assert artifacts is not primary
        batches = app.state.workflow_trace_store
        assert isinstance(batches, RecordingGcsStorage)

    assert constructed == [(GCS_BUCKET, GCS_KWARGS)] * 2
    assert (batches.bucket, batches.kwargs["project"]) == (
        "ticket-119-project-workflow-traces",
        GCS_KWARGS["project"],
    )
    assert primary.close_calls == artifacts.close_calls == batches.close_calls == 1


async def test_api_and_canonical_cli_share_object_storage_factory(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One configured backend serves API startup and canonical publication."""
    reached: dict[str, Any] = {}
    constructed = configure_gcs_environment(monkeypatch)
    stub_canonical_write(monkeypatch, reached)
    app = create_app(ApiSettings())
    async with lifespan(app):
        api_storage = app.state.services.storage
    assert await cli._run_dataset(canonical_write_args()) == 0

    cli_storage = reached["storage"]
    assert isinstance(api_storage, RecordingGcsStorage)
    assert isinstance(cli_storage, RecordingGcsStorage)
    assert constructed == [(GCS_BUCKET, GCS_KWARGS)] * 3


async def test_the_lifespan_times_the_steps_of_every_task_started_under_it(
    lifespan_stubs: LifespanStubs, caplog: pytest.LogCaptureFixture
) -> None:
    """A task started under the lifespan logs a slow step, and the loop is restored."""
    caplog.set_level(logging.INFO, logger=SLOW_LOGGER)

    async def busy() -> None:
        """Hold the loop past the threshold in one step."""
        hold_the_loop()

    async with lifespan(create_app(ApiSettings())):
        await asyncio.create_task(busy())

    assert any(coro.endswith(".busy") for coro in slow_steps(caplog))
    assert asyncio.get_running_loop().get_task_factory() is None


async def test_the_lifespan_still_times_steps_while_it_shuts_down(
    lifespan_stubs: LifespanStubs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A slow task started during shutdown is still timed: the timer goes last."""
    caplog.set_level(logging.INFO, logger=SLOW_LOGGER)

    async def closing() -> None:
        """Hold the loop past the threshold in one step, as a slow cleanup would."""
        hold_the_loop()

    async def dispose_after_a_slow_task() -> None:
        """Run a slow task during shutdown, as engine disposal would."""
        await asyncio.create_task(closing())

    monkeypatch.setattr(main_module, "dispose_engine", dispose_after_a_slow_task)
    async with lifespan(create_app(ApiSettings())):
        pass

    assert any(coro.endswith(".closing") for coro in slow_steps(caplog))
    assert asyncio.get_running_loop().get_task_factory() is None


async def test_a_failed_shutdown_still_removes_the_step_timer(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the engine's disposal raises, the task factory and GC callback go anyway."""

    async def dispose_fails() -> None:
        """Fail the last cleanup step, as a broken database connection would."""
        raise RuntimeError("dispose failed")

    monkeypatch.setattr(main_module, "dispose_engine", dispose_fails)
    with pytest.raises(RuntimeError, match="dispose failed"):
        async with lifespan(create_app(ApiSettings())):
            pass

    assert asyncio.get_running_loop().get_task_factory() is None
    assert _count_gc not in gc.callbacks


async def test_a_task_started_during_start_up_logs_its_slow_step(
    lifespan_stubs: LifespanStubs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A task started before the lifespan yields, like the live report, is timed."""
    caplog.set_level(logging.INFO, logger=SLOW_LOGGER)
    started: list[asyncio.Task[None]] = []

    async def reporting() -> None:
        """Hold the loop past the threshold in one step, as a slow report would."""
        hold_the_loop()

    def start_reporting(*_args: object) -> list[asyncio.Task[None]]:
        """Start one task during start-up, as the real live report does."""
        started.append(asyncio.create_task(reporting()))
        return list(started)

    monkeypatch.setattr(main_module, "schedule_live_report", start_reporting)
    async with lifespan(create_app(ApiSettings())):
        await started[0]

    assert any(coro.endswith(".reporting") for coro in slow_steps(caplog))


async def test_start_up_asks_no_provider_for_a_catalog(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start-up itself reads no provider catalog; the stubbed live report may."""
    from ge_core.adapters.model_catalogs import ModelCatalogService

    asked: list[str] = []

    async def catalog(self: object, provider_id: str, *_args: object, **_kw: object):
        """Record the provider a start-up read asked for."""
        asked.append(provider_id)
        raise RuntimeError("no catalog read at start-up")

    monkeypatch.setattr(ModelCatalogService, "catalog", catalog)
    async with lifespan(create_app(ApiSettings())):
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    assert asked == []


async def capability_lines(
    caplog: pytest.LogCaptureFixture, *, level: int = logging.WARNING
) -> list[str]:
    """Run the lifespan once and return what the capability report logged."""
    caplog.clear()
    caplog.set_level(level, logger=CAPABILITIES_LOGGER)
    async with lifespan(create_app(ApiSettings())):
        pass
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == CAPABILITIES_LOGGER and record.levelno == level
    ]


# Review finding (these tests repeat test_capabilities.py) shown invalid: on main,
# where #3577 deleted its database tests, test_capabilities.py holds none of them.
# This branch's older base still shows its copies; the merged tree keeps this set.
async def test_startup_logs_the_version_picker_off(
    lifespan_stubs: LifespanStubs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Harness versions off logs one line naming the switch and the picker."""
    monkeypatch.setenv("GE_HARNESS_VERSIONS_ENABLED", "false")
    get_settings.cache_clear()
    lines = [x for x in await capability_lines(caplog) if "Version picker" in x]
    assert len(lines) == 1
    assert "GE_HARNESS_VERSIONS_ENABLED" in lines[0]

    monkeypatch.setenv("GE_HARNESS_VERSIONS_ENABLED", "true")
    get_settings.cache_clear()
    assert [x for x in await capability_lines(caplog) if "Version picker" in x] == []


async def test_startup_needs_no_vendor_cli_on_path(
    lifespan_stubs: LifespanStubs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """The API lists no model itself, so an empty PATH is not a gap."""
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))

    assert [x for x in await capability_lines(caplog) if "cli:" in x] == []


async def test_startup_logs_an_unproven_harbor_identity(
    lifespan_stubs: LifespanStubs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Harbor install that cannot prove the pin logs why proofs are refused."""
    monkeypatch.setattr(capabilities, "installed_harbor_commit", lambda: None)
    lines = [x for x in await capability_lines(caplog) if "harbor-identity" in x]
    assert len(lines) == 1
    assert "smoke proofs are not admitted" in lines[0]

    pinned = harbor_pin().commit
    monkeypatch.setattr(capabilities, "installed_harbor_commit", lambda: pinned)
    assert [x for x in await capability_lines(caplog) if "harbor-identity" in x] == []


async def test_startup_binds_runner_trust_before_capability_probe(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup probes see the same publication verifier as API requests."""
    build = main_module.build_services
    runners: list[Any] = []

    def build_with_runners(*args: Any, **kwargs: Any):
        """Include a lane runner needing publication trust."""
        services = build(*args, **kwargs)
        runner = SimpleNamespace(publication_verifier=None, aclose=AsyncMock())
        runners_by_environment = dict(services.runners)
        runners_by_environment["gcpbatch"] = runner
        runners.append(runner)
        return replace(services, runners=runners_by_environment)

    def report(services: object, *_args: object) -> list[object]:
        """Inspect trust before any request dependency has executed."""
        assert len(runners) == 1
        assert callable(runners[0].publication_verifier)
        return []

    monkeypatch.setattr(main_module, "build_services", build_with_runners)
    monkeypatch.setattr(main_module, "schedule_live_report", report)
    async with lifespan(create_app(ApiSettings())):
        pass


async def test_lifespan_starts_each_start_pass_with_its_sessions(
    lifespan_stubs: LifespanStubs,
) -> None:
    """Start-up asks the four start passes, in order, before it yields."""
    # Review finding (asks recorded before they run) shown invalid: the stubs append
    # synchronously and main calls them directly, so no task runs after the yield.
    async with lifespan(create_app(ApiSettings())):
        assert lifespan_stubs.asked == [
            ("owed", lifespan_stubs.sessionmaker),
            ("waiting", lifespan_stubs.sessionmaker),
            ("cleanup",),
            ("marked", lifespan_stubs.sessionmaker),
        ]


@pytest.mark.parametrize("api_key", [None, "startup-workos-key"])
async def test_caller_identity_and_router_follow_each_lifespan(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch, api_key: str | None
) -> None:
    """A composed route borrows this startup's provider and closes before it."""
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")
    monkeypatch.setenv("GE_IDENTITY__OIDC_ISSUER", "https://api.workos.com/")
    monkeypatch.setenv("GE_IDENTITY__WORKOS_CLIENT_ID", "client_startup")
    monkeypatch.delenv("WORKOS_API_KEY", raising=False)
    settings = ApiSettings(workos_api_key=SecretStr(api_key) if api_key else None)
    events = lifespan_stubs.events

    @asynccontextmanager
    async def provider(core, api, sessions):
        """Bind a new identity to each startup's actual dependencies."""
        assert core is get_settings()
        assert api is settings
        assert sessions is lifespan_stubs.sessionmaker
        events.append("identity")
        principal = Principal(user_id=f"user-{events.count('identity')}", role=Role.LAB)
        try:
            yield SimpleNamespace(authenticate=AsyncMock(return_value=principal))
        finally:
            events.append("identity closed")

    @asynccontextmanager
    async def feature(app: FastAPI):
        """Use the already bound session factory while this route is available."""
        app.state.feature = app.state.sessionmaker
        try:
            yield
        finally:
            del app.state.feature
            events.append("feature closed")

    router = APIRouter(lifespan=feature)

    @router.get("/settings/test-feature")
    async def read_feature(request: Request, user: CurrentUser) -> str:
        """Read the user through the standard request dependency."""
        assert request.app.state.feature is lifespan_stubs.sessionmaker
        return user.user_id

    @router.get("/settings/test-profiles")
    async def read_profiles(profiles: WorkOSProfiles) -> str:
        """Resolve the same profile client as invitation acceptance and decline."""
        return profiles.provider

    app = create_app(settings, oidc_factory=provider)
    app.include_router(router)
    for start in (1, 2):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get("/settings/test-feature")
                profiles = await client.get("/settings/test-profiles")
            if api_key is None:
                assert app.state.workos_users is None
                assert profiles.status_code == 503
            else:
                assert profiles.status_code == 200
                assert profiles.json() == "oidc:https://api.workos.com/:client_startup"
            assert response.json() == f"user-{start}"
            assert response.headers["cache-control"] == "private, no-store"
        assert events[-4:] == [
            "feature closed",
            "unlisten",
            "identity closed",
            "engine disposed",
        ]
        assert not hasattr(app.state, "feature")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(settings)), base_url="http://test"
    ) as client:
        assert (await client.get("/settings/test-feature")).status_code == 404


async def test_caller_identity_closes_on_service_startup_failure(
    lifespan_stubs: LifespanStubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed service build still unwinds the identity before its sessions."""
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")

    @asynccontextmanager
    async def provider(*args):
        """Record when the provider releases its resources."""
        try:
            yield object()
        finally:
            lifespan_stubs.events.append("identity closed")

    def fail(*args, **kwargs):
        """Fail the first startup step after acquiring the provider."""
        raise RuntimeError("services failed")

    monkeypatch.setattr(main_module, "build_services", fail)
    with pytest.raises(RuntimeError, match="services failed"):
        async with lifespan(create_app(ApiSettings(), oidc_factory=provider)):
            pytest.fail("startup should fail")
    assert lifespan_stubs.events == ["identity closed", "engine disposed"]
