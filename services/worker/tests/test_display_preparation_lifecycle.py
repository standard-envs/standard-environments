"""The control worker owns and supervises preparation consumers until shutdown."""

import asyncio
import logging
import re
import signal
from collections.abc import Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr

from ge_api.settings import ApiSettings
from ge_core.config import GcpBatchSettings, TemporalSettings
from ge_worker import main
from ge_worker.registration import QueueRegistration, WorkerRegistration
from ge_worker.schema_gate import WorkerFailFast
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


class _LifecycleService(SimpleNamespace):
    """Keep the production listing predicate while replacing unrelated services."""

    cli_model_listing_enabled = JobService.cli_model_listing_enabled


@pytest.fixture
async def lifecycle(monkeypatch, tmp_path):
    """Keep the real worker lifecycle and replace its external startup services."""
    events = []
    signals: dict[signal.Signals, Callable[[], None]] = {}
    monkeypatch.delenv("GE_WORKER_SPEND_ALERT_USD", raising=False)
    settings = WorkerSettings(_env_file=None, serves=["control"])  # type: ignore[call-arg]
    core = SimpleNamespace(
        runner_work_dir=tmp_path,
        job_temporal=TemporalSettings().for_deployment("test"),
        deployment="test",
        is_local_environment=True,
        identity=SimpleNamespace(workos_client_id=None),
        gcpbatch=GcpBatchSettings(),
    )
    api = ApiSettings(  # type: ignore[call-arg]  # pydantic-settings reads _env_file
        _env_file=None,
        database_url="postgresql+asyncpg://ge:ge@localhost:5432/ge_test_t14b_lifecycle",
        cloud_sql_instance="",
        cloud_sql_impersonate="",
        workos_api_key=None,
        identity_sync_interval_seconds=300,
    )
    services = SimpleNamespace(
        runners={},
        storage=object(),
        secrets=object(),
        identity=SimpleNamespace(principal_for=AsyncMock()),
        settings=SimpleNamespace(
            identity=SimpleNamespace(api_key_prefix="test"),
            deployment="test",
            cli_model_listing_enabled=False,
            cheaperinference_byok_enabled=True,
            data_dir=tmp_path,
            gcpbatch=GcpBatchSettings(),
            registry=SimpleNamespace(smoke_proof_seed=None),
        ),
        gateway_route_lifecycle=None,
    )
    service = _LifecycleService(
        _services=services,
        publish_runner_policy=AsyncMock(),
        recover_held_preparations=AsyncMock(),
        prepare_runner_images=AsyncMock(),
        sync_platform_catalogs=AsyncMock(return_value=False),
        watch_supervisors=Mock(),
        close=AsyncMock(side_effect=lambda: events.append("service closed")),
        _lane_output_storage=object(),
        model_catalogs=object(),
        list_cli_models=AsyncMock(return_value=0),
        request_stale_cli_lists=AsyncMock(return_value=0),
        reconcile_campaigns=AsyncMock(return_value=0),
        sync_workos_identities=AsyncMock(return_value=0),
    )
    lease = SimpleNamespace(
        release=AsyncMock(side_effect=lambda: events.append("lease released"))
    )
    state = SimpleNamespace(
        settings=settings,
        core=core,
        api=api,
        started=asyncio.Event(),
        draining=asyncio.Event(),
        drained=asyncio.Event(),
        entered=asyncio.Event(),
        mode="stop",
        failure=RuntimeError("display storage unavailable"),
        events=events,
        signals=signals,
        sessionmaker=object(),
        services=services,
        service=service,
        private_storage=object(),
    )
    state.drained.set()

    async def prepare(_factory, _storage, _secrets, stop, *_outputs):
        """Expose completion, cancellation, failure and a held shutdown drain."""
        state.stop = stop
        events.append("consumer started")
        state.started.set()
        try:
            if state.mode == "return":
                return
            if state.mode == "cancel":
                raise asyncio.CancelledError
            if state.mode == "error":
                raise state.failure
            await stop.wait()
            events.append("consumer draining")
            state.draining.set()
            await state.drained.wait()
            if state.mode == "drain_error":
                raise state.failure
        finally:
            events.append("consumer stopped")

    class Worker:
        """Match Temporal's context and shutdown methods without external work."""

        def __init__(self, *_args) -> None:
            """Accept the arguments passed to either worker factory."""

        async def __aenter__(self):
            """Record when the worker begins serving its queues."""
            events.append("worker entered")
            state.entered.set()
            return self

        async def __aexit__(self, *_exc) -> None:
            """Record when the worker context closes."""
            events.append("worker exited")

        async def shutdown(self) -> None:
            """Complete shutdown without holding any fake activities."""

    state.listener = SimpleNamespace(
        start=AsyncMock(), close=AsyncMock(), connected=True, closed=False
    )

    def close_listener() -> None:
        """Match listener shutdown, including its change-wait interruption."""
        state.listener.closed = True
        main.worker_wakes.disconnect()

    state.listener.close.side_effect = close_listener
    state.listener_factory = Mock(return_value=state.listener)
    monkeypatch.setattr(main, "TaskShareAuthorizationListener", state.listener_factory)
    state.consumer = AsyncMock(side_effect=prepare)
    state.wake_dispatcher = AsyncMock()

    state.trace_refresh = AsyncMock(return_value={})
    state.project_queued = AsyncMock(return_value=0)
    state.listing_asks = AsyncMock(return_value=0)
    state.rekey = AsyncMock(return_value=(0, 0))
    monkeypatch.setattr(main, "get_worker_settings", lambda: settings)
    monkeypatch.setattr(main, "get_settings", lambda: core)
    monkeypatch.setattr(main, "get_api_settings", lambda: api)
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    monkeypatch.setattr(main, "database_settings", lambda *_: api)
    monkeypatch.setattr(main, "get_sessionmaker", lambda *_: state.sessionmaker)
    monkeypatch.setattr(
        main,
        "acquire_instance_locks",
        lambda *_: SimpleNamespace(release=lambda: events.append("locks released")),
    )
    monkeypatch.setattr(main, "acquire_control_lease", AsyncMock(return_value=lease))
    monkeypatch.setattr(main, "assert_database_schema_current", AsyncMock())
    monkeypatch.setattr(main, "assert_verifier_parity", AsyncMock())
    monkeypatch.setattr(main, "build_services", lambda **_: services)
    monkeypatch.setattr(main, "warm_runner_code", AsyncMock())
    monkeypatch.setattr(main, "JobService", lambda *_args, **_kwargs: service)
    monkeypatch.setattr(
        main,
        "connect_temporal",
        AsyncMock(return_value=SimpleNamespace(start_workflow=AsyncMock())),
    )
    for name in (
        "JobActivities",
        "RepoImportActivities",
        "PluginRunActivities",
        "TaskQaActivities",
    ):
        monkeypatch.setattr(
            main,
            name,
            lambda *_args, **_kwargs: SimpleNamespace(
                all=lambda: [],
                wake=Mock(),
                wake_dispatcher=state.wake_dispatcher,
                wake_task_qa=Mock(),
            ),
        )
    monkeypatch.setattr(main, "github_app_config", lambda *_: None)
    monkeypatch.setattr(main, "run_reads", lambda *_: None)
    monkeypatch.setattr(main, "build_plugin_run_deps", AsyncMock())
    monkeypatch.setattr(main, "ensure_reconcile", AsyncMock())
    monkeypatch.setattr(main, "wake_expiring_sessions_beside", Mock())
    monkeypatch.setattr(main, "_worker", Worker)
    monkeypatch.setattr(main, "_score_worker", Worker)
    monkeypatch.setattr(main, "fail_fast", asyncio.Event())
    monkeypatch.setattr(main, "fail_fast_causes", [])
    monkeypatch.setattr(
        main,
        "dispose_engine",
        AsyncMock(side_effect=lambda: events.append("engine disposed")),
    )
    monkeypatch.setattr(
        "ge_api.services.display_preparation.run_display_preparation", state.consumer
    )

    async def wait_for_shutdown(_factory, stop):
        """Keep credential deadlines away from the fake sessionmaker."""
        await stop.wait()

    monkeypatch.setattr(
        "ge_api.services.credential_display_deadlines.credential_display_deadlines",
        wait_for_shutdown,
    )
    monkeypatch.setattr(
        "ge_api.services.vault_endpoint_rows.vault_endpoint_rows", wait_for_shutdown
    )
    monkeypatch.setattr(
        "ge_api.services.invitation_expiry.invitation_expiries", wait_for_shutdown
    )
    monkeypatch.setattr(
        "ge_api.services.trace_metrics_refresh.refresh_stale_metrics",
        state.trace_refresh,
    )
    monkeypatch.setattr(
        "ge_api.services.score_projection.project_queued", state.project_queued
    )
    monkeypatch.setattr(
        "ge_api.services.public_benchmarks.ask_unsourced_listings", state.listing_asks
    )
    monkeypatch.setattr(
        "ge_api.services.completed_rounds.rekey_recent_trials", state.rekey
    )
    monkeypatch.setattr(
        "ge_api.services.cli_evidence_storage.build_private_evidence_storage",
        lambda *_: state.private_storage,
    )
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "add_signal_handler",
        lambda sig, handler: signals.__setitem__(sig, handler),
    )
    return state


async def test_schema_refusal_does_not_initialize_listener(lifecycle, monkeypatch):
    """Schema admission precedes listener construction and releases the lock."""
    failure = WorkerFailFast("schema refused")
    cast(AsyncMock, main.assert_database_schema_current).side_effect = failure
    constructor = Mock()
    monkeypatch.setattr(main, "TaskShareAuthorizationListener", constructor)

    with pytest.raises(WorkerFailFast) as stopped:
        await main.run()

    assert stopped.value is failure
    constructor.assert_not_called()
    assert lifecycle.events == ["locks released", "engine disposed"]


@pytest.mark.parametrize(
    "stage", ["sessionmaker", "listener_constructor", "listener_start"]
)
async def test_startup_failure_releases_resources(lifecycle, monkeypatch, stage):
    """Setup failures release the lock and close an initialized listener."""
    failure = RuntimeError(stage)
    if stage == "sessionmaker":
        monkeypatch.setattr(main, "get_sessionmaker", Mock(side_effect=failure))
    elif stage == "listener_constructor":
        monkeypatch.setattr(
            main, "TaskShareAuthorizationListener", Mock(side_effect=failure)
        )
    else:
        lifecycle.listener.start.side_effect = failure

    with pytest.raises(RuntimeError) as stopped:
        await main.run()

    assert stopped.value is failure
    assert lifecycle.events == ["locks released", "engine disposed"]
    if stage == "listener_start":
        lifecycle.listener.close.assert_awaited_once()
    else:
        lifecycle.listener.close.assert_not_awaited()


async def test_shutdown_consumer_failure_propagates_after_cleanup(lifecycle):
    """Gathering consumers still surfaces errors raised while draining shutdown."""
    lifecycle.mode = "drain_error"
    expected = lifecycle.failure
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.started.wait(), 2)
        lifecycle.signals[signal.SIGTERM]()
        with pytest.raises(RuntimeError) as stopped:
            await asyncio.wait_for(running, 2)
        assert stopped.value is expected
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert lifecycle.events[-5:] == [
        "worker exited",
        "service closed",
        "engine disposed",
        "lease released",
        "locks released",
    ]


async def test_harness_syncs_stop_before_worker_engine(lifecycle, monkeypatch):
    """The worker cancels shared refreshes before disposing its engine."""
    monkeypatch.setattr(
        main,
        "cancel_inflight_harness_syncs",
        AsyncMock(side_effect=lambda: lifecycle.events.append("sync stopped")),
    )
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.started.wait(), 2)
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert lifecycle.events.index("sync stopped") < lifecycle.events.index(
        "engine disposed"
    )


@pytest.mark.parametrize("scope", ["control", "shared", "host", "imports"])
async def test_only_control_queue_starts_display_consumer(lifecycle, scope):
    """Each non-control scope polls without starting a display consumer."""
    lifecycle.settings.serves = [scope]
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        lifecycle.listener.start.assert_awaited_once()
        if scope == "control":
            await asyncio.wait_for(lifecycle.started.wait(), 2)
            lifecycle.consumer.assert_awaited_once_with(
                lifecycle.sessionmaker,
                lifecycle.services.storage,
                lifecycle.services.secrets,
                lifecycle.stop,
                lifecycle.service._lane_output_storage,
                lifecycle.private_storage,
            )
        else:
            lifecycle.consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    expected = (
        ["lease released", "locks released"]
        if scope == "control"
        else ["engine disposed", "locks released"]
    )
    assert lifecycle.events[-2:] == expected
    lifecycle.listener.close.assert_awaited_once()


@pytest.mark.parametrize(
    ("key", "client_id"),
    [
        ("sk_test_synthetic", "client_01TEST"),
        (None, "client_01TEST"),
        ("sk_test_synthetic", None),
    ],
)
async def test_the_control_worker_starts_the_reconcile_without_identity_sync_row(
    lifecycle, key, client_id
):
    """`ensure_reconcile` starts without `identity_sync`; sync runs elsewhere."""
    lifecycle.api.workos_api_key = SecretStr(key) if key else None
    lifecycle.api.identity_sync_interval_seconds = 600
    lifecycle.core.identity.workos_client_id = client_id
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        reconcile = cast(AsyncMock, main.ensure_reconcile)
        assert reconcile.await_args is not None
        assert "identity_sync" not in reconcile.await_args.kwargs
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("project", ["proj", None])
async def test_the_control_worker_starts_the_reconcile_without_review_runner_row(
    lifecycle, project
):
    """`ensure_reconcile` starts without `review_runners`; `relaunch` is folded."""
    lifecycle.api.review_runners_app_id = 5772031
    lifecycle.api.review_runners_private_key = SecretStr("key")
    lifecycle.api.review_runners_webhook_secret = SecretStr("secret")
    lifecycle.api.review_runners_image = "image"
    lifecycle.api.review_runners_service_account = "runner@proj.iam.gserviceaccount.com"
    lifecycle.core.gcpbatch = GcpBatchSettings(project=project, region="us-east1")
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        reconcile = cast(AsyncMock, main.ensure_reconcile)
        assert reconcile.await_args is not None
        assert "review_runners" not in reconcile.await_args.kwargs
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("mode", ["return", "cancel", "error"])
async def test_unexpected_consumer_exit_stops_worker_and_releases_resources(
    lifecycle, mode
):
    """Normal completion, cancellation and exceptions cannot leave polling alive."""
    lifecycle.mode = mode
    expected = RuntimeError if mode == "error" else WorkerFailFast
    message = {
        "return": "display preparation consumer stopped unexpectedly",
        "cancel": "display preparation consumer was cancelled",
        "error": "display storage unavailable",
    }[mode]
    with pytest.raises(expected, match=message) as stopped:
        await asyncio.wait_for(main.run(), 2)
    if mode == "error":
        assert stopped.value is lifecycle.failure
    assert lifecycle.stop.is_set()
    assert lifecycle.events == [
        "worker entered",
        "consumer started",
        "consumer stopped",
        "worker exited",
        "service closed",
        "engine disposed",
        "lease released",
        "locks released",
    ]


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
async def test_shutdown_drains_consumer_before_closing_worker_resources(lifecycle, sig):
    """Both stop signals let display preparation finish before resources close."""
    lifecycle.drained.clear()
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.started.wait(), 2)
        lifecycle.signals[sig]()
        await asyncio.wait_for(lifecycle.draining.wait(), 2)
        assert not running.done()
        assert lifecycle.events == [
            "worker entered",
            "consumer started",
            "consumer draining",
        ]
        lifecycle.drained.set()
        await asyncio.wait_for(running, 2)
    finally:
        lifecycle.drained.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert lifecycle.events[3:] == [
        "consumer stopped",
        "worker exited",
        "service closed",
        "engine disposed",
        "lease released",
        "locks released",
    ]


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_the_control_worker_refreshes_stale_traces_once_at_start(
    lifecycle, scope, starts
):
    """An extractor bump re-reads old traces on the next control-worker start."""
    lifecycle.settings.serves = [scope]
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
        if starts:
            lifecycle.trace_refresh.assert_awaited_once()
            assert (
                lifecycle.trace_refresh.await_args.kwargs["original_storage"]
                is lifecycle.private_storage
            )
        else:
            lifecycle.trace_refresh.assert_not_called()
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_the_control_worker_gives_the_record_refresh_the_secret_store(
    lifecycle, monkeypatch
):
    """The trial records refresh at start is handed the very secret
    store the services hold, so it can mask a run's saved credentials."""
    records_refresh = AsyncMock(return_value={})
    monkeypatch.setattr(
        "ge_api.services.trial_records.refresh_stale_records", records_refresh
    )
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
        records_refresh.assert_awaited_once()
        assert (
            records_refresh.await_args is not None
            and records_refresh.await_args.kwargs["secrets"]
            is lifecycle.services.secrets
        )
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(
    ("serves", "starts"),
    [(["scores"], True), (["shared", "scores"], True), (["control"], False)],
)
async def test_queued_scores_are_projected_once_by_the_process_serving_scores(
    lifecycle, serves, starts
):
    """Only the process serving `scores` projects queue rows left by a migration or
    an older release, once as it starts, with its own sessions."""
    lifecycle.settings.serves = serves
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.sleep(0.05)
        if starts:
            lifecycle.project_queued.assert_awaited_once_with(lifecycle.sessionmaker)
        else:
            lifecycle.project_queued.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(
    ("serves", "stores"),
    [(["control"], True), (["shared", "control"], True), (["scores"], False)],
)
async def test_public_lists_are_stored_once_by_the_process_serving_control(
    lifecycle, serves, stores
):
    """Only the process serving `control` stores each public provider list as it
    starts, so a deploy that adds a provider fills its row at once."""
    lifecycle.settings.serves = serves
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.sleep(0.05)
        if stores:
            lifecycle.service.sync_platform_catalogs.assert_awaited_once_with(None)
        else:
            lifecycle.service.sync_platform_catalogs.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(
    ("serves", "asks"),
    [(["control"], True), (["shared", "control"], True), (["scores"], False)],
)
async def test_unsourced_listings_are_asked_once_by_the_process_serving_control(
    lifecycle, serves, asks
):
    """Only the process running listing passes asks them as it starts, so no runner of
    an older release, which drops the shape, can take a pass this release asked."""
    lifecycle.settings.serves = serves
    ran = asyncio.Event()

    def mark(*_args: object) -> int:
        """Note that the start-up step this case waits on ran."""
        ran.set()
        return 0

    # The score queue's pass is scheduled before the ask would be, in the same step,
    # so once it ran, an ask scheduled with it has run too.
    (lifecycle.listing_asks if asks else lifecycle.project_queued).side_effect = mark
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(ran.wait(), 2)
        if asks:
            lifecycle.listing_asks.assert_awaited_once_with(lifecycle.sessionmaker)
        else:
            lifecycle.listing_asks.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(
    ("serves", "rekeys"),
    [
        (["control"], True),
        (["shared"], True),
        (["host"], True),
        (["imports"], True),
        (["finish"], True),
        (["shared", "scores"], True),
        (["scores"], False),
    ],
)
async def test_each_job_worker_re_keys_recent_trials_once_as_it_starts(
    lifecycle, serves, rekeys
):
    """Each job worker re-keys as it starts, so the last one a release recreates moves
    what every older one keyed. The score worker, which keys no trial, does not."""
    lifecycle.settings.serves = serves
    ran = asyncio.Event()

    def mark(*_args: object) -> tuple[int, int] | int:
        """Note that the start-up step this case waits on ran."""
        ran.set()
        return (0, 0) if rekeys else 0

    # The score worker's queued pass is scheduled first in its start step, so once it
    # ran, a re-key scheduled in that step has run too.
    (lifecycle.rekey if rekeys else lifecycle.project_queued).side_effect = mark
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(ran.wait(), 2)
        if rekeys:
            lifecycle.rekey.assert_awaited_once_with(lifecycle.sessionmaker)
        else:
            lifecycle.rekey.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_a_failed_rekey_is_retried_after_backoff_until_it_moves(
    monkeypatch, caplog
):
    """Two failed re-keys wait 5 and 10 seconds, each followed by another; the third
    succeeds, logs what it read and moved, and ends the loop with no further wait."""
    rekey = AsyncMock(side_effect=[RuntimeError("database gone")] * 2 + [(131, 4)])
    monkeypatch.setattr("ge_api.services.completed_rounds.rekey_recent_trials", rekey)
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        """Record the backoff instead of sleeping."""
        waits.append(seconds)

    caplog.set_level(logging.INFO, logger="ge_worker")
    sessionmaker = object()
    await asyncio.wait_for(
        main._rekey_recent_trials_at_start(
            sessionmaker,  # type: ignore[arg-type]
            wait,
        ),
        2,
    )
    assert rekey.await_count == 3
    assert all(call.args == (sessionmaker,) for call in rekey.await_args_list)
    assert waits == [5, 10]
    assert "recent trial re-key failed type=RuntimeError" in caplog.text
    assert re.search(
        r"re-keyed recent trials read=131 moved=4 ms=\d+$", caplog.text, re.M
    )


async def test_a_failed_listing_ask_is_logged_and_the_worker_serves_on(
    lifecycle, caplog
):
    """A start whose listing ask raises logs it and keeps serving, and a stop during the
    retry's backoff ends the worker cleanly."""
    lifecycle.settings.serves = ["control"]
    asked = asyncio.Event()

    def fail(*_args: object) -> None:
        """Fail the ask once it is made, after noting that it was."""
        asked.set()
        raise RuntimeError("database gone")

    lifecycle.listing_asks.side_effect = fail
    caplog.set_level(logging.WARNING, logger="ge_worker")
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(asked.wait(), 2)
        lifecycle.listing_asks.assert_awaited_once()
        assert not running.done()
        assert "unsourced listing ask failed type=RuntimeError" in caplog.text
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
        assert running.exception() is None
        lifecycle.listing_asks.assert_awaited_once()
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_a_failed_listing_ask_is_retried_after_backoff_until_it_asks(
    monkeypatch, caplog
):
    """Five failed asks wait 5, 10, 20, 30 and 30 seconds, each followed by another ask;
    the sixth succeeds and ends the loop with no further wait."""
    asks = AsyncMock(side_effect=[RuntimeError("database gone")] * 5 + [3])
    monkeypatch.setattr(
        "ge_api.services.public_benchmarks.ask_unsourced_listings", asks
    )
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        """Record the backoff instead of sleeping."""
        waits.append(seconds)

    caplog.set_level(logging.INFO, logger="ge_worker")
    sessionmaker = object()
    await asyncio.wait_for(
        main._ask_unsourced_listings(
            sessionmaker,  # type: ignore[arg-type]
            wait,
        ),
        2,
    )
    assert asks.await_count == 6
    assert all(call.args == (sessionmaker,) for call in asks.await_args_list)
    assert waits == [5, 10, 20, 30, 30]
    assert "unsourced listing ask failed type=RuntimeError" in caplog.text
    assert "asked unsourced listing passes listings=3" in caplog.text


async def test_a_listing_ask_cancelled_during_its_backoff_exits_clean(monkeypatch):
    """Shutdown cancels a retry waiting out its backoff: the task ends cancelled, with
    no further ask and no other error."""
    asks = AsyncMock(side_effect=RuntimeError("database gone"))
    monkeypatch.setattr(
        "ge_api.services.public_benchmarks.ask_unsourced_listings", asks
    )
    waiting = asyncio.Event()

    async def wait(seconds: float) -> None:
        """Hold the backoff open until cancelled."""
        waiting.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        main._ask_unsourced_listings(object(), wait)  # type: ignore[arg-type]
    )
    await asyncio.wait_for(waiting.wait(), 2)
    task.cancel()
    finished = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(finished[0], asyncio.CancelledError)
    assert task.cancelled()
    assert asks.await_count == 1


async def test_shutdown_interrupts_worker_change_waits(lifecycle, monkeypatch):
    """A stopping worker releases pending change waits before activity shutdown."""
    from ge_api.services.worker_wakes import WorkerWakes, WorkerWakesUnavailable

    wakes = WorkerWakes()
    monkeypatch.setattr(main, "worker_wakes", wakes)
    snapshot = asyncio.Event()

    async def ready() -> bool:
        """Expose the first state read before the worker receives SIGTERM."""
        snapshot.set()
        return False

    running = asyncio.create_task(main.run())
    waiting = None
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        waiting = asyncio.create_task(wakes.wait_until(["job:one"], ready))
        await asyncio.wait_for(snapshot.wait(), 2)
        lifecycle.signals[signal.SIGTERM]()
        with pytest.raises(WorkerWakesUnavailable):
            await asyncio.wait_for(waiting, 2)
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        if waiting is not None:
            waiting.cancel()
        await asyncio.gather(
            running, *([waiting] if waiting is not None else []), return_exceptions=True
        )


@pytest.mark.parametrize(
    ("scope", "gateway", "starts"),
    [("control", True, True), ("control", False, False), ("shared", True, False)],
)
async def test_gateway_sync_consumer_runs_on_a_control_worker_with_a_gateway(
    lifecycle, monkeypatch, scope, gateway, starts
):
    """Only a control worker that reaches a gateway settles saved-key asks."""
    import ge_api.services.se_key_access as se_key_access

    lifecycle.settings.serves = [scope]
    fake_gateway = object()
    lifecycle.services.gateway_route_lifecycle = fake_gateway if gateway else None
    started = asyncio.Event()
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )

    async def consume(factory, routes, store, stop, *, byok_enabled):
        """Check the consumer dependencies and remain alive until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        assert routes is fake_gateway
        assert store is lifecycle.services.secrets
        assert byok_enabled is True
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr(se_key_access, "run_gateway_sync", consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(
    ("scope", "cloud_sql", "usage_close", "spend_alert_usd", "starts", "threshold"),
    [
        ("control", False, False, None, True, None),
        ("control", True, False, None, False, None),
        ("control", True, True, None, True, 10_000),
        ("control", True, True, "125.01", True, 12_501),
        ("shared", True, True, None, False, None),
    ],
)
async def test_only_a_control_worker_drains_compute_usage_asks_until_shutdown(
    lifecycle,
    monkeypatch,
    scope,
    cloud_sql,
    usage_close,
    spend_alert_usd,
    starts,
    threshold,
):
    """Cloud SQL asks belong to the usage-close worker and isolated asks stay local."""
    import ge_api.services.compute_usage_stored as compute_usage_stored

    lifecycle.settings.serves = [scope]
    lifecycle.settings.usage_close_enabled = usage_close
    if spend_alert_usd:
        monkeypatch.setenv("GE_WORKER_SPEND_ALERT_USD", spend_alert_usd)
        configured = WorkerSettings(_env_file=None)  # type: ignore[call-arg]
        assert configured.spend_alert_usd == Decimal(spend_alert_usd)
        lifecycle.settings.spend_alert_usd = configured.spend_alert_usd
    if cloud_sql:
        lifecycle.api.cloud_sql_instance = "project:region:instance"
    started = asyncio.Event()
    finished = asyncio.Event()
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )

    async def consume(factory, stop, *, spend_alert_threshold_cents=None):
        """Check the consumer's sessions and run until the worker stops."""
        assert factory is lifecycle.sessionmaker
        assert spend_alert_threshold_cents == threshold
        started.set()
        await stop.wait()
        finished.set()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr(compute_usage_stored, "compute_usage_stored", consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert finished.is_set() is starts


async def test_compute_usage_consumer_exit_stops_worker(lifecycle, monkeypatch):
    """A dead compute usage consumer cannot leave a healthy-looking control worker."""
    monkeypatch.setattr(
        "ge_api.services.compute_usage_stored.compute_usage_stored", AsyncMock()
    )
    with pytest.raises(WorkerFailFast, match="compute usage consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_control_worker_runs_campaign_reconcile_at_start_without_blocking(
    lifecycle, scope, starts
):
    """Only control workers start one campaign reconcile pass cleanly non-blocking."""
    lifecycle.settings.serves = [scope]
    reconcile_started = asyncio.Event()
    release_reconcile = asyncio.Event()
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )

    async def blocked_reconcile() -> int:
        """Hold startup campaign reconcile open until released after consumers start."""
        reconcile_started.set()
        await release_reconcile.wait()
        return 0

    lifecycle.service.reconcile_campaigns.side_effect = blocked_reconcile
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(reconcile_started.wait(), 2)
            assert not release_reconcile.is_set()
        else:
            lifecycle.service.reconcile_campaigns.assert_not_called()
        release_reconcile.set()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        release_reconcile.set()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_stored_run_rows_are_served_by_the_control_worker(
    lifecycle, monkeypatch, scope, starts
):
    """Only a control worker answers the asks for stored run rows."""
    lifecycle.settings.serves = [scope]
    started = asyncio.Event()
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )

    async def consume(factory, stop):
        """Check the consumer dependency and remain alive until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr("ge_api.services.run_list_rows.run_list_rows", consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_run_list_rows_consumer_exit_stops_worker(lifecycle, monkeypatch):
    """A dead run list rows consumer cannot leave a healthy-looking control worker."""
    monkeypatch.setattr("ge_api.services.run_list_rows.run_list_rows", AsyncMock())
    with pytest.raises(WorkerFailFast, match="run list rows consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


async def test_shutdown_cancels_blocked_credential_deadline_consumer(
    lifecycle, monkeypatch
):
    """SIGTERM reaps credential work blocked on a row lock before closing resources."""
    started = asyncio.Event()
    consumer_task = None

    async def consume(_factory, _stop):
        """Hold a deadline transaction until shutdown cancels its lock wait."""
        nonlocal consumer_task
        consumer_task = asyncio.current_task()
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            lifecycle.events.append("credential consumer stopped")

    monkeypatch.setattr(
        "ge_api.services.credential_display_deadlines.credential_display_deadlines",
        consume,
    )
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(started.wait(), 0.5)
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 0.5)
        assert consumer_task is not None and consumer_task.cancelled()
        assert lifecycle.events.index("credential consumer stopped") < (
            lifecycle.events.index("engine disposed")
        )
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
@pytest.mark.parametrize(
    "consumer_path",
    [
        "ge_api.services.campaign_follow_asks.campaign_follows",
        "ge_api.services.campaign_expiry.campaign_expiries",
        "ge_api.services.credential_display_deadlines.credential_display_deadlines",
    ],
    ids=["follow", "expiry", "credential-display"],
)
async def test_deadline_and_follow_consumers_are_served_by_the_control_worker(
    lifecycle, monkeypatch, scope, starts, consumer_path
):
    """Only a control worker serves follow asks and stored deadlines."""
    lifecycle.settings.serves = [scope]
    started = asyncio.Event()
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )

    async def consume(factory, stop):
        """Check the consumer dependency and remain alive until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr(consumer_path, consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(("scope", "wakes"), [("control", True), ("shared", False)])
async def test_only_the_control_worker_wakes_the_dispatcher(lifecycle, scope, wakes):
    """A control worker wakes its dispatcher at start and on its deployment's notice."""
    lifecycle.settings.serves = [scope]
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(startup_complete.wait(), 2)
        for notices in range(2):
            for _ in range(20):
                await asyncio.sleep(0)
            assert lifecycle.wake_dispatcher.await_count == (notices + 1) * wakes
            main.worker_wakes.receive(
                None,
                0,
                main.QUEUE_CHANNEL,
                f"queue:dispatcher:{main.get_settings().deployment}",
            )
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_comparison_asks_are_served_by_the_control_worker(
    lifecycle, monkeypatch, scope, starts
):
    """Only a control worker answers the asks a failed comparison measure leaves."""
    lifecycle.settings.serves = [scope]
    started = asyncio.Event()
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )

    async def consume(factory, stop):
        """Check the consumer dependency and remain alive until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr("ge_api.services.comparison_asks.comparison_asks", consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_page_key_asks_are_served_by_the_control_worker(
    lifecycle, monkeypatch, scope, starts
):
    """Only a control worker answers the asks an unlocked page key drop leaves."""
    lifecycle.settings.serves = [scope]
    started = asyncio.Event()
    startup_complete = asyncio.Event()

    def started_up(*_args):
        """Mark that the worker reached the end of its startup."""
        startup_complete.set()

    lifecycle.service.watch_supervisors.side_effect = started_up

    async def consume(factory, stop):
        """Check the consumer dependency and remain alive until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr("ge_api.services.board_keys.page_key_asks", consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_page_key_ask_consumer_exit_stops_worker(lifecycle, monkeypatch):
    """A dead page key ask consumer cannot leave a healthy-looking control worker."""
    monkeypatch.setattr("ge_api.services.board_keys.page_key_asks", AsyncMock())
    with pytest.raises(WorkerFailFast, match="page key ask consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_reader_change_asks_are_served_by_the_control_worker(
    lifecycle, monkeypatch, scope, starts
):
    """Only a control worker routes the asks a reader-visible change leaves."""
    lifecycle.settings.serves = [scope]
    started = asyncio.Event()
    startup_complete = asyncio.Event()

    def started_up(*_args):
        """Mark that the worker reached the end of its startup."""
        startup_complete.set()

    lifecycle.service.watch_supervisors.side_effect = started_up

    async def consume(factory, stop):
        """Check the consumer dependency and remain alive until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr("ge_api.services.reader_changes.reader_change_asks", consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_reader_change_ask_consumer_exit_stops_worker(lifecycle, monkeypatch):
    """A dead reader change ask consumer cannot leave a healthy control worker."""
    monkeypatch.setattr(
        "ge_api.services.reader_changes.reader_change_asks", AsyncMock()
    )
    with pytest.raises(WorkerFailFast, match="reader change ask consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_behind_fork_asks_are_served_by_the_control_worker(
    lifecycle, monkeypatch, scope, starts
):
    """Only a control worker drains queued behind-forks summary asks."""
    lifecycle.settings.serves = [scope]
    started = asyncio.Event()
    startup_complete = asyncio.Event()

    def started_up(*_args):
        """Mark that the worker reached the end of its startup."""
        startup_complete.set()

    lifecycle.service.watch_supervisors.side_effect = started_up

    async def consume(factory, stop):
        """Check the consumer dependency and remain alive until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr("ge_api.services.behind_fork_state.behind_fork_asks", consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_behind_fork_ask_consumer_exit_stops_worker(lifecycle, monkeypatch):
    """A dead behind-fork ask consumer cannot leave a healthy-looking control worker."""
    monkeypatch.setattr(
        "ge_api.services.behind_fork_state.behind_fork_asks", AsyncMock()
    )
    with pytest.raises(WorkerFailFast, match="behind fork ask consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
@pytest.mark.parametrize(
    "consumer_path",
    [
        "ge_api.services.relay_lapses.relay_lapses",
        "ge_api.services.vault_endpoint_rows.vault_endpoint_rows",
    ],
)
async def test_endpoint_consumers_are_served_by_the_control_worker(
    lifecycle, monkeypatch, scope, starts, consumer_path
):
    """Only a control worker serves endpoint deadlines and display events."""
    lifecycle.settings.serves = [scope]
    started = asyncio.Event()
    startup_complete = asyncio.Event()

    def started_up(*_args):
        """Mark that the worker reached the end of its startup."""
        startup_complete.set()

    lifecycle.service.watch_supervisors.side_effect = started_up

    async def consume(factory, stop):
        """Check the consumer dependency and remain alive until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr(consumer_path, consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_relay_lapse_consumer_exit_stops_worker(lifecycle, monkeypatch):
    """A dead relay-lapse consumer cannot leave a healthy-looking control worker."""
    monkeypatch.setattr("ge_api.services.relay_lapses.relay_lapses", AsyncMock())
    with pytest.raises(WorkerFailFast, match="relay lapses consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_agent_verdict_rows_are_served_by_the_control_worker(
    lifecycle, monkeypatch, scope, starts
):
    """Only a control worker rebuilds stored verdicts, with the worker's own reads."""
    lifecycle.settings.serves = [scope]
    started = asyncio.Event()
    startup_complete = asyncio.Event()

    def started_up(*_args):
        """Mark that the worker reached the end of its startup."""
        startup_complete.set()

    lifecycle.service.watch_supervisors.side_effect = started_up

    async def consume(factory, stop, **reads):
        """Check the injected reads and remain alive until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        assert reads == {
            "catalogs": lifecycle.service.model_catalogs,
            "settings": lifecycle.services.settings,
            "model_catalogs": lifecycle.api.credential_model_catalogs,
            "gateway_available": False,
        }
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr(
        "ge_api.services.agent_verdict_rows.agent_verdict_rows", consumer
    )
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_agent_verdict_consumer_exit_stops_worker(lifecycle, monkeypatch):
    """A dead verdict consumer cannot leave a healthy-looking control worker."""
    monkeypatch.setattr(
        "ge_api.services.agent_verdict_rows.agent_verdict_rows", AsyncMock()
    )
    with pytest.raises(WorkerFailFast, match="agent verdicts consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


async def test_comparison_ask_consumer_exit_stops_worker(lifecycle, monkeypatch):
    """A dead comparison ask consumer cannot leave a healthy-looking control worker."""
    monkeypatch.setattr("ge_api.services.comparison_asks.comparison_asks", AsyncMock())
    with pytest.raises(WorkerFailFast, match="comparison ask consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


@pytest.mark.parametrize(
    ("consumer_path", "name"),
    [
        ("ge_api.services.campaign_follow_asks.campaign_follows", "campaign follow"),
        ("ge_api.services.campaign_expiry.campaign_expiries", "campaign expiry"),
        (
            "ge_api.services.credential_display_deadlines.credential_display_deadlines",
            "credential display deadlines",
        ),
        (
            "ge_api.services.vault_endpoint_rows.vault_endpoint_rows",
            "endpoint displays",
        ),
        (
            "ge_api.services.invitation_expiry.invitation_expiries",
            "invitation expiries",
        ),
    ],
)
async def test_deadline_or_follow_consumer_exit_stops_worker(
    lifecycle, monkeypatch, consumer_path, name
):
    """A dead deadline or follow consumer fails the control worker."""
    monkeypatch.setattr(consumer_path, AsyncMock())
    with pytest.raises(WorkerFailFast, match=f"{name} consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


async def test_cli_consumer_exit_stops_worker(lifecycle, monkeypatch):
    """A dead listing consumer cannot leave a healthy-looking control worker."""
    lifecycle.services.settings.cli_model_listing_enabled = True
    monkeypatch.setattr(main, "run_listing_consumer", AsyncMock())
    with pytest.raises(WorkerFailFast, match="cli listing consumer stopped"):
        await asyncio.wait_for(main.run(), 2)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_plugin_trigger_renewals_are_served_by_the_control_worker(
    lifecycle, monkeypatch, scope, starts
):
    """Only a control worker with a trigger project runs `trigger_renewals`."""
    lifecycle.settings.serves = [scope]
    lifecycle.settings.plugin_trigger_project = "proj-1"
    started = asyncio.Event()
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )

    async def consume(factory, stop, *, project, token):
        """Verify wired dependencies and wait until worker shutdown."""
        assert factory is lifecycle.sessionmaker
        assert project == "proj-1"
        assert callable(token)
        started.set()
        await stop.wait()

    consumer = AsyncMock(side_effect=consume)
    monkeypatch.setattr(main, "build_trigger_consumer", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "trigger_renewals", consumer)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        if starts:
            await asyncio.wait_for(started.wait(), 2)
        else:
            consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_plugin_trigger_renewal_consumer_exit_stops_worker(
    lifecycle, monkeypatch
):
    """A dead plugin trigger renewal consumer stops the control worker."""
    lifecycle.settings.plugin_trigger_project = "proj-1"
    monkeypatch.setattr(main, "build_trigger_consumer", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "trigger_renewals", AsyncMock())
    with pytest.raises(
        WorkerFailFast, match="plugin trigger renewals consumer stopped"
    ):
        await asyncio.wait_for(main.run(), 2)


@pytest.mark.parametrize(("scope", "starts"), [("host", True), ("control", False)])
async def test_only_a_host_worker_runs_exited_supervisor_start_pass(
    lifecycle, monkeypatch, scope, starts
):
    """Only a worker serving `host` checks local supervisors at startup."""
    lifecycle.settings.serves = [scope]
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )
    start_pass = Mock()
    monkeypatch.setattr("ge_worker.local_supervisors.wake_exited_beside", start_pass)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        assert start_pass.called is starts
        if starts:
            assert start_pass.call_args.args[0] is lifecycle.service
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("host", False)])
async def test_only_a_control_worker_runs_expiring_sessions_start_pass(
    lifecycle, monkeypatch, scope, starts
):
    """Only a worker serving `control` wakes live expiring Task QA sessions at start."""
    lifecycle.settings.serves = [scope]
    startup_complete = asyncio.Event()
    lifecycle.service.watch_supervisors.side_effect = lambda *_args: (
        startup_complete.set()
    )
    start_pass = Mock()
    monkeypatch.setattr(main, "wake_expiring_sessions_beside", start_pass)
    jobs = SimpleNamespace(
        all=lambda: [],
        wake=Mock(),
        wake_dispatcher=AsyncMock(),
        wake_task_qa=Mock(),
    )
    monkeypatch.setattr(main, "JobActivities", lambda *_args, **_kwargs: jobs)
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.wait_for(startup_complete.wait(), 2)
        assert start_pass.called is starts
        if starts:
            assert start_pass.call_args.args == (lifecycle.service, jobs.wake_task_qa)
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


def _record_passes(monkeypatch) -> list:
    """The callback of each pass the worker starts, in order."""
    order: list = []
    created = asyncio.create_task

    def record(coroutine, **kwargs):
        """Keep the callback a supervised pass closes over."""
        if coroutine.cr_code.co_name == "invoke" and "callback" in (
            coroutine.cr_frame.f_locals
        ):
            order.append(coroutine.cr_frame.f_locals["callback"])
        return created(coroutine, **kwargs)

    monkeypatch.setattr(asyncio, "create_task", record)
    return order


def _identity_slot(callbacks: list) -> list:
    """The callbacks between campaign reconcile and runner image preparation."""
    names = [getattr(callback, "func", callback) for callback in callbacks]
    before = names.index(main._reconcile_campaigns_at_start)
    after = names.index(main._prepare_runner_images_at_start)
    return names[before + 1 : after]


async def test_identity_startup_order(lifecycle, monkeypatch):
    """Omitting the field keeps the built-in pass between its two neighbours."""
    order = _record_passes(monkeypatch)
    await _serve_until_entered(lifecycle)
    assert _identity_slot(order) == [main._sync_workos_identities_at_start]
    lifecycle.service.sync_workos_identities.assert_awaited()


@pytest.mark.parametrize("replacement", ["one", "none"])
async def test_identity_startup_replacement(lifecycle, monkeypatch, replacement):
    """A tuple replaces the built-in pass, and () starts nothing in its slot."""
    order = _record_passes(monkeypatch)
    ran: list[str] = []

    async def once():
        """Record that the replacement ran."""
        ran.append("replacement")

    registered = (("replacement", once),) if replacement == "one" else ()

    @asynccontextmanager
    async def bind(_context):
        """Replace the built-in identity startup."""
        yield WorkerRegistration(identity_startup=registered)

    await _serve_until_entered(lifecycle, bind)
    slot = _identity_slot(order)
    assert slot == ([once] if replacement == "one" else [])
    assert main._sync_workos_identities_at_start not in slot
    lifecycle.service.sync_workos_identities.assert_not_awaited()
    assert ran == (["replacement"] if replacement == "one" else [])


def _record_consumers(monkeypatch) -> tuple[list, asyncio.Event]:
    """The callback of each task the worker creates, in order."""
    order: list = []
    seen = asyncio.Event()
    created = asyncio.create_task

    def record(coroutine, **kwargs):
        """Keep the callback while its frame is still alive."""
        local = coroutine.cr_frame.f_locals
        callback = local.get("consumer", local.get("func", local.get("self")))
        order.append((coroutine.cr_code.co_name, getattr(callback, "func", callback)))
        if coroutine.cr_code.co_name == "_consume":
            seen.set()
        return created(coroutine, **kwargs)

    monkeypatch.setattr(asyncio, "create_task", record)
    return order, seen


def _names(started: list) -> list:
    """The coroutine name, or the wrapped callback's name for a partial."""
    return [
        callback.__name__ if name == "partial" and callback is not None else name
        for name, callback in started
    ]


def _supervised(started: list) -> list:
    """The callbacks the worker supervises through its consumer wrapper."""
    return [
        callback.__name__
        for name, callback in started
        if name == "_consume" and callback is not None
    ]


async def test_invitation_expiry_order(lifecycle, monkeypatch):
    """Omitting the field starts the built-in expiry consumer."""
    order, seen = _record_consumers(monkeypatch)
    await _serve_until_entered(lifecycle, seen=seen)
    assert _supervised(order) == ["wait_for_shutdown"]


@pytest.mark.parametrize("replacement", ["one", "none"])
async def test_invitation_expiry_replacement(lifecycle, monkeypatch, replacement):
    """A tuple replaces the built-in consumer, and () starts none in its slot."""
    order, seen = _record_consumers(monkeypatch)
    ran: list[str] = []
    if replacement == "none":
        monkeypatch.setattr(
            "ge_api.services.campaign_expiry.campaign_expiries",
            AsyncMock(side_effect=lambda *_args, **_kwargs: seen.set()),
        )

    async def once(stop):
        """Record that the replacement ran, then wait for shutdown."""
        ran.append("replacement")
        await stop.wait()

    registered = (("replacement", once),) if replacement == "one" else ()

    @asynccontextmanager
    async def bind(_context):
        """Replace the built-in invitation expiry consumer."""
        yield WorkerRegistration(invitation_expiries=registered)

    await _serve_until_entered(lifecycle, bind, seen=seen)
    supervised = _supervised(order)
    assert supervised == (["once"] if replacement == "one" else [])
    assert "invitation_expiries" not in supervised
    assert ran == (["replacement"] if replacement == "one" else [])


@pytest.mark.parametrize("scope", ["host", "scores"])
async def test_invitation_expiry_stays_off_a_non_control_worker(
    lifecycle, monkeypatch, scope
):
    """A worker that does not serve control starts no expiry consumer."""
    order, _seen = _record_consumers(monkeypatch)
    lifecycle.settings.serves = [scope]

    async def once(stop):
        """A replacement that must not start off the control queue."""
        await stop.wait()

    @asynccontextmanager
    async def bind(_context):
        """Offer a replacement the non-control worker must ignore."""
        yield WorkerRegistration(invitation_expiries=(("replacement", once),))

    await _serve_until_entered(lifecycle, bind)
    names = _names(order)
    assert "invitation_expiries" not in names and "wait_for_shutdown" not in names
    assert "once" not in names
    assert "relay_lapses" not in names and "agent_verdict_rows" not in names


async def test_usage_delivery_consumer_default_starts_built_in_drain(
    lifecycle, monkeypatch
):
    """Omitting usage_delivery_consumers keeps the built-in Stripe usage drain."""
    lifecycle.settings.stripe_meter_secret_key = SecretStr("meter-test-key")
    lifecycle.settings.stripe_meter_event_name = "compute_charge_cents"
    built_in = asyncio.Event()

    async def drain(sessionmaker, settings, stop):
        """Record that the built-in drain started and wait for shutdown."""
        assert sessionmaker is lifecycle.sessionmaker
        assert settings is lifecycle.settings
        built_in.set()
        await stop.wait()

    monkeypatch.setattr(main, "_supervise_stripe_usage_drain", drain)
    await _serve_until_entered(lifecycle)
    assert built_in.is_set()


@pytest.mark.parametrize("replacement", ["one", "none", "fault"])
async def test_usage_delivery_consumer_replacement_skips_built_in_drain(
    lifecycle, monkeypatch, caplog, replacement
):
    """A tuple replaces the built-in drain, () starts neither, and faults cancel it."""
    lifecycle.settings.stripe_meter_secret_key = SecretStr("meter-test-key")
    lifecycle.settings.stripe_meter_event_name = "compute_charge_cents"
    built_in = AsyncMock()
    monkeypatch.setattr(main, "_supervise_stripe_usage_drain", built_in)
    events: list[str] = []
    started = asyncio.Event()

    async def consume(stop):
        """Wait for stop on normal shutdown or fail_fast cancellation on fault."""
        started.set()
        events.append("started")
        try:
            if replacement == "fault":
                await lifecycle.entered.wait()
                main.fail_fast_causes.append(WorkerFailFast("lease lost"))
                main.fail_fast.set()
                await asyncio.Event().wait()
            await stop.wait()
            events.append("drained")
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    registered = () if replacement == "none" else (("Stripe usage", consume),)

    @asynccontextmanager
    async def bind(_context):
        """Replace the built-in usage delivery consumer and recovery."""
        yield WorkerRegistration(
            usage_delivery_consumers=registered,
            usage_delivery_recovery=(),
        )

    with caplog.at_level(logging.INFO, logger="ge_worker"):
        if replacement == "fault":
            with pytest.raises(WorkerFailFast, match="lease lost"):
                await asyncio.wait_for(main.serve(lifecycle.settings, factory=bind), 2)
        else:
            await _serve_until_entered(lifecycle, bind)

    built_in.assert_not_awaited()
    assert "Stripe usage disabled" not in caplog.text
    if replacement == "one":
        assert events == ["started", "drained"]
    elif replacement == "fault":
        assert events == ["started", "cancelled"]
    else:
        assert events == []


async def test_usage_delivery_consumer_skipped_outside_control_scope(
    lifecycle, monkeypatch
):
    """A non-control worker never starts registered usage_delivery_consumers."""
    lifecycle.settings.serves = ["shared"]
    consumer = AsyncMock()

    @asynccontextmanager
    async def bind(_context):
        """Supply a usage delivery consumer that must stay idle off control."""
        yield WorkerRegistration(
            usage_delivery_consumers=(("Stripe usage", consumer),),
            usage_delivery_recovery=(),
        )

    await _serve_until_entered(lifecycle, bind)
    consumer.assert_not_awaited()


async def test_compute_usage_stored_default_starts_built_in_consumer(
    lifecycle, monkeypatch
):
    """Omitting compute_usage_stored keeps the built-in stored views consumer."""
    import ge_api.services.compute_usage_stored as stored_mod

    lifecycle.settings.usage_close_enabled = True
    built_in = asyncio.Event()
    thresholds: list[int | None] = []

    async def built_in_consumer(sessionmaker, stop, *, spend_alert_threshold_cents):
        """Record built-in start arguments and wait for shutdown."""
        assert sessionmaker is lifecycle.sessionmaker
        thresholds.append(spend_alert_threshold_cents)
        built_in.set()
        await stop.wait()

    monkeypatch.setattr(stored_mod, "compute_usage_stored", built_in_consumer)
    await _serve_until_entered(lifecycle)
    assert built_in.is_set()
    assert thresholds == [int(lifecycle.settings.spend_alert_usd * 100)]


@pytest.mark.parametrize("replacement", ["one", "none", "fault", "early_exit"])
async def test_compute_usage_stored_replacement_skips_built_in_consumer(
    lifecycle, monkeypatch, replacement
):
    """A tuple replaces built-in compute_usage_stored, () disables, faults cancel."""
    import ge_api.services.compute_usage_stored as stored_mod

    lifecycle.settings.usage_close_enabled = True
    built_in = AsyncMock()
    monkeypatch.setattr(stored_mod, "compute_usage_stored", built_in)
    events: list[str] = []

    async def consume(stop):
        """Exercise drain, fail_fast cancellation, or unexpected early stop."""
        events.append("started")
        try:
            if replacement == "early_exit":
                await lifecycle.entered.wait()
                return
            if replacement == "fault":
                await lifecycle.entered.wait()
                main.fail_fast_causes.append(WorkerFailFast("lease lost"))
                main.fail_fast.set()
                await asyncio.Event().wait()
            await stop.wait()
            events.append("drained")
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    registered = () if replacement == "none" else (("compute usage", consume),)

    @asynccontextmanager
    async def bind(_context):
        """Replace the built-in compute_usage_stored consumer."""
        yield WorkerRegistration(compute_usage_stored=registered)

    if replacement == "fault":
        with pytest.raises(WorkerFailFast, match="lease lost"):
            await asyncio.wait_for(main.serve(lifecycle.settings, factory=bind), 2)
    elif replacement == "early_exit":
        with pytest.raises(
            WorkerFailFast, match="compute usage consumer stopped unexpectedly"
        ):
            await asyncio.wait_for(main.serve(lifecycle.settings, factory=bind), 2)
    else:
        await _serve_until_entered(lifecycle, bind)

    built_in.assert_not_awaited()
    if replacement == "one":
        assert events == ["started", "drained"]
    elif replacement == "fault":
        assert events == ["started", "cancelled"]
    elif replacement == "early_exit":
        assert events == ["started"]
    else:
        assert events == []


async def test_compute_usage_stored_skipped_outside_control_scope(
    lifecycle, monkeypatch
):
    """A non-control worker never starts registered compute_usage_stored consumers."""
    lifecycle.settings.serves = ["shared"]
    consumer = AsyncMock()

    @asynccontextmanager
    async def bind(_context):
        """Supply a compute_usage_stored consumer that must stay idle off control."""
        yield WorkerRegistration(compute_usage_stored=(("compute usage", consumer),))

    await _serve_until_entered(lifecycle, bind)
    consumer.assert_not_awaited()


async def _serve_until_entered(lifecycle, factory=None, seen=None):
    """Serve until the worker enters, then stop it."""
    running = asyncio.create_task(main.serve(lifecycle.settings, factory=factory))
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        if seen is not None:
            await asyncio.wait_for(seen.wait(), 2)
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "built-in"])
async def test_startup_pass_failure_stops_worker(lifecycle, registered):
    """An unhandled failure stops serving and reaches the caller after cleanup."""
    failure = RuntimeError("unhandled startup failure")
    if not registered:
        lifecycle.trace_refresh.side_effect = failure

    @asynccontextmanager
    async def bind(_context):
        """Use the same label as the built-in pass so neither can hide the other."""
        callback = AsyncMock(side_effect=failure if registered else None)
        yield WorkerRegistration(startup=(("trace metrics refresh", callback),))

    with pytest.raises(RuntimeError, match="unhandled startup failure") as stopped:
        await asyncio.wait_for(main.serve(lifecycle.settings, factory=bind), 0.5)
    assert stopped.value is failure
    assert lifecycle.stop.is_set()
    assert lifecycle.events.index("consumer stopped") < lifecycle.events.index(
        "worker exited"
    )
    assert lifecycle.events[-1] == "locks released"


async def test_startup_pass_return_keeps_serving_until_sigterm(lifecycle):
    """Finishing startup work leaves the control worker serving its queues."""
    finished = asyncio.Event()

    async def once():
        """Notify the test after the pass task has returned."""
        task = asyncio.current_task()
        assert task is not None
        task.add_done_callback(lambda _: finished.set())

    @asynccontextmanager
    async def bind(_context):
        """Register a successful pass."""
        yield WorkerRegistration(startup=(("example", once),))

    running = asyncio.create_task(main.serve(lifecycle.settings, factory=bind))
    try:
        await asyncio.wait_for(finished.wait(), 0.5)
        assert not running.done()
        assert not lifecycle.stop.is_set()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 0.5)
        assert lifecycle.events[-1] == "locks released"
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_registered_control_tasks_drain_before_resources(lifecycle):
    """A duplicate label still leaves both consumers supervised through shutdown."""
    started = asyncio.Event()
    events = lifecycle.events

    async def once():
        """Record cancellation of a start pass still in flight."""
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            events.append("pass cancelled")

    async def consume(stop):
        """Stop after the start pass and both consumers have begun."""
        await started.wait()
        await lifecycle.started.wait()
        lifecycle.signals[signal.SIGTERM]()
        await stop.wait()
        events.append("extra drained")

    @asynccontextmanager
    async def bind(context):
        """Borrow this process's services until the workers have exited."""
        assert context.sessions is lifecycle.sessionmaker
        assert context.services is lifecycle.services
        assert context.settings is lifecycle.settings
        try:
            yield WorkerRegistration(
                consumers=(("display preparation", consume),),
                startup=(("extra", once),),
            )
        finally:
            events.append("extra closed")

    await asyncio.wait_for(main.run(factory=bind), 1)
    for event in ("extra drained", "consumer stopped", "pass cancelled"):
        assert events.index(event) < events.index("worker exited")
    assert events[-5:] == [
        "extra closed",
        "service closed",
        "engine disposed",
        "lease released",
        "locks released",
    ]


@pytest.mark.parametrize("mode", ["early", "fault", "cancel"])
async def test_registered_consumer_shutdown(lifecycle, mode):
    """An early exit fails the worker, a fault cancels, and task cancellation drains."""
    events = lifecycle.events
    owner = asyncio.current_task()
    assert owner is not None

    async def consume(stop):
        """Expose one exit path for each cause of shutdown."""
        await lifecycle.started.wait()
        try:
            if mode == "early":
                return
            if mode == "fault":
                main.fail_fast_causes.append(WorkerFailFast("lease lost"))
                main.fail_fast.set()
                await asyncio.Event().wait()
            else:
                owner.cancel()
                await stop.wait()
                events.append("extra drained")
        finally:
            events.append("extra stopped")

    @asynccontextmanager
    async def bind(context):
        """Supply one long-lived consumer."""
        yield WorkerRegistration(consumers=(("example", consume),))

    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await main.run(factory=bind)
        assert "extra drained" in events
    else:
        message = (
            "lease lost" if mode == "fault" else "example consumer stopped unexpectedly"
        )
        with pytest.raises(WorkerFailFast, match=message):
            await asyncio.wait_for(main.run(factory=bind), 1)
    assert events.index("extra stopped") < events.index("worker exited")
    assert events[-1] == "locks released"


async def test_failed_worker_construction_unwinds_factory_and_identity(
    lifecycle, monkeypatch
):
    """A rejected Temporal registration releases every earlier owner in order."""
    from ge_core.config import IdentityBackend

    lifecycle.core.identity.backend = IdentityBackend.OIDC
    events = lifecycle.events
    delegate = object()
    build = Mock(return_value=lifecycle.services)
    monkeypatch.setattr(main, "build_services", build)
    monkeypatch.setattr(
        main, "_worker", Mock(side_effect=ValueError("duplicate activity"))
    )

    @asynccontextmanager
    async def identity(settings, database, sessions):
        """Open the provider before constructing runner services."""
        assert (settings, database, sessions) == (
            lifecycle.core,
            lifecycle.api,
            lifecycle.sessionmaker,
        )
        try:
            yield delegate
        finally:
            events.append("identity closed")

    @asynccontextmanager
    async def bind(context):
        """Release any clients borrowed by activity methods before the job service."""
        try:
            yield WorkerRegistration()
        finally:
            events.append("factory closed")

    with pytest.raises(ValueError, match="duplicate activity"):
        await main.run(factory=bind, oidc_factory=identity)
    assert build.call_args.kwargs["oidc_provider"] is delegate
    assert build.call_args.kwargs["principal_repository"] is None
    lifecycle.listener.close.assert_awaited_once()
    assert events == [
        "factory closed",
        "service closed",
        "identity closed",
        "lease released",
        "locks released",
        "engine disposed",
    ]


@pytest.mark.parametrize("scores_only", [True, False])
async def test_one_factory_per_process_scopes_scores_and_skips_control(
    lifecycle, monkeypatch, scores_only
):
    """Scores take their handlers with or without a job queue in the same process."""
    lifecycle.settings.serves = ["scores"] if scores_only else ["shared", "scores"]
    calls = []
    consumer = AsyncMock()
    once = AsyncMock()
    score_queue = QueueRegistration(activities=(AsyncMock(),))

    @asynccontextmanager
    async def bind(context):
        """Supply distinct score handlers and control tasks that must stay idle."""
        calls.append(context.services)
        yield WorkerRegistration(
            queues={"scores": score_queue},
            consumers=(("skip", consumer),),
            startup=(("skip", once),),
        )

    scores = Mock(wraps=main._score_worker)
    jobs = Mock(wraps=main._worker)
    monkeypatch.setattr(main, "_score_worker", scores)
    monkeypatch.setattr(main, "_worker", jobs)
    running = asyncio.create_task(main.run(factory=bind))
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 1)
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 1)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert calls == [None if scores_only else lifecycle.services]
    assert scores.call_args.args[-1] is score_queue
    if scores_only:
        jobs.assert_not_called()
    else:
        assert jobs.call_args.args[-1].activities == ()
    consumer.assert_not_called()
    once.assert_not_called()
