"""Housekeeping Schedules and the orphan reconciler, against a real local server."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import uuid4

import pytest
from temporalio import workflow
from temporalio.client import Client
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from ge_api.db.tables import JobSubmission
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities, job_workflow_id
from ge_worker.schedules import ensure_schedules, housekeeping, schedule_id
from ge_worker.settings import WorkerSettings

#: The host queue a test worker resolved at startup.
HOST_QUEUE = "ge-runs-local-test"
PROD = "prod"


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


async def test_starting_twice_leaves_one_schedule_per_row(temporal) -> None:
    settings = WorkerSettings(reconcile_interval_seconds=300)
    await ensure_schedules(
        temporal.client, "ge-runs-control", settings, deployment=PROD
    )
    await ensure_schedules(
        temporal.client, "ge-runs-control", settings, deployment=PROD
    )

    rows = housekeeping(settings)
    assert await _schedule_ids(temporal.client) == {
        schedule_id(row, PROD) for row in rows
    }
    described = await temporal.client.get_schedule_handle(
        "credential-refresh.prod"
    ).describe()
    assert described.schedule.spec.intervals[0].every == timedelta(seconds=300)


async def test_a_disabled_estate_sweep_is_never_scheduled(temporal) -> None:
    await ensure_schedules(
        temporal.client,
        "ge-runs-control",
        WorkerSettings(reconcile_interval_seconds=0),
        deployment=PROD,
    )

    assert "remote-lane-reconcile.prod" not in await _schedule_ids(temporal.client)


async def test_legacy_cli_listing_schedule_is_removed(temporal, monkeypatch) -> None:
    """Delete a listed legacy schedule without testing search-index propagation."""
    from temporalio.api.schedule.v1 import ScheduleListEntry
    from temporalio.client import (
        ScheduleActionStartWorkflow,
        ScheduleListActionStartWorkflow,
        ScheduleListDescription,
        ScheduleListSchedule,
        ScheduleListState,
    )

    from ge_worker.schedules import Sweep, _schedule

    legacy = Sweep("cli-model-listing", timedelta(seconds=30), "list_cli_models")
    await temporal.client.create_schedule(
        "cli-model-listing.prod", _schedule(legacy, "control", 120, PROD)
    )
    description = await temporal.client.get_schedule_handle(
        "cli-model-listing.prod"
    ).describe()
    action = description.schedule.action
    assert isinstance(action, ScheduleActionStartWorkflow)
    entry = ScheduleListDescription(
        id=description.id,
        schedule=ScheduleListSchedule(
            action=ScheduleListActionStartWorkflow(workflow=action.workflow),
            spec=description.schedule.spec,
            state=ScheduleListState(
                note=description.schedule.state.note,
                paused=description.schedule.state.paused,
            ),
        ),
        info=None,
        typed_search_attributes=description.typed_search_attributes,
        search_attributes=description.search_attributes,
        data_converter=description.data_converter,
        raw_entry=ScheduleListEntry(schedule_id=description.id),
    )

    async def listed_entries():
        """Provide the listed shape only after the real schedule is describable."""
        yield entry

    async def list_visible():
        """Give cleanup the provider's list result without waiting on its index."""
        return listed_entries()

    monkeypatch.setattr(temporal.client, "list_schedules", list_visible)
    await ensure_schedules(
        temporal.client, "control", WorkerSettings(), deployment=PROD
    )

    assert not await _exists(temporal.client, "cli-model-listing.prod")
    assert all(
        row.method != "list_cli_models" for row in housekeeping(WorkerSettings())
    )


async def test_a_sweep_the_settings_disable_is_removed(temporal) -> None:
    """Schedules outlive the process that made them; a row gone from
    `housekeeping(settings)` must not keep firing on its old cadence."""
    await ensure_schedules(
        temporal.client,
        "ge-runs-control",
        WorkerSettings(reconcile_interval_seconds=300),
        deployment=PROD,
    )
    assert "remote-lane-reconcile.prod" in await _schedule_ids(temporal.client)

    disabled = WorkerSettings(reconcile_interval_seconds=0)
    await ensure_schedules(
        temporal.client, "ge-runs-control", disabled, deployment=PROD
    )

    assert await _schedule_ids(temporal.client) == {
        schedule_id(row, PROD) for row in housekeeping(disabled)
    }


async def test_two_deployments_on_one_server_keep_their_own_sweeps(temporal) -> None:
    """Ten developers' stacks on one namespace each run their own sweeps; one
    stack's startup never deletes another's, and pre-deployment ones go."""
    settings = WorkerSettings(reconcile_interval_seconds=300)
    await ensure_schedules(
        temporal.client, "ge-runs-control.prod", settings, deployment=PROD
    )
    # A Schedule from before deployments existed fires at a queue nobody polls.
    legacy = await temporal.client.get_schedule_handle(
        "credential-refresh.prod"
    ).describe()
    await temporal.client.create_schedule("credential-refresh", legacy.schedule)
    # Listing is eventually consistent; the sweep can only remove what it can see.
    for _ in range(50):
        if "credential-refresh" in await _schedule_ids(temporal.client):
            break
        await asyncio.sleep(0.1)
    await ensure_schedules(
        temporal.client,
        "ge-runs-control.local-djb",
        settings,
        deployment="local-djb",
    )

    assert not await _exists(temporal.client, "credential-refresh")
    for row in housekeeping(settings):
        assert await _exists(temporal.client, schedule_id(row, PROD))
        assert await _exists(temporal.client, schedule_id(row, "local-djb"))
    described = await temporal.client.get_schedule_handle(
        "orphan-reconcile.local-djb"
    ).describe()
    assert described.schedule.action.task_queue == "ge-runs-control.local-djb"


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


def test_a_retry_skipped_under_its_groups_lock_waits_at_most_a_minute() -> None:
    """Siblings of one run group finish together; `finish` skips a group another
    finish holds (`skip_locked`), and the sweep is what evaluates those sources."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert rows["automatic-retry-sweep"].every <= timedelta(minutes=1)


def test_a_sub_second_poll_interval_stays_at_temporals_schedule_floor() -> None:
    """Temporal refuses a Schedule under a second, which stopped the worker starting."""
    settings = WorkerSettings(poll_interval_seconds=0.1)
    rows = {row.schedule_id: row for row in housekeeping(settings)}
    assert rows["batch-status-sweep"].every == timedelta(seconds=1)


def test_the_secret_gc_is_scheduled_weekly_unless_disabled() -> None:
    """Nothing scheduled `collect_orphaned_secrets`, so unreferenced vault material
    only ever grew; one weekly row runs it, and 0 removes the row."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert rows["secret-gc"].every == timedelta(days=7)
    assert rows["secret-gc"].method == "collect_orphaned_secrets"
    disabled = housekeeping(WorkerSettings(secret_gc_interval_seconds=0))
    assert "secret-gc" not in {row.schedule_id for row in disabled}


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


def test_the_harness_release_catalog_is_synced_hourly_unless_disabled() -> None:
    """Nothing ran `sync_harness_releases`, so launches ran unpinned on an image's
    stale baked CLI (codex 0.153.4 refused gpt-6.1-sol); one hourly row keeps it."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert rows["harness-release-sync"].every == timedelta(hours=1)
    assert rows["harness-release-sync"].method == "sync_harness_releases"
    disabled = housekeeping(WorkerSettings(harness_release_sync_interval_seconds=0))
    assert "harness-release-sync" not in {row.schedule_id for row in disabled}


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
