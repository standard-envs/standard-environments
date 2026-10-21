"""The control worker owns and supervises preparation consumers until shutdown."""

import asyncio
import signal
from collections.abc import Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import pytest

from ge_core.config import TemporalSettings
from ge_worker import main
from ge_worker.schema_gate import WorkerFailFast
from ge_worker.settings import WorkerSettings


@pytest.fixture
async def lifecycle(monkeypatch, tmp_path):
    """Keep the real worker lifecycle and replace its external startup services."""
    events = []
    signals: dict[signal.Signals, Callable[[], None]] = {}
    settings = WorkerSettings(_env_file=None, serves=["control"])  # type: ignore[call-arg]
    core = SimpleNamespace(
        runner_work_dir=tmp_path,
        job_temporal=TemporalSettings().for_deployment("test"),
        deployment="test",
    )
    api = SimpleNamespace(required_database_url=lambda: "unused")
    services = SimpleNamespace(
        runners={},
        storage=object(),
        secrets=object(),
        identity=SimpleNamespace(principal_for=AsyncMock()),
        settings=SimpleNamespace(
            identity=SimpleNamespace(api_key_prefix="test"), deployment="test"
        ),
    )
    service = SimpleNamespace(
        publish_runner_policy=AsyncMock(),
        close=AsyncMock(side_effect=lambda: events.append("service closed")),
        _lane_output_storage=object(),
    )
    lease = SimpleNamespace(
        release=AsyncMock(side_effect=lambda: events.append("lease released"))
    )
    api.cloud_sql_instance = None
    api.cloud_sql_impersonate = None
    state = SimpleNamespace(
        settings=settings,
        api=api,
        started=asyncio.Event(),
        draining=asyncio.Event(),
        drained=asyncio.Event(),
        entered=asyncio.Event(),
        mode="stop",
        failure=RuntimeError("display storage unavailable"),
        comparison_failure=RuntimeError("comparison storage unavailable"),
        comparison_mode="wait",
        events=events,
        signals=signals,
        sessionmaker=object(),
        services=services,
        service=service,
        private_storage=object(),
        comparison_started=asyncio.Event(),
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

    @asynccontextmanager
    async def worker(*_args):
        """Record when Temporal polling starts and when its context is closed."""
        events.append("worker entered")
        state.entered.set()
        try:
            yield
        finally:
            events.append("worker exited")

    state.consumer = AsyncMock(side_effect=prepare)

    async def prepare_comparison(_factory, _resolve, stop):
        """Expose normal completion, failure and shutdown for comparison reads."""
        events.append("comparison consumer started")
        state.comparison_started.set()
        try:
            if state.comparison_mode == "return":
                return
            if state.comparison_mode == "cancel":
                raise asyncio.CancelledError
            if state.comparison_mode == "error":
                raise state.comparison_failure
            await stop.wait()
            if state.comparison_mode == "drain_error":
                raise state.comparison_failure
        finally:
            events.append("comparison consumer stopped")

    state.comparison_consumer = AsyncMock(side_effect=prepare_comparison)
    state.score_started = asyncio.Event()

    async def project_scores(_factory, stop, after=None):
        """Wait for the start-up refresh, then drain until shutdown, as the real loop
        does once it has queued every family."""
        if after is not None:
            await after
        state.score_started.set()
        await stop.wait()

    state.score_consumer = AsyncMock(side_effect=project_scores)
    state.trace_refresh = AsyncMock(return_value={})
    monkeypatch.setattr(main, "get_worker_settings", lambda: settings)
    monkeypatch.setattr(main, "get_settings", lambda: core)
    monkeypatch.setattr(main, "get_api_settings", lambda: api)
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
    monkeypatch.setattr(main, "set_dispatcher_waker", Mock())
    for name in (
        "JobActivities",
        "RepoImportActivities",
        "PluginRunActivities",
        "TaskQaActivities",
    ):
        monkeypatch.setattr(
            main, name, lambda *_args, **_kwargs: SimpleNamespace(all=lambda: [])
        )
    monkeypatch.setattr(main, "github_app_config", lambda *_: None)
    monkeypatch.setattr(main, "run_reads", lambda *_: None)
    monkeypatch.setattr(main, "build_plugin_run_deps", AsyncMock())
    monkeypatch.setattr(main, "ensure_schedules", AsyncMock())
    monkeypatch.setattr(main, "_worker", worker)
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
    monkeypatch.setattr(
        "ge_api.services.comparison_reads.run_comparison_preparation",
        state.comparison_consumer,
    )
    monkeypatch.setattr(
        "ge_api.services.score_projection.run_score_projection", state.score_consumer
    )
    monkeypatch.setattr(
        "ge_api.services.trace_metrics.refresh_stale_metrics", state.trace_refresh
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


@pytest.mark.parametrize(
    ("scope", "zero_enabled", "starts_comparison"),
    [("control", True, True), ("control", False, False), ("shared", True, False)],
)
async def test_comparison_consumer_requires_enabled_control_queue(
    lifecycle, scope, zero_enabled, starts_comparison
):
    """Only an enabled control worker owns the comparison preparation consumer."""
    lifecycle.settings.serves = [scope]
    lifecycle.api.zero_enabled = zero_enabled
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        if starts_comparison:
            await asyncio.wait_for(lifecycle.comparison_started.wait(), 2)
            lifecycle.comparison_consumer.assert_awaited_once_with(
                lifecycle.sessionmaker,
                lifecycle.services.identity.principal_for,
                lifecycle.stop,
            )
        else:
            lifecycle.comparison_consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(("scope", "starts"), [("control", True), ("shared", False)])
async def test_score_projector_runs_on_the_control_queue_only(lifecycle, scope, starts):
    """Exactly one worker kind drains the score refresh queue."""
    lifecycle.settings.serves = [scope]
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        if starts:
            await asyncio.wait_for(lifecycle.score_started.wait(), 2)
            lifecycle.score_consumer.assert_awaited_once_with(
                lifecycle.sessionmaker, lifecycle.stop, after=ANY
            )
        else:
            lifecycle.score_consumer.assert_not_called()
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("mode", ["return", "cancel", "error"])
async def test_unexpected_comparison_consumer_exit_stops_worker(lifecycle, mode):
    """Completion, cancellation and failure all shut down comparison polling."""
    lifecycle.api.zero_enabled = True
    lifecycle.comparison_mode = mode
    expected = RuntimeError if mode == "error" else WorkerFailFast
    message = {
        "return": "comparison preparation consumer stopped unexpectedly",
        "cancel": "comparison preparation consumer was cancelled",
        "error": "comparison storage unavailable",
    }[mode]
    with pytest.raises(expected, match=message) as stopped:
        await asyncio.wait_for(main.run(), 2)
    if mode == "error":
        assert stopped.value is lifecycle.comparison_failure
    assert lifecycle.stop.is_set()
    assert lifecycle.events.index(
        "comparison consumer stopped"
    ) < lifecycle.events.index("worker exited")
    assert lifecycle.events[-5:] == [
        "worker exited",
        "service closed",
        "engine disposed",
        "lease released",
        "locks released",
    ]


async def test_simultaneous_consumer_failures_are_observed_before_cleanup(
    lifecycle, monkeypatch
):
    """Both consumer failures are collected before polling and resources close."""
    observed = set()

    def record(error):
        """Retain the first observation time for each consumer failure."""
        if error not in observed:
            observed.add(error)
            lifecycle.events.append(f"observed {error}")

    class ObservedTask(asyncio.Task):
        """Record exception retrieval without consuming a failure in the test."""

        def exception(self):
            """Record errors consumed by shutdown gathering."""
            error = super().exception()
            if error is not None:
                record(error)
            return error

        def result(self):
            """Record errors consumed by direct supervision."""
            try:
                return super().result()
            except Exception as error:
                record(error)
                raise

    monkeypatch.setattr(asyncio, "create_task", ObservedTask)
    lifecycle.api.zero_enabled = True
    lifecycle.mode = lifecycle.comparison_mode = "error"
    with pytest.raises(RuntimeError) as stopped:
        await asyncio.wait_for(main.run(), 2)
    assert stopped.value is lifecycle.comparison_failure
    assert observed == {lifecycle.failure, lifecycle.comparison_failure}
    assert lifecycle.stop.is_set()
    for error in observed:
        assert lifecycle.events.index(f"observed {error}") < lifecycle.events.index(
            "worker exited"
        )
    for event in ("consumer stopped", "comparison consumer stopped"):
        assert lifecycle.events.index(event) < lifecycle.events.index("worker exited")
    assert lifecycle.events[-5:] == [
        "worker exited",
        "service closed",
        "engine disposed",
        "lease released",
        "locks released",
    ]


@pytest.mark.parametrize("consumer", ["display", "comparison"])
async def test_shutdown_consumer_failure_propagates_after_cleanup(lifecycle, consumer):
    """Gathering consumers still surfaces errors raised while draining shutdown."""
    lifecycle.api.zero_enabled = True
    if consumer == "display":
        lifecycle.mode = "drain_error"
        expected = lifecycle.failure
    else:
        lifecycle.comparison_mode = "drain_error"
        expected = lifecycle.comparison_failure
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.started.wait(), 2)
        await asyncio.wait_for(lifecycle.comparison_started.wait(), 2)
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


@pytest.mark.parametrize("scope", ["control", "shared", "host", "imports"])
async def test_only_control_queue_starts_display_consumer(lifecycle, scope):
    """Each non-control scope polls without starting a display consumer."""
    lifecycle.settings.serves = [scope]
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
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


async def test_score_projection_waits_for_the_start_up_trace_refresh(lifecycle):
    """Each refreshed trace re-queues its family; draining only after the refresh
    projects each family once instead of once per refreshed trial. The projector
    starts at once, so it can queue every family before it waits."""
    lifecycle.settings.serves = ["control"]
    release = asyncio.Event()

    async def refresh(*_args, **_kwargs):
        """Hold the refresh until the test releases it."""
        await release.wait()
        return {}

    lifecycle.trace_refresh.side_effect = refresh
    running = asyncio.create_task(main.run())
    try:
        await asyncio.wait_for(lifecycle.entered.wait(), 2)
        await asyncio.sleep(0.05)
        lifecycle.score_consumer.assert_called_once()
        assert not lifecycle.score_started.is_set()
        release.set()
        await asyncio.wait_for(lifecycle.score_started.wait(), 2)
        lifecycle.signals[signal.SIGTERM]()
        await asyncio.wait_for(running, 2)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
