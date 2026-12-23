"""Startup bindings share Temporal queues and the deployment's existing recovery."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from temporalio import activity, workflow

from ge_core.config import TemporalSettings
from ge_worker import main
from ge_worker.activities import JobActivities
from ge_worker.registration import QueueRegistration, WorkerRegistration
from ge_worker.settings import WorkerSettings


@activity.defn
async def feature(value: int) -> int:
    """A registered activity with no external dependencies."""
    return value + 1


@workflow.defn
class FeatureWorkflow:
    """An additional workflow for queues with workflow slots."""

    @workflow.run
    async def run(self) -> int:
        """Return a constant for the test workflow."""
        return 42


@pytest.mark.parametrize(
    "scope", ["shared", "host", "control", "imports", "finish", "scores"]
)
async def test_registration_is_local_to_each_worker(monkeypatch, scope):
    """Two starts keep public activities and append one callable per selected queue."""
    worker = Mock()
    monkeypatch.setattr(main, "Worker", worker)
    settings = WorkerSettings()
    client = Mock()
    jobs = JobActivities(Mock(), client, TemporalSettings(), host_queue=None)
    extra = QueueRegistration(activities=(feature,), workflows=(FeatureWorkflow,))

    def build(*args):
        """Capture exactly what this scope would pass to Temporal."""
        if scope == "scores":
            main._score_worker(client, "q", settings, Mock(), *args)
        else:
            main._worker(client, scope, "q", jobs, settings, (), (), *args)
        return worker.call_args.kwargs

    public = build()
    assert feature not in public["activities"]
    assert FeatureWorkflow not in public.get("workflows", [])
    for _ in range(2):
        bound = build(extra)
        assert [main.activity_name(fn) for fn in bound["activities"]] == [
            *(main.activity_name(fn) for fn in public["activities"]),
            "feature",
        ]
        assert await bound["activities"][-1](41) == 42
        if scope == "finish":
            assert "workflows" not in bound
        else:
            assert bound["workflows"] == [*public["workflows"], FeatureWorkflow]
    assert feature not in build()["activities"]


async def test_recovery_preserves_order_counts_and_failure_isolation(monkeypatch):
    """One extension failure leaves the following recovery and final sweep runnable."""
    calls = []

    async def broken():
        """Fail after recording the first registered step."""
        calls.append("broken")
        raise RuntimeError("unavailable")

    async def recover():
        """Report two recovered rows."""
        calls.append("recover")
        return 2

    service = AsyncMock()
    activities = JobActivities(
        service,
        Mock(),
        TemporalSettings(),
        host_queue=None,
        recovery=(("first", broken), ("second", recover)),
    )
    monkeypatch.setattr(activities, "recover_local", AsyncMock(return_value=0))
    monkeypatch.setattr(activities, "reconcile_orphans", AsyncMock(return_value=0))
    for _, callback in activities._reconcile_steps():
        if isinstance(callback, AsyncMock):
            callback.return_value = None
    service.wake_gateway_sync_asks.side_effect = lambda: calls.append("gateway")
    service.prepare_human_reviews.side_effect = lambda: calls.append("reviews")
    assert await activities.reconcile_remote_lanes() == 2
    assert calls == ["gateway", "broken", "recover", "reviews"]


# The order a control worker reconciles today. A replacement keeps its neighbours.
IDENTITY_RECOVERY_BEFORE = "gateway_sync_asks"
IDENTITY_RECOVERY_AFTER = "local_recovery"
BUILT_IN_IDENTITY_RECOVERY = ("workos_deletions", "workos_revocations")


def _between(names: list[str], before: str, after: str) -> list[str]:
    """The names strictly between two neighbours, which must both be present."""
    return names[names.index(before) + 1 : names.index(after)]


def test_omitted_identity_keeps_today_recovery_order():
    """None keeps the built-in recovery between its neighbours."""
    recovery = [
        name
        for name, _ in JobActivities(
            Mock(), Mock(), TemporalSettings(), host_queue=None
        )._reconcile_steps()
    ]
    assert _between(recovery, IDENTITY_RECOVERY_BEFORE, IDENTITY_RECOVERY_AFTER) == (
        list(BUILT_IN_IDENTITY_RECOVERY)
    )


def test_identity_replacement_takes_the_built_in_slots():
    """A registration's identity callbacks stand where the built-ins do."""

    async def replacement():
        """Stand in for one built-in identity callback."""
        return 0

    service = Mock()
    service.sync_workos_identities = AsyncMock(return_value=0)
    replaced = JobActivities(
        service,
        Mock(),
        TemporalSettings(),
        host_queue=None,
        identity_recovery=(("replacement", replacement),),
    )
    names = [name for name, _ in replaced._reconcile_steps()]
    assert _between(names, IDENTITY_RECOVERY_BEFORE, IDENTITY_RECOVERY_AFTER) == [
        "replacement"
    ]
    for built_in in BUILT_IN_IDENTITY_RECOVERY:
        assert built_in not in names

    empty = JobActivities(
        service, Mock(), TemporalSettings(), host_queue=None, identity_recovery=()
    )
    empty_names = [name for name, _ in empty._reconcile_steps()]
    assert (
        _between(empty_names, IDENTITY_RECOVERY_BEFORE, IDENTITY_RECOVERY_AFTER) == []
    )
    for built_in in (*BUILT_IN_IDENTITY_RECOVERY, "replacement"):
        assert built_in not in empty_names


def test_omitted_usage_delivery_keeps_today_recovery_order():
    """None leaves remote_lanes bound to the unmodified service method."""
    service = Mock()
    steps = dict(
        JobActivities(
            service, Mock(), TemporalSettings(), host_queue=None
        )._reconcile_steps()
    )
    assert steps["remote_lanes"] is service.reconcile_remote_lanes


async def test_usage_delivery_replacement_skips_built_in_wake_and_isolates_steps(
    monkeypatch,
):
    """A tuple replaces the built-in Stripe wake and preserves step isolation."""
    from pydantic import SecretStr

    from ge_worker import stripe_usage
    from ge_worker.service import JobService

    built_in_wake = AsyncMock(return_value=1)
    monkeypatch.setattr(stripe_usage, "wake_due_stripe_usage", built_in_wake)
    service = JobService.__new__(JobService)
    service._sessionmaker = Mock()
    service._settings = WorkerSettings(
        reconcile_interval_seconds=0,
        stripe_meter_secret_key=SecretStr("meter-test-key"),
        stripe_meter_event_name="compute_charge_cents",
    )

    # Default (None) still runs the built-in wake inside reconcile_remote_lanes.
    await service.reconcile_remote_lanes()
    built_in_wake.assert_awaited_once_with(service._sessionmaker)
    built_in_wake.reset_mock()

    calls: list[str] = []

    async def broken_step() -> int:
        """Fail before the second replacement step runs."""
        calls.append("broken")
        raise RuntimeError("boom")

    async def replacement_wake() -> int:
        """Record the replacement wake and return its count."""
        calls.append("replacement")
        return 3

    replaced = JobActivities(
        service,
        Mock(),
        TemporalSettings(),
        host_queue=None,
        usage_delivery_recovery=(
            ("broken_wake", broken_step),
            ("stripe_usage_wake", replacement_wake),
        ),
    )
    monkeypatch.setattr(replaced, "recover_local", AsyncMock(return_value=0))
    monkeypatch.setattr(replaced, "reconcile_orphans", AsyncMock(return_value=0))
    for attr in (
        "wake_gateway_sync_asks",
        "reconcile_workos_deletions",
        "reconcile_workos_revocations",
        "recover_image_build_progress",
        "reconcile_campaigns_residual",
        "close_usage_attempts",
        "wake_run_end_events",
        "maintain_activity_counts",
        "relaunch_review_runners",
        "prepare_human_reviews",
    ):
        setattr(service, attr, AsyncMock(return_value=None))

    names = [name for name, _ in replaced._reconcile_steps()]
    assert _between(names, "activity_counts", "remote_lanes") == [
        "broken_wake",
        "stripe_usage_wake",
    ]
    assert await replaced.reconcile_remote_lanes() == 3
    assert calls == ["broken", "replacement"]
    built_in_wake.assert_not_awaited()

    empty = JobActivities(
        service,
        Mock(),
        TemporalSettings(),
        host_queue=None,
        usage_delivery_recovery=(),
    )
    monkeypatch.setattr(empty, "recover_local", AsyncMock(return_value=0))
    monkeypatch.setattr(empty, "reconcile_orphans", AsyncMock(return_value=0))
    assert (
        _between(
            [name for name, _ in empty._reconcile_steps()],
            "activity_counts",
            "remote_lanes",
        )
        == []
    )
    assert await empty.reconcile_remote_lanes() == 0
    built_in_wake.assert_not_awaited()


def test_entrypoint_forwards_factory_under_watchdog(monkeypatch):
    """The original application can register its factory through main and run."""

    @asynccontextmanager
    async def bind(context):
        """An application with no extra activities."""
        yield WorkerRegistration()

    serve = AsyncMock()
    watchdog = Mock()
    monkeypatch.setattr(main, "LoopWatchdog", Mock(return_value=watchdog))
    monkeypatch.setattr(main, "serve", serve)
    monkeypatch.setattr(main, "start_cpu_line", Mock())
    monkeypatch.setattr(main, "configure_process_logging", Mock())
    main.main(factory=bind)
    assert serve.await_args is not None
    assert serve.await_args.kwargs["factory"] is bind
    watchdog.start.assert_called_once()
    watchdog.stop.assert_called_once()


async def test_worker_admission_reaches_child_tasks_and_unwinds(monkeypatch):
    """A launch from a child task uses the policy of its worker until shutdown."""
    import asyncio
    from uuid import UUID

    from ge_api.services.launch_admission import admit_launch

    session = AsyncMock()
    payer = UUID(int=8)
    policy = AsyncMock(return_value=payer)

    async def serve_scores(*args):
        """Launch from a task started while serving this scope."""
        await asyncio.create_task(
            admit_launch(session, user_id="ann", organization_id=payer)
        )

    monkeypatch.setattr(main, "served_queues", lambda *args: {"scores": "scores"})
    monkeypatch.setattr(main, "serve_scores", serve_scores)
    await main.serve(WorkerSettings(), launch_admission=policy)
    policy.assert_awaited_once_with(session, user_id="ann", organization_id=payer)
    assert await admit_launch(session, user_id=None) is None
    policy.assert_awaited_once()


async def test_worker_accounting_reaches_child_tasks_and_unwinds(monkeypatch):
    """A child task uses the worker's accounting policy and then the default."""
    import asyncio
    from datetime import date
    from decimal import Decimal
    from uuid import UUID

    from ge_api.services.compute_accounting import Markup
    from ge_api.services.compute_usage import current_markup
    from ge_core.metering.payer import AttemptOutcome, Payer

    class _Policy:
        """Minimal accounting policy for one worker scope."""

        def __init__(self) -> None:
            """Set the fixed markup returned to the child task."""
            self.markup = Markup(UUID(int=9), Decimal("1.5"), date(2026, 12, 18))
            self.lookup = AsyncMock(return_value=self.markup)

        async def launch_rates(self, session, shape, started_at):
            """Return fixed rates; unused here."""
            return Decimal(100), Decimal(150)

        async def current_markup(self, session, today):
            """Return the fixed markup through the counted stub."""
            return await self.lookup(session, today)

        def payer_for(self, outcome: AttemptOutcome, failure_reason: str | None = None):
            """Return the fixed payer decision."""
            from ge_api.services.compute_accounting import PayerDecision

            return PayerDecision(Payer.USER, "worker-test")

        async def record_close_accounting(self, *args, **kwargs) -> None:
            """Record nothing for the binding test."""

    session = AsyncMock()
    policy = _Policy()

    async def serve_scores(*args):
        """Read the markup from a task started while serving this scope."""
        found = await asyncio.create_task(current_markup(session, date(2026, 12, 18)))
        assert found is policy.markup

    monkeypatch.setattr(main, "served_queues", lambda *args: {"scores": "scores"})
    monkeypatch.setattr(main, "serve_scores", serve_scores)
    await main.serve(WorkerSettings(), compute_accounting=policy)
    policy.lookup.assert_awaited_once_with(session, date(2026, 12, 18))
    default_session = AsyncMock()
    default_session.scalar.return_value = None
    assert await current_markup(default_session, date(2026, 12, 18)) is None


async def test_worker_passes_vm_transfer_evidence_to_child_tasks(monkeypatch):
    """Preserve the original VM leg, payer and timestamp through the worker scope."""
    import asyncio
    from datetime import UTC, datetime
    from uuid import UUID

    from ge_api.services.transfer_metering import (
        RecordedTransfer,
        TransferMeta,
        record_transfer_event,
    )
    from ge_core.metering.payer import Payer

    when = datetime(2026, 12, 8, 8, tzinfo=UTC)
    meta = TransferMeta(
        "ann",
        str(UUID(int=7)),
        "vm_transfer",
        "attempt",
        "a1",
        transfer_kind="unknown_route",
        region=None,
        payer=Payer.PLATFORM,
        event_key="a1:cas",
    )
    session = AsyncMock()
    writer = AsyncMock(return_value=RecordedTransfer(UUID(int=8), None, None))

    async def serve_scores(*args):
        """Preserve the unknown route and original event time."""
        await asyncio.create_task(
            record_transfer_event(session, meta, 512, occurred_at=when)
        )

    monkeypatch.setattr(main, "served_queues", lambda *args: {"scores": "scores"})
    monkeypatch.setattr(main, "serve_scores", serve_scores)
    await main.serve(WorkerSettings(), transfer_accounting=writer)
    writer.assert_awaited_once_with(session, meta, 512, occurred_at=when)
    session.scalar.assert_not_awaited()
    session.scalar.return_value = UUID(int=9)
    recorded = await record_transfer_event(session, meta, 512, occurred_at=when)
    assert recorded.event_id == UUID(int=9)
    assert recorded.cost_micros is None and recorded.charge_micros is None
    writer.assert_awaited_once()


def test_worker_registration_defaults_compute_usage_stored_to_none():
    """Omitting compute_usage_stored leaves it None so the built-in consumer runs."""
    assert WorkerRegistration().compute_usage_stored is None
