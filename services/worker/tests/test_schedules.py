"""The reconcile start, the retired Schedules and the orphan reconciler, against a real
local server."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from temporalio import workflow
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    WorkflowExecutionStatus,
)
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from ge_api.db.tables import JobSubmission
from ge_api.services.review_runners import runner_settings
from ge_api.settings import ApiSettings
from ge_core.config import GcpBatchSettings, IdentitySettings, TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities, job_workflow_id
from ge_worker.schedules import (
    Kind,
    Sweep,
    ensure_reconcile,
    housekeeping,
    identity_sync_every,
    reconcile_input,
)
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.housekeeping import HousekeepingInput

#: The host queue a test worker resolved at startup.
HOST_QUEUE = "ge-runs-local-test"
PROD = "prod"
DISPATCHER = "job-dispatcher.prod"
#: `cursor.com/install` on 2026-11-17 embeds one lab version and sends no Last-Modified.
CURSOR_INSTALL_SCRIPT = (
    'DOWNLOAD_URL="https://downloads.cursor.com/lab/2026.11.13-eacade1/'
    '${OS}/${ARCH}/agent-cli-package.tar.gz"\n'
)


def test_housekeeping_does_not_schedule_subscription_refresh() -> None:
    """A sign-in is refreshed on use, never by a recurring row."""
    assert "credential-refresh" not in {
        row.schedule_id for row in housekeeping(WorkerSettings())
    }


@pytest.fixture
async def temporal() -> AsyncIterator[WorkflowEnvironment]:
    binary = shutil.which("temporal")
    if binary is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    env = await WorkflowEnvironment.start_local(
        dev_server_existing_path=binary, ui=False
    )
    try:
        yield env
    finally:
        await env.shutdown()


async def _schedule_ids(client: Client) -> set[str]:
    return {entry.id async for entry in await client.list_schedules()}


async def _exists(client: Client, sid: str) -> bool:
    """`describe` is strongly consistent where listing lags a fresh write."""
    try:
        await client.get_schedule_handle(sid).describe()
    except RPCError:
        return False
    return True


def _legacy_schedule(
    sweep: Sweep, task_queue: str, deployment: str, action: str = "HousekeepingWorkflow"
) -> Schedule:
    """The per-row Schedule built at c7fc30cee (`schedules.py:88-101`): a
    `HousekeepingWorkflow` on the sweep's own interval."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            action,
            HousekeepingInput(method=sweep.method, heartbeat_seconds=120.0),
            id=f"housekeeping-{sweep.schedule_id}.{deployment}",
            task_queue=task_queue,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=sweep.every)]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def _make_legacy(client: Client, rows, deployment: str, *, bare: bool = False):
    """Create a per-row Schedule for each of *rows* and wait until listing sees them,
    since cleanup can only remove what it can see."""
    ids = []
    for sweep in rows:
        sid = sweep.schedule_id if bare else f"{sweep.schedule_id}.{deployment}"
        await client.create_schedule(
            sid, _legacy_schedule(sweep, "ge-runs-control", deployment)
        )
        ids.append(sid)
    for _ in range(100):
        if set(ids) <= await _schedule_ids(client):
            break
        await asyncio.sleep(0.1)
    return ids


async def _configs(client: Client, wid: str) -> list[dict]:
    """The registry each start and `configure` signal handed workflow *wid*, oldest
    first."""
    history = await client.get_workflow_handle(wid).fetch_history()
    configs = []
    for event in history.events:
        if event.HasField("workflow_execution_started_event_attributes"):
            payloads = event.workflow_execution_started_event_attributes.input.payloads
        elif event.HasField("workflow_execution_signaled_event_attributes"):
            payloads = event.workflow_execution_signaled_event_attributes.input.payloads
        else:
            continue
        configs.append(json.loads(payloads[0].data))
    return configs


async def test_startup_deletes_the_per_row_schedules_and_runs_one_reconcile_loop(
    temporal,
) -> None:
    """Sixteen per-row Schedules became one workflow: startup deletes the old ones, and
    a second startup joins the running loop instead of starting another."""
    settings = WorkerSettings(reconcile_interval_seconds=300)
    legacy = await _make_legacy(temporal.client, housekeeping(settings), PROD)
    await ensure_reconcile(
        temporal.client,
        "ge-runs-control",
        settings,
        deployment=PROD,
        dispatcher_id=DISPATCHER,
    )
    first = await temporal.client.get_workflow_handle("reconcile.prod").describe()
    await ensure_reconcile(
        temporal.client,
        "ge-runs-control",
        settings,
        deployment=PROD,
        dispatcher_id=DISPATCHER,
    )
    second = await temporal.client.get_workflow_handle("reconcile.prod").describe()

    for sid in legacy:
        assert not await _exists(temporal.client, sid), sid
    assert not await _exists(temporal.client, "reconcile.prod")
    assert first.run_id == second.run_id
    assert second.status == WorkflowExecutionStatus.RUNNING
    assert second.workflow_type == "ReconcileWorkflow"
    started = (await _configs(temporal.client, "reconcile.prod"))[0]
    assert started["tick_seconds"] == 30 and started["dispatcher_id"] == DISPATCHER


async def test_the_tick_schedule_of_the_previous_design_is_deleted_too(
    temporal,
) -> None:
    """A stack that ran the Schedule-started tick has no second timer after startup."""
    sweep = Sweep(
        "tick", timedelta(seconds=10), "sweep_batch_status", Kind.OWN_EVENT, "A tick."
    )
    tick = _legacy_schedule(sweep, "ge-runs-control", PROD, "ReconcileWorkflow")
    await temporal.client.create_schedule("reconcile.prod", tick)
    for _ in range(100):
        if "reconcile.prod" in await _schedule_ids(temporal.client):
            break
        await asyncio.sleep(0.1)

    await ensure_reconcile(
        temporal.client,
        "ge-runs-control",
        WorkerSettings(),
        deployment=PROD,
        dispatcher_id=DISPATCHER,
    )

    assert not await _exists(temporal.client, "reconcile.prod")


async def test_a_schedule_another_startup_already_deleted_is_not_an_error(
    temporal, monkeypatch
) -> None:
    """Listing lags a delete, so a startup can list a Schedule a sibling removed."""
    settings = WorkerSettings()
    [sid] = await _make_legacy(temporal.client, housekeeping(settings)[:1], PROD)
    stale = [e async for e in await temporal.client.list_schedules() if e.id == sid]
    await temporal.client.get_schedule_handle(sid).delete()

    async def lagging_listing(*_args, **_kwargs):
        """The listing as it reads just after the delete: the removed Schedule too."""

        async def entries():
            for entry in stale:
                yield entry

        return entries()

    monkeypatch.setattr(temporal.client, "list_schedules", lagging_listing)
    await ensure_reconcile(
        temporal.client,
        "ge-runs-control",
        settings,
        deployment=PROD,
        dispatcher_id=DISPATCHER,
    )

    described = await temporal.client.get_workflow_handle("reconcile.prod").describe()
    assert described.status == WorkflowExecutionStatus.RUNNING


async def test_poll_interval_does_not_change_the_reconcile_tick(
    temporal,
) -> None:
    """The poll backoff setting no longer sets a second deployment-wide timer."""
    for seconds in (10, 20):
        await ensure_reconcile(
            temporal.client,
            "ge-runs-control",
            WorkerSettings(poll_interval_seconds=seconds),
            deployment=PROD,
            dispatcher_id=DISPATCHER,
        )

    configs = await _configs(temporal.client, "reconcile.prod")
    assert [c["tick_seconds"] for c in configs] == [30, 30, 30]
    handle = temporal.client.get_workflow_handle("reconcile.prod")
    assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING


def test_a_disabled_estate_scan_keeps_single_reconcile_scheduled() -> None:
    """Zero disables provider scans inside the single reconcile, which stays scheduled
    every five minutes for local workflow recovery."""
    on = reconcile_input(
        housekeeping(WorkerSettings(reconcile_interval_seconds=300)), PROD, 120.0
    )
    off = reconcile_input(
        housekeeping(WorkerSettings(reconcile_interval_seconds=0)), PROD, 120.0
    )

    assert "recover_local" not in {row.method for row in on.rows}
    assert "reconcile_remote_lanes" in {row.method for row in on.rows}
    off_rows = {row.method: row for row in off.rows}
    assert "recover_local" not in off_rows
    assert timedelta(
        seconds=off_rows["reconcile_remote_lanes"].every_ticks * off.tick_seconds
    ) == timedelta(minutes=5)


async def test_legacy_cli_listing_schedule_is_removed(temporal) -> None:
    """The retired 30-second CLI listing Schedule is deleted by the same cleanup."""
    legacy = Sweep(
        "cli-model-listing",
        timedelta(seconds=30),
        "list_cli_models",
        Kind.OWN_EVENT,
        "A retired listing row.",
    )
    await _make_legacy(temporal.client, [legacy], PROD)

    await ensure_reconcile(
        temporal.client,
        "control",
        WorkerSettings(),
        deployment=PROD,
        dispatcher_id=DISPATCHER,
    )

    assert not await _exists(temporal.client, "cli-model-listing.prod")
    assert all(
        row.method != "list_cli_models" for row in housekeeping(WorkerSettings())
    )


async def _status(client: Client, workflow_id: str) -> WorkflowExecutionStatus | None:
    """A workflow's status by `describe`, which does not lag as listing does."""
    return (await client.get_workflow_handle(workflow_id).describe()).status


async def test_startup_ends_the_open_runs_of_a_retired_workflow_type(temporal) -> None:
    """A follow left open across the release that retired its type is terminated on
    this deployment's queue; another queue's, and a live type's, keep running."""
    client = temporal.client
    started = {
        "analyze-follow-benchmark-1": ("AnalyzeBoardFollowWorkflow", "control"),
        "analyze-follow-benchmark-2": ("AnalyzeBoardFollowWorkflow", "other-control"),
        "catalog-search": ("CatalogSearchIndexWorkflow", "control"),
    }
    for workflow_id, (kind, queue) in started.items():
        await client.start_workflow(kind, {}, id=workflow_id, task_queue=queue)
    for _ in range(100):
        listed = {run.id async for run in client.list_workflows("")}
        if set(started) <= listed:
            break
        await asyncio.sleep(0.1)

    await ensure_reconcile(
        client, "control", WorkerSettings(), deployment=PROD, dispatcher_id=DISPATCHER
    )

    statuses = {
        workflow_id: await _status(client, workflow_id) for workflow_id in started
    }
    assert statuses == {
        "analyze-follow-benchmark-1": WorkflowExecutionStatus.TERMINATED,
        "analyze-follow-benchmark-2": WorkflowExecutionStatus.RUNNING,
        "catalog-search": WorkflowExecutionStatus.RUNNING,
    }


async def test_two_deployments_on_one_server_keep_their_own_reconcile(temporal) -> None:
    """Ten developers' stacks on one namespace each run their own reconcile; one
    stack's startup never deletes another's, and pre-deployment ones go."""
    settings = WorkerSettings(reconcile_interval_seconds=300)
    # A Schedule from before deployments existed fires at a queue nobody polls.
    bare = [
        Sweep(
            "credential-refresh",
            timedelta(minutes=5),
            "refresh_credentials",
            Kind.KNOWN_TIME,
            "A token's known expiry.",
        )
    ]
    await _make_legacy(temporal.client, bare, PROD, bare=True)
    await ensure_reconcile(
        temporal.client,
        "ge-runs-control.prod",
        settings,
        deployment=PROD,
        dispatcher_id=DISPATCHER,
    )
    await ensure_reconcile(
        temporal.client,
        "ge-runs-control.local-djb",
        settings,
        deployment="local-djb",
        dispatcher_id=DISPATCHER,
    )

    assert not await _exists(temporal.client, "credential-refresh")
    for name in ("reconcile.prod", "reconcile.local-djb"):
        handle = temporal.client.get_workflow_handle(name)
        assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING
    described = await temporal.client.get_workflow_handle(
        "reconcile.local-djb"
    ).describe()
    assert described.task_queue == "ge-runs-control.local-djb"


@workflow.defn(name="JobWorkflow")
class _Parked:
    @workflow.run
    async def run(self, _request: dict) -> None:
        await workflow.wait_condition(lambda: False)


async def test_orphan_reconcile_releases_only_rows_whose_workflow_is_gone(
    temporal, session, users
) -> None:
    from test_durability import FakeRunner, make_service

    from ge_worker.testing import run_id_for

    service = make_service(session, FakeRunner(), WorkerSettings())
    orphan = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.RUNNING,
        external_ref="4242",
        harbor_job_config={},
    )
    live = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.RUNNING,
        external_ref="4243",
        harbor_job_config={},
    )
    orphan.workflow_run_id = run_id_for(orphan.job_id)
    live.workflow_run_id = run_id_for(live.job_id)
    session.add_all([orphan, live])
    await session.commit()
    # Unsandboxed: this module imports the API, which a sandbox refuses to load.
    async with Worker(
        temporal.client,
        task_queue="orphan-test",
        workflows=[_Parked],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        await temporal.client.start_workflow(
            "JobWorkflow",
            {},
            id=job_workflow_id(live.job_id),
            task_queue="orphan-test",
        )
        activities = JobActivities(
            service, temporal.client, TemporalSettings(), host_queue=HOST_QUEUE
        )

        released = await activities.reconcile_orphans()

    await session.refresh(orphan)
    await session.refresh(live)
    assert released == 1
    assert orphan.workflow_run_id is None
    assert live.workflow_run_id == run_id_for(live.job_id)


def test_a_retry_skipped_under_its_groups_lock_is_left_to_no_sweep() -> None:
    """Siblings of one run group finish together; a `finish` that finds its group held
    fails and runs again, so no housekeeping row decides those sources."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert "automatic-retry-sweep" not in rows


def test_a_sub_second_poll_interval_does_not_add_a_batch_status_schedule() -> None:
    """Batch state waits for events or the deployment reconcile, not a poll timer."""
    settings = WorkerSettings(poll_interval_seconds=0.1)
    rows = {row.schedule_id: row for row in housekeeping(settings)}
    assert "batch-status-sweep" not in rows


def test_the_secret_gc_is_scheduled_weekly_unless_disabled() -> None:
    """Nothing scheduled `collect_orphaned_secrets`, so unreferenced vault material
    only ever grew; one weekly row runs it, and 0 removes the row."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert rows["secret-gc"].every == timedelta(days=7)
    assert rows["secret-gc"].method == "collect_orphaned_secrets"
    disabled = housekeeping(WorkerSettings(secret_gc_interval_seconds=0))
    assert "secret-gc" not in {row.schedule_id for row in disabled}


def test_the_remote_lane_reconcile_runs_at_the_reconcile_interval() -> None:
    """The reconcile holds the only Batch look, so its row keeps the configured period:
    a faster one brings back per-row reads, a slower one delays status events."""
    rows = {
        row.schedule_id: row
        for row in housekeeping(WorkerSettings(reconcile_interval_seconds=420))
    }

    assert rows["remote-lane-reconcile"].every == timedelta(seconds=420)
    assert rows["remote-lane-reconcile"].method == "reconcile_remote_lanes"


async def test_the_secret_gc_sweep_deletes_an_orphan_and_keeps_live_material(
    session, users, tmp_path
) -> None:
    """Run through the housekeeping activity as its Schedule runs it."""
    from dataclasses import replace

    from test_durability import FakeRunner, make_service

    from ge_api.db.tables import JobGatewayRoute
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.config import GcpBatchSettings, Settings
    from ge_core.ports.secrets import SecretNotFound

    store = LocalFileSecretStore(tmp_path / "vault")
    # OQ4: the retired worker key's vault copy is an orphan, even under a stale ref.
    worker_ref = await store.put("worker-service-account-key-material")
    service = make_service(session, FakeRunner(), WorkerSettings(), secrets=store)
    service._services = replace(
        service._services,
        settings=Settings(gcpbatch=GcpBatchSettings(worker_credential_ref=worker_ref)),
    )
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.RUNNING,
        submitted_by=users["contributor"],
        harbor_job_config={},
    )
    # A route's deterministic ref (`LiteLlmRouteLifecycle._secret_ref_for`).
    route_ref = store.reference_for(f"gateway:https://gateway.test:{job.job_id}")
    await store.put_at(route_ref, "sk-funded-gateway-key")
    job.gateway_route = JobGatewayRoute(
        gateway_id="https://gateway.test",
        key_alias=f"ge-job-{job.job_id}",
        model="openrouter/openai/gpt-4.1",
        secret_ref=route_ref,
    )
    session.add(job)
    await session.flush()
    context = await record_job_log_redaction_context(
        session, store, job.job_id, ["sk-injected-key-0123456789abcdef"]
    )
    await session.commit()
    # What a capture whose transaction rolled back leaves (job_log_redaction.py).
    orphan = await store.put('["sk-rolled-back-capture-0123456789"]')

    activities = JobActivities(
        service,
        object(),
        TemporalSettings(),
        host_queue=HOST_QUEUE,  # type: ignore[arg-type]
    )
    await activities.housekeeping("collect_orphaned_secrets")

    for swept in (orphan, worker_ref):
        with pytest.raises(SecretNotFound):
            await store.get(swept)
    assert await store.get(route_ref) == "sk-funded-gateway-key"
    assert await store.get(context.secret_ref) == '["sk-injected-key-0123456789abcdef"]'


def _timed_activities(sweep: AsyncMock) -> JobActivities:
    """Activities over a service whose one sweep, `demo`, is *sweep*."""
    return JobActivities(
        SimpleNamespace(demo=sweep),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        TemporalSettings(),
        host_queue=HOST_QUEUE,
    )


def _run_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The one-line records `housekeeping` wrote, as their messages."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("housekeeping row=")
    ]


# Review: "keep this file under 1,000 lines" was shown invalid: no repo rule limits a
# file's length (test_jobs_api.py runs 11,841 lines), and the logging tests use this
# file's own helpers.
async def test_a_housekeeping_run_logs_its_row_its_duration_and_what_it_returned(
    caplog,
) -> None:
    """One INFO line per run, so what a row costs can be read from the log."""

    async def slow() -> int:
        """A sweep that takes 50 ms and finds seven."""
        await asyncio.sleep(0.05)
        return 7

    with caplog.at_level(logging.INFO, logger="ge_worker.activities"):
        await _timed_activities(AsyncMock(side_effect=slow)).housekeeping("demo")

    (line,) = _run_lines(caplog)
    found = re.fullmatch(r"housekeeping row=demo ms=(\d+) result=7", line)
    assert found is not None and int(found[1]) >= 40
    assert {r.levelno for r in caplog.records if r.getMessage() == line} == {
        logging.INFO
    }


async def test_a_raising_housekeeping_run_still_logs_its_line_and_still_raises(
    caplog,
) -> None:
    """The failed run is timed too, and the error still reaches the workflow."""
    sweep = AsyncMock(side_effect=RuntimeError("database gone"))

    with (
        caplog.at_level(logging.INFO, logger="ge_worker.activities"),
        pytest.raises(ApplicationError) as raised,
    ):
        await _timed_activities(sweep).housekeeping("demo")

    assert raised.value.type == "RuntimeError"
    (line,) = _run_lines(caplog)
    assert re.fullmatch(r"housekeeping row=demo ms=\d+ result=error:RuntimeError", line)


#: The rows that are a clock over this system's own event: a message its own write
#: should have delivered; removing a row shortens this list and none is added.
#: Review: "a hand-kept copy of the registry" was shown invalid: an own-event row added
#: to the registry fails the test below until someone lists it here on purpose.
OWN_EVENT_ROWS = frozenset(
    {
        "remote-lane-reconcile",
        "usage-close",
    }
)


def _every_row() -> tuple[Sweep, ...]:
    """The registry with every conditional row on, as the fullest deployment has it."""
    settings = WorkerSettings(
        reconcile_interval_seconds=300,
        plugin_trigger_project="proj-1",
        usage_close_enabled=True,
    )
    return housekeeping(
        settings, identity_sync=timedelta(minutes=5), review_runners=True
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": Kind(0), "reason": "an empty kind"},
        {"reason": "no kind at all"},
        {"kind": Kind.OWN_EVENT},
        {"kind": Kind.OWN_EVENT, "reason": "   "},
    ],
    ids=["empty kind", "no kind", "no reason", "blank reason"],
)
def test_a_row_with_no_kind_or_no_reason_cannot_be_built(fields) -> None:
    """The next row added names what it waits for, or the registry will not load."""
    with pytest.raises((TypeError, ValueError)):
        Sweep("new-row", timedelta(minutes=5), "sweep_new_row", **fields)


def test_every_row_in_every_deployment_names_its_kind_and_reason() -> None:
    """All of them, conditional rows included, so no deployment's registry holds a row
    this check never saw."""
    rows = _every_row()

    assert len({row.schedule_id for row in rows}) == len(rows)
    for row in rows:
        assert row.kind and row.reason.strip(), row.schedule_id
    assert {"remote-lane-reconcile", "plugin-trigger-renew", "secret-gc"} <= {
        row.schedule_id for row in rows
    }
    assert {"usage-close", "workos-identity", "harness-release-sync"} <= {
        row.schedule_id for row in rows
    }
    assert "review-runner-relaunch" in {row.schedule_id for row in rows}


def test_the_rows_that_are_a_clock_over_our_own_event_are_the_listed_ones() -> None:
    """Adding a row that re-sends a message this system lost fails here, and removing
    one shortens the list in the same PR."""
    own = {row.schedule_id for row in _every_row() if Kind.OWN_EVENT in row.kind}

    assert own == OWN_EVENT_ROWS, (
        "A housekeeping row of kind OWN_EVENT was added or removed. Our own write "
        "sends a message for every event, so a clock over it needs a decision: see "
        "okf/architectures/temporal-orchestration.md, the paragraph on row kinds."
    )


def test_retired_review_image_build_and_gateway_sync_rows_are_gone() -> None:
    """`human-review-repair`, `image-build-progress`, and `gateway-sync-asks` fold
    into `remote-lane-reconcile` while their `JobService` methods stay callable."""
    rows = {row.schedule_id: row for row in _every_row()}

    assert rows.keys().isdisjoint(
        {"human-review-repair", "image-build-progress", "gateway-sync-asks"}
    )
    for method in (
        "prepare_human_reviews",
        "recover_image_build_progress",
        "wake_gateway_sync_asks",
    ):
        assert inspect.iscoroutinefunction(getattr(JobService, method))


def test_local_recovery_is_folded_into_remote_lane_reconcile() -> None:
    """`local-recovery` folds into the single `remote-lane-reconcile` row."""
    rows = {
        row.schedule_id: row
        for row in housekeeping(WorkerSettings(reconcile_interval_seconds=420))
    }
    assert "local-recovery" not in rows
    remote = rows["remote-lane-reconcile"]

    assert (remote.method, remote.every) == (
        "reconcile_remote_lanes",
        timedelta(seconds=420),
    )
    assert remote.kind == Kind.OWN_EVENT | Kind.OUTSIDE_SYSTEM
    assert "delete wakes" in remote.reason and "end event" in remote.reason


def test_live_events_note_matches_the_reconcile_registry_and_revocation_paths() -> None:
    """The architecture note distinguishes own events from cross-deployment repair."""
    from pathlib import Path

    unconditional = housekeeping(
        WorkerSettings(
            secret_gc_interval_seconds=0,
            usage_close_enabled=False,
            harness_release_sync_interval_seconds=0,
            reconcile_interval_seconds=0,
        )
    )
    gated = len(_every_row()) - len(unconditional)
    note = (
        Path(__file__).resolve().parents[3] / "okf" / "architectures" / "live-events.md"
    ).read_text()
    note = " ".join(note.split())

    assert len(unconditional) == 2 and gated == 6
    assert "relay-lapses" not in {row.schedule_id for row in _every_row()}
    assert "campaign-reconcile" not in {row.schedule_id for row in _every_row()}
    assert "two unconditional rows and six settings-gated rows" in note
    assert "a settings revoke canceled queued plugin rows" in note
    assert "now it asks after commit even with no chat mark" in note
    assert (
        "probe rejection marked only local chats and asked for a pass only when one"
        in note
    )
    assert (
        "now it cancels queued plugin rows and asks after its independent commit"
        in note
    )
    assert (
        "It commits the revocation and the chat marks first, then marks and cancels, "
        "in a second transaction that cannot undo them, the queued runs no other "
        "transaction holds"
    ) in note
    assert "Neither cancel is limited to the writer's deployment" in note
    assert "that deployment's next dispatcher pass (nudged every 30 s) wakes it" in note
    assert (
        "now `remote-lane-reconcile` runs local recovery (marking and waking its own "
        "revoked plugin runs and Task QA chats) as an isolated step before live "
        "remote-lane scans"
    ) in note


def test_the_harness_release_catalog_is_synced_hourly_unless_disabled() -> None:
    """Nothing ran `sync_harness_releases`, so launches ran unpinned on an image's
    stale baked CLI (codex 0.153.4 refused gpt-6.1-sol); one hourly row keeps it."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert rows["harness-release-sync"].every == timedelta(hours=1)
    assert rows["harness-release-sync"].method == "sync_harness_releases"
    disabled = housekeeping(WorkerSettings(harness_release_sync_interval_seconds=0))
    assert "harness-release-sync" not in {row.schedule_id for row in disabled}


def test_no_row_polls_a_public_provider_list() -> None:
    """The stored public lists are written by the start pass and the admin Refresh, so
    no schedule row names `sync_platform_catalogs`."""
    assert "sync_platform_catalogs" not in {row.method for row in _every_row()}


async def test_the_harness_release_sweep_catalogs_the_newest_codex(
    session, isolated_engine, monkeypatch
) -> None:
    """Run through the housekeeping activity as its Schedule runs it, over the
    trimmed real npm packuments the API sync tests use."""
    import json
    from pathlib import Path

    import httpx
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_durability import FakeRunner, make_service

    from ge_api.services.harness_releases import newest_release

    fixtures = (
        Path(__file__).resolve().parents[3]
        / "packages"
        / "ge-core"
        / "tests"
        / "fixtures"
        / "npm"
    )
    packuments = {
        "https://registry.npmjs.org/@openai/codex": "codex-packument.json",
        "https://registry.npmjs.org/@google/gemini-cli": "gemini-cli-packument.json",
        "https://registry.npmjs.org/@anthropic-ai/claude-code": (
            "claude-code-packument.json"
        ),
    }

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "x.ai":
            # grok's stable pointer as x.ai returned it on 2026-10-19.
            return httpx.Response(
                200,
                text="1.0.62",
                headers={"last-modified": "Fri, 16 Oct 2026 19:18:08 GMT"},
            )
        if request.url.host == "api.github.com":
            # agy's releases as GitHub returned them on 2026-10-01, one page.
            recorded = fixtures.parent / "cli_listing" / "agy-github-releases.json"
            first = request.url.params.get("page") == "1"
            return httpx.Response(
                200, json=json.loads(recorded.read_text()) if first else []
            )
        if request.url.host == "cursor.com":
            return httpx.Response(200, text=CURSOR_INSTALL_SCRIPT)
        body = json.loads((fixtures / packuments[str(request.url)]).read_text())
        return httpx.Response(200, json=body)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    service = make_service(session, FakeRunner(), WorkerSettings())
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    service._sessionmaker = sessions
    activities = JobActivities(
        service,
        object(),
        TemporalSettings(),
        host_queue=HOST_QUEUE,  # type: ignore[arg-type]
    )

    await activities.housekeeping("sync_harness_releases")

    async with sessions() as read:
        newest = await newest_release(read, "codex")
    assert newest is not None
    assert newest.version == "0.156.1"


async def test_a_failed_harness_sync_fails_the_sweep_after_the_rest_commit(
    session, isolated_engine, monkeypatch
) -> None:
    """A green activity over an unreachable npm would hide the stale catalog the
    Schedule exists to prevent; the harnesses that did sync still commit."""
    import json
    from pathlib import Path

    import httpx
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from temporalio.exceptions import ApplicationError
    from test_durability import FakeRunner, make_service

    from ge_api.services.harness_releases import newest_release

    fixtures = (
        Path(__file__).resolve().parents[3]
        / "packages"
        / "ge-core"
        / "tests"
        / "fixtures"
        / "npm"
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/@openai/codex"):
            return httpx.Response(503)
        if request.url.host == "x.ai":
            # grok's stable pointer as x.ai returned it on 2026-10-19.
            return httpx.Response(
                200,
                text="1.0.62",
                headers={"last-modified": "Fri, 16 Oct 2026 19:18:08 GMT"},
            )
        if request.url.host == "api.github.com":
            # agy's releases as GitHub returned them on 2026-10-01, one page.
            recorded = fixtures.parent / "cli_listing" / "agy-github-releases.json"
            first = request.url.params.get("page") == "1"
            return httpx.Response(
                200, json=json.loads(recorded.read_text()) if first else []
            )
        if request.url.host == "cursor.com":
            return httpx.Response(200, text=CURSOR_INSTALL_SCRIPT)
        name = str(request.url).rsplit("/", 1)[-1]
        body = json.loads((fixtures / f"{name}-packument.json").read_text())
        return httpx.Response(200, json=body)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    service = make_service(session, FakeRunner(), WorkerSettings())
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    service._sessionmaker = sessions
    activities = JobActivities(
        service,
        object(),
        TemporalSettings(),
        host_queue=HOST_QUEUE,  # type: ignore[arg-type]
    )

    with pytest.raises(ApplicationError, match="codex"):
        await activities.housekeeping("sync_harness_releases")

    async with sessions() as read:
        assert await newest_release(read, "codex") is None
        assert await newest_release(read, "gemini-cli") is not None


def test_the_identity_sync_is_a_row_at_the_one_interval_while_workos_is_set() -> None:
    """The five-minute shell loop is one row, paced by the API's own setting."""
    api = ApiSettings(
        workos_api_key="sk_test_synthetic", identity_sync_interval_seconds=600
    )
    identity = IdentitySettings(workos_client_id="client_01TEST")

    every = identity_sync_every(api, identity)
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings(), every)}

    assert every == timedelta(seconds=600)
    assert rows["workos-identity"].every == timedelta(seconds=600)
    assert rows["workos-identity"].method == "sync_workos_identities"
    unset = [
        identity_sync_every(ApiSettings(workos_api_key=None), identity),
        identity_sync_every(ApiSettings(workos_api_key=""), identity),
        identity_sync_every(api, IdentitySettings()),
    ]
    assert unset == [None, None, None]
    off = {row.schedule_id for row in housekeeping(WorkerSettings(), None)}
    assert "workos-identity" not in off


@pytest.mark.parametrize(
    "unset",
    [
        None,
        "review_runners_app_id",
        "review_runners_private_key",
        "review_runners_webhook_secret",
        "review_runners_image",
        "review_runners_service_account",
        "project",
        "region",
    ],
)
def test_the_review_runner_relaunch_is_a_row_only_while_the_app_is_set(
    unset: str | None,
) -> None:
    """The route answers 404 while any setting is missing, and the row then starts
    nothing either; with all set it runs every five minutes."""
    api = ApiSettings(
        review_runners_app_id=5772031,
        review_runners_private_key=SecretStr("key"),
        review_runners_webhook_secret=SecretStr("whsec"),
        review_runners_image="image",
        review_runners_service_account="runner@proj.iam.gserviceaccount.com",
    )
    batch = GcpBatchSettings(project="proj", region="us-east1")
    if unset in ("project", "region"):
        batch = batch.model_copy(update={unset: None})
    elif unset is not None:
        api = api.model_copy(update={unset: None})

    on = runner_settings(api, batch) is not None
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings(), None, on)}

    assert on is (unset is None)
    assert ("review-runner-relaunch" in rows) is (unset is None)
    if on:
        assert rows["review-runner-relaunch"].every == timedelta(minutes=5)
        assert rows["review-runner-relaunch"].method == "relaunch_review_runners"


@pytest.mark.parametrize(("project", "started"), [("proj", 2), (None, 0)])
async def test_the_relaunch_row_runs_one_pass_on_the_clients_it_opens(
    monkeypatch: pytest.MonkeyPatch, project: str | None, started: int
) -> None:
    """The row's method opens the App's GitHub and Batch clients and hands them to one
    pass, returning its count; with the Batch project unset it opens nothing."""
    api = ApiSettings(
        review_runners_app_id=5772031,
        review_runners_private_key=SecretStr("key"),
        review_runners_webhook_secret=SecretStr("whsec"),
        review_runners_image="image",
        review_runners_service_account="runner@proj.iam.gserviceaccount.com",
    )
    core = SimpleNamespace(
        gcpbatch=GcpBatchSettings(project=project, region="us-east1")
    )
    clients = (object(), object())
    opened: list[tuple[Any, ...]] = []
    passes: list[tuple[Any, ...]] = []

    @asynccontextmanager
    async def connected(app_id, key, shape, settings):  # noqa: ANN001, ANN202
        """Record what the clients were opened with, and yield two stand-ins."""
        opened.append((app_id, key, shape.project, settings))
        yield clients

    async def relaunch_waiting(github, batch, shape, now):  # noqa: ANN001, ANN202
        """Record what the pass was given; it started two runners."""
        passes.append(((github, batch), shape.project, now))
        return 2

    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    monkeypatch.setattr("ge_worker.service.connected", connected)
    monkeypatch.setattr("ge_worker.service.relaunch_waiting", relaunch_waiting)
    service: Any = JobService.__new__(JobService)
    service._services = SimpleNamespace(settings=core)
    before = datetime.now(UTC)

    assert await service.relaunch_review_runners() == started

    if project is None:
        assert opened == [] and passes == []
        return
    assert opened == [(5772031, "key", "proj", core)]
    [(given, shape_project, now)] = passes
    assert given == clients and shape_project == "proj"
    assert before <= now <= datetime.now(UTC)


async def _identity_sync_service(session, isolated_engine, monkeypatch, events):
    """A service whose sync reads `events` (an Events API stand-in) and writes the
    isolated database; returns its housekeeping activities and the provider."""
    from dataclasses import replace

    import httpx
    from pydantic import SecretStr
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_durability import FakeRunner, make_service

    import ge_worker.service as service_module
    from ge_core.adapters.oidc_identity import workos_provider

    identity = IdentitySettings(
        workos_client_id="client_01TEST", oidc_issuer="https://api.workos.com/"
    )
    api = ApiSettings(workos_api_key=SecretStr("sk_test_synthetic"))
    monkeypatch.setattr(service_module, "get_api_settings", lambda: api)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            **{**kwargs, "transport": httpx.MockTransport(events)}
        ),
    )
    service = make_service(session, FakeRunner(), WorkerSettings())
    service._services = replace(
        service._services,
        settings=service._services.settings.model_copy(update={"identity": identity}),
    )
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    service._sessionmaker = sessions
    activities = JobActivities(
        service,
        object(),
        TemporalSettings(),
        host_queue=HOST_QUEUE,  # type: ignore[arg-type]
    )
    return activities, workos_provider(identity), sessions


async def test_the_identity_sweep_applies_a_deletion_the_webhook_never_delivered(
    session, isolated_engine, monkeypatch
) -> None:
    """Run through the housekeeping activity as the reconcile loop runs the row, over
    the recorded `user.deleted` event as the Events API lists it."""
    import json
    from pathlib import Path

    import httpx
    import sqlalchemy as sa

    from ge_api.db.tables.identity import IdentityDeletion, IdentityEventCursor

    recorded = (
        Path(__file__).resolve().parents[2]
        / "api"
        / "tests"
        / "fixtures"
        / "workos_webhooks"
        / "user_deleted.json"
    )
    event = json.loads(recorded.read_text())

    def events(request: httpx.Request) -> httpx.Response:
        """The recorded deletion on the first page, then an empty page after it."""
        assert request.url.path == "/events"
        event_type = request.url.params["events"]
        assert event_type in {"user.deleted", "session.revoked"}
        first_deletion_page = (
            event_type == "user.deleted" and "after" not in request.url.params
        )
        page = [event] if first_deletion_page else []
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": page,
                "list_metadata": {"after": page[-1]["id"] if page else None},
            },
        )

    activities, provider, sessions = await _identity_sync_service(
        session, isolated_engine, monkeypatch, events
    )

    await activities.housekeeping("sync_workos_identities")

    async with sessions() as read:
        deleted = list(
            await read.scalars(
                sa.select(IdentityDeletion.subject).where(
                    IdentityDeletion.provider == provider
                )
            )
        )
        cursor = await read.get(IdentityEventCursor, provider)
    assert deleted == [event["data"]["id"]]
    assert cursor is not None and cursor.event_id == event["id"]


async def test_a_failed_identity_sweep_logs_the_error_the_alert_reads(
    session, isolated_engine, monkeypatch, caplog
) -> None:
    """An Events API outage fails the sweep and logs the ERROR the alert counts."""
    import logging

    import httpx
    from temporalio.exceptions import ApplicationError

    activities, _provider, _sessions = await _identity_sync_service(
        session, isolated_engine, monkeypatch, lambda _: httpx.Response(503)
    )

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(ApplicationError, match="HTTPStatusError"),
    ):
        await activities.housekeeping("sync_workos_identities")

    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR
    ] == ["identity sync pass failed"]


def test_the_worker_closes_attempts_and_never_runs_the_billing_passes() -> None:
    """The main VM closes attempts every 6 hours; the `ge-billing` job does the rest."""
    on = {
        row.schedule_id: row
        for row in housekeeping(WorkerSettings(usage_close_enabled=True))
    }
    assert on["usage-close"].every == timedelta(hours=6)
    assert on["usage-close"].method == "close_usage_attempts"
    assert not on.keys() & {"billing-sync", "usage-allocate"}
    off = {row.schedule_id for row in housekeeping(WorkerSettings())}
    assert "usage-close" not in off


def test_a_trigger_project_schedules_the_daily_trigger_renewal() -> None:
    """Nothing called Gmail's watch, so it lapsed after 7 days and intake went quiet;
    a deployment pulling triggers renews them daily, and one pulling none skips it."""
    rows = {
        row.schedule_id: row
        for row in housekeeping(WorkerSettings(plugin_trigger_project="proj-1"))
    }

    assert rows["plugin-trigger-renew"].every == timedelta(days=1)
    assert rows["plugin-trigger-renew"].method == "renew_plugin_triggers"
    assert "plugin-trigger-renew" not in {
        row.schedule_id for row in housekeeping(WorkerSettings())
    }


def test_no_row_wakes_the_usage_display_or_listing_consumer_on_a_clock() -> None:
    """Each ask's own insert sends its consumer's notice, and the consumer drains at
    start and retries a failed pass, so no row wakes it.

    Review: "this only asserts absence" was shown invalid: it failed while the rows
    existed, and each consumer's drain-and-retry tests stay in its own test file.
    """
    rows = {row.schedule_id: row for row in _every_row()}
    methods = {
        "wake_compute_usage_asks",
        "wake_display_preparation_asks",
        "wake_cli_listing_asks",
    }

    assert rows.keys().isdisjoint(
        {"compute-usage-asks", "display-preparation-asks", "cli-listing-asks"}
    )
    assert methods.isdisjoint({row.method for row in rows.values()})
    assert not any(hasattr(JobService, method) for method in methods)


def test_no_row_wakes_gateway_sync_asks_independently() -> None:
    """`gateway-sync-asks` folds into `remote-lane-reconcile` while preserving the 5 m
    `wake_gateway_sync_asks` recovery pass inside `_reconcile_steps`."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert "gateway-sync-asks" not in rows
    assert "wake_gateway_sync_asks" not in {row.method for row in rows.values()}
    assert inspect.iscoroutinefunction(JobService.wake_gateway_sync_asks)


def test_no_row_re_asks_analyze_rebuilds_on_a_timer() -> None:
    """The writes that mark a board ask for its rebuild in their commit, a failed start
    retries and each process start runs one pass, so no row asks on a clock."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert "analyze-rebuild-ask" not in rows
    assert "ask_for_analyze_rebuilds" not in {row.method for row in rows.values()}


def test_no_row_re_asks_the_score_drain_on_a_timer() -> None:
    """A commit that queues scores asks for the drain, a failed start retries, each
    process start asks once, and the drain answers every ask, so no clock asks."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert "score-drain-ask" not in rows
    assert "ask_for_score_drain" not in {row.method for row in rows.values()}


def test_no_row_registers_completed_rounds_on_a_timer() -> None:
    """A commit that marks a dataset asks the one registry workflow, and a lost ask's
    marks wait for the next mark or score-worker start, so no clock registers them."""
    rows = {row.schedule_id: row for row in _every_row()}

    assert "round-registry" not in rows
    assert "register_completed_rounds" not in {row.method for row in rows.values()}
